"""Bounded local pattern search over independent native anchor indexes.

A name identifies a logical index, not a replica. Supply one selected replica
per logical index. The group does not open or own indexes. Query contexts are
reused in a bounded LRU; a single executor limits native calls across *all*
requests, rather than multiplying the thread count by the pattern size.

Each index retains its explicitly configured ANN budgets. Exact local top-k
lists reduce to the exact union top-k. Approximate indexes can miss different
candidates from a physically merged index; this coordinator cannot repair that.
"""
from collections import OrderedDict
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
import fnmatch
from pathlib import Path
import threading
import time

from .federation import DocumentKey, ScoredHit, ShardRanking, merge_ranked_shards
from .mapping import IndexMapping, validate_index_pattern


def _integer(value, low, high, name):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{name} must be an integer in [{low}, {high}]')
    return value


class ShardSearchError(RuntimeError):
    """At least one selected index failed; no partial ranking was returned."""
    def __init__(self, failures):
        self.failures = dict(failures)
        super().__init__('Pattern search failed for: ' + '; '.join(
            f'{name}: {failures[name]}' for name in sorted(failures)))


class _Contexts:
    def __init__(self, maximum):
        self.maximum = maximum
        self.condition = threading.Condition()
        self.idle = OrderedDict()
        self.count = self.serial = self.created = self.reused = self.evicted = 0

    @contextmanager
    def lease(self, key, factory):
        old = query = None
        with self.condition:
            while query is None:
                for token, (candidate, item) in tuple(self.idle.items()):
                    if not item._handle:
                        del self.idle[token]
                        self.count -= 1
                        continue
                    if candidate == key:
                        del self.idle[token]
                        query = item
                        self.reused += 1
                        break
                if query is not None:
                    break
                if self.count < self.maximum:
                    self.count += 1  # Reserve a slot while native setup runs.
                    break
                if self.idle:
                    _, (_, old) = self.idle.popitem(last=False)
                    self.evicted += 1
                    break
                self.condition.wait()
        if query is None:
            try:
                if old is not None:
                    old.close()
                query = factory()
            except BaseException:
                with self.condition:
                    self.count -= 1
                    self.condition.notify_all()
                raise
            with self.condition:
                self.created += 1
        try:
            yield query
        finally:
            with self.condition:
                if query._handle:
                    self.serial += 1
                    self.idle[self.serial] = (key, query)
                else:
                    self.count -= 1
                self.condition.notify_all()

    def stats(self):
        with self.condition:
            return dict(open=self.count, idle=len(self.idle), maximum=self.maximum,
                        created=self.created, reused=self.reused, evicted=self.evicted)

    def close(self):
        # Called after all admitted requests and executor tasks have drained.
        with self.condition:
            contexts = list(self.idle.values())
            self.idle.clear()
            self.count = 0
        for _, query in contexts:
            query.close()


class AnchorSearchGroup:
    """Reusable, fail-closed vector search over 1..64 logical indexes.

    ``workers`` bounds simultaneous native calls globally, even with multiple
    callers. ``max_requests`` bounds admitted patterns; additional callers get
    BlockingIOError immediately. Each native context uses one CPU thread.
    ``max_contexts`` caps cached contexts, including different probe/rerank
    settings. ``context_memory_bytes`` is the existing native *per-context*
    allocation check, not a process/cache cap. Use a cgroup for a total RAM cap.

    Mapping declarations are required for multi-index scoring compatibility.
    They may be supplied or loaded from each index's mapping.json. Close the
    group before closing/unloading its indexes. close() drains admitted work.
    Local mutations remain per-index atomic; there is no cross-index snapshot.
    """
    def __init__(self, indexes, *, mappings=None, workers=1, max_requests=2,
                 max_contexts=None, nprobe=None, rerank=400,
                 context_memory_bytes=0):
        if not isinstance(indexes, Mapping) or not 1 <= len(indexes) <= 64:
            raise ValueError('Expected 1..64 named native indexes')
        self.indexes = dict(sorted(indexes.items()))
        identities = set()
        for name, index in self.indexes.items():
            if not isinstance(name, str) or not name or len(name) > 256 or any(c in name for c in '*?'):
                raise ValueError('Index names must be nonempty literal names, without wildcards')
            validate_index_pattern(name)
            identity = (str(Path(index.directory).resolve()),
                        str(Path(index.live_dir).resolve()) if index.live_dir else None)
            if identity in identities:
                raise ValueError('One selected replica per logical index; repeated index handle/path')
            identities.add(identity)
        self.workers = _integer(workers, 1, 64, 'workers')
        self.max_requests = _integer(max_requests, 1, 64, 'max_requests')
        if max_contexts is None:
            max_contexts = min(256, len(indexes) * min(self.workers, self.max_requests))
        self.max_contexts = _integer(max_contexts, 1, 1024, 'max_contexts')
        self.context_memory_bytes = _integer(context_memory_bytes, 0, 2**63-1, 'context_memory_bytes')
        self.nprobe = self._budgets(nprobe, 'nprobe', allow_none=True)
        self.rerank = self._budgets(rerank, 'rerank')
        if mappings is not None and (not isinstance(mappings, Mapping) or set(mappings) - set(indexes)):
            raise ValueError('mappings must refer only to registered indexes')
        self.mappings = {}
        for name, index in self.indexes.items():
            value = (mappings or {}).get(name)
            path = Path(index.directory) / 'mapping.json'
            if value is None and path.is_file():
                value = IndexMapping.load(path)
            if value is not None and (not isinstance(value, IndexMapping) or value.dimensions != index.dim):
                raise ValueError('Mapping dimensions must match the native index')
            self.mappings[name] = value
        self._state = threading.Condition()
        self._active = 0
        self._closing = self._closed = False
        self._accepted = self._rejected = self._failed = 0
        self._contexts = _Contexts(self.max_contexts)
        self._executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix='fission-search')

    def _budgets(self, value, name, allow_none=False):
        if isinstance(value, Mapping):
            if set(value) != set(self.indexes):
                raise ValueError(f'{name} must declare a budget for every index')
            values = dict(value)
        else:
            values = dict.fromkeys(self.indexes, value)
        for item in values.values():
            if item is None and allow_none:
                continue
            _integer(item, 1, 1_000_000 if name == 'nprobe' else 10000, name)
        return values

    def stats(self):
        with self._state:
            result = dict(active_requests=self._active, accepted=self._accepted,
                          rejected=self._rejected, failed=self._failed,
                          max_requests=self.max_requests, workers=self.workers,
                          closing=self._closing, closed=self._closed)
        result['contexts'] = self._contexts.stats()
        result['context_memory_bytes'] = self.context_memory_bytes
        result['memory_scope'] = 'native per-context allocation check; excludes whole-process and page cache'
        return result

    def _plan(self, vector, pattern, where, top_k, nprobe, rerank):
        pattern = validate_index_pattern(pattern)
        selected = [(name, index) for name, index in self.indexes.items() if fnmatch.fnmatchcase(name, pattern)]
        if not selected:
            raise ValueError('Pattern matches no indexes')
        top_k = _integer(top_k, 1, 10000, 'top_k')
        where = {} if where is None else where
        if not isinstance(where, dict):
            raise ValueError('where must be an object')
        first = self.mappings[selected[0][0]]
        if len(selected) > 1 and any(self.mappings[name] is None for name, _ in selected):
            raise ValueError('Multi-index search requires a persisted or explicit embedding mapping')
        planned = []
        for name, index in selected:
            mapping = self.mappings[name]
            native = where
            if mapping is not None:
                if first is not None:
                    first.assert_compatible(mapping, fields=where)
                vector = mapping.validate_vector(vector)
                clean = mapping.validate_where(where)
                native = {}
                for field, condition in clean.items():
                    if field in mapping.ordered_fields:
                        if index.ordered_fields.get(field) != mapping.ordered_fields[field]:
                            raise ValueError('Native ordered metadata differs from the mapping: ' + field)
                        native[field] = condition
                    else:
                        native[field] = (condition['eq'] if 'eq' in condition else
                                         condition['in'] if 'in' in condition else ('exists',))
            probes = self.nprobe[name] if nprobe is None else nprobe
            probes = index.default_nprobe if probes is None else _integer(probes, 1, 1_000_000, 'nprobe')
            candidates = self.rerank[name] if rerank is None else _integer(rerank, 1, 10000, 'rerank')
            if top_k > candidates:
                raise ValueError('top_k exceeds a selected index rerank budget')
            planned.append((name, index, probes, candidates, native))
        return vector, top_k, planned

    def _search_one(self, plan, vector, top_k, submitted):
        name, index, probes, rerank, where = plan
        began = time.perf_counter()
        key = (name, probes, rerank)
        with self._contexts.lease(key, lambda: index.context(nprobe=probes, rerank=rerank,
                threads=1, memory_bytes=self.context_memory_bytes)) as query:
            ready = time.perf_counter()
            ids, scores, detail = query.search(vector, top_k=top_k, where=where)
        hits = tuple(sorted((ScoredHit(DocumentKey(name, int(i)), float(s))
                            for i, s in zip(ids, scores)), key=lambda hit: (-hit.score, hit.key)))
        snapshot = detail.get('snapshot')
        if len(hits) < top_k:
            if snapshot is None:
                raise RuntimeError('Native library lacks anchor_query_snapshot; rebuild the native library '
                                   'from current sources to certify a short or empty result window')
            eligible = None
            eligible = snapshot.get('filter_cardinality')
            if eligible is None:
                eligible = snapshot['count'] - snapshot['deleted_count']
            if eligible != len(hits):
                raise RuntimeError('Incomplete ANN window; increase this index probe/rerank budgets')
        token = str(snapshot) if snapshot is not None else 'unavailable'
        page = ShardRanking(name, 'local-anchor-pattern', 'declared-common-cosine', token, hits, len(hits)<top_k)
        return page, dict(index=name, stats=detail, queue_ms=(began-submitted)*1000,
                          context_ms=(ready-began)*1000, wall_ms=(time.perf_counter()-began)*1000,
                          nprobe=probes, rerank=rerank)

    def search(self, vector, *, pattern='*', where=None, top_k=10, nprobe=None, rerank=None):
        """Search all selected logical indexes or fail; never silently return partial hits."""
        started = time.perf_counter()
        with self._state:
            if self._closing:
                raise RuntimeError('Search group is closing or closed')
            if self._active >= self.max_requests:
                self._rejected += 1
                raise BlockingIOError('Search capacity exhausted; retry later')
            self._active += 1
            self._accepted += 1
        futures = []
        try:
            vector, top_k, planned = self._plan(vector, pattern, where, top_k, nprobe, rerank)
            for plan in planned:
                submitted = time.perf_counter()
                futures.append((plan[0], self._executor.submit(self._search_one, plan, vector, top_k, submitted)))
            pages, details, failures = [], [], {}
            for name, future in futures:
                try:
                    page, detail = future.result()
                    pages.append(page)
                    details.append(detail)
                except Exception as exc:
                    failures[name] = f'{type(exc).__name__}: {exc}'
            if failures:
                raise ShardSearchError(failures)
            names = tuple(plan[0] for plan in planned)
            hits = merge_ranked_shards(pages, shards=names, request='local-anchor-pattern',
                                       score_space='declared-common-cosine', top_k=top_k)
            return dict(hits=[dict(index=h.key.collection, id=h.key.doc_id, score=h.score) for h in hits],
                        indexes=list(names), stats=details, wall_ms=(time.perf_counter()-started)*1000,
                        mode='vector', complete=True, consistency='per_index_snapshot',
                        budget=dict(scope='per_index', total_planned_probes=sum(p[2] for p in planned),
                                    total_rerank=sum(p[3] for p in planned),
                                    local_top_k=top_k, workers=self.workers,
                                    max_contexts=self.max_contexts), scheduler=self.stats())
        except BaseException:
            # Draining is required even if submission/validation was interrupted:
            # unload must not close a native index while a worker still uses it.
            if futures:
                wait([future for _, future in futures])
            with self._state:
                self._failed += 1
            raise
        finally:
            with self._state:
                self._active -= 1
                self._state.notify_all()

    def close(self):
        with self._state:
            if self._closed:
                return
            if self._closing:
                while not self._closed:
                    self._state.wait()
                return
            self._closing = True
            while self._active:
                self._state.wait()
        try:
            self._executor.shutdown(wait=True)
            self._contexts.close()
        finally:
            with self._state:
                self._closed = True
                self._state.notify_all()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
