"""Small provenance/measurement tests; no real corpus or native compilation."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SPEC = importlib.util.spec_from_file_location('layout_hybrid_test', HERE/'bench_layout_hybrid.py')
LAYOUT = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(LAYOUT)
B = LAYOUT.B


def fixture_manifest(tmp_path):
    source = tmp_path/'text.db'
    source.write_bytes(b'original corpus placeholder')
    B.exclusive(tmp_path/'report.json', dict(text_generation=3911, documents=3,
        output_identities={str(source): B.identity(source)}))
    directory = tmp_path/'layouts'
    directory.mkdir()
    proof = dict(state=dict(generation=3911, state=dict(documents=3)), payload_proof=dict(rows=3, sha256='payload'),
                 other_table_proof={name: dict(rows=3, sha256=name) for name in
                     ('documents', 'metadata', 'config', 'schema', 'payload_columns', 'bmw_terms', 'bmw_tails',
                      'postings_config', 'postings_data', 'postings_docsize', 'postings_idx')})
    logical = hashlib.sha256(json.dumps(proof, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    copies = {}
    for name, data in [('control', source.read_bytes()), ('compact', b'different physical layout')]:
        path = directory/(name+'.db')
        path.write_bytes(data)
        copies[name] = dict(path=str(path), identity=B.identity(path), sha256=B.digest(path),
                            logical_sha256=logical, **proof)
    path = directory/'report.json'
    B.exclusive(path, dict(proof_version=1, verified=True, source=str(source),
        source_identity=B.identity(source), source_sha256=B.digest(source),
        logical_sha256=logical, copies=copies))
    return path


def test_equivalent_layout_manifest_accepts_distinct_physical_files(tmp_path):
    path = fixture_manifest(tmp_path)
    manifest = LAYOUT.layout_manifest(path, tmp_path, verify_bytes=True)
    assert manifest['copies']['control']['sha256'] != manifest['copies']['compact']['sha256']
    assert manifest['copies']['control']['logical_sha256'] == manifest['copies']['compact']['logical_sha256']


@pytest.mark.parametrize('corruption', ['source', 'copy', 'logical', 'missing_table', 'generation'])
def test_layout_override_rejects_unbound_or_changed_content(tmp_path, corruption):
    path = fixture_manifest(tmp_path)
    manifest = json.loads(path.read_text())
    if corruption == 'source':
        manifest['source_identity']['inode'] += 1
    elif corruption == 'copy':
        Path(manifest['copies']['compact']['path']).write_bytes(b'changed')
    elif corruption == 'logical':
        manifest['copies']['compact']['logical_sha256'] = 'invalid'
    elif corruption == 'missing_table':
        del manifest['copies']['compact']['other_table_proof']['metadata']
    else:
        manifest['copies']['compact']['state']['generation'] += 1
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        LAYOUT.layout_manifest(path, tmp_path)


def test_final_measurement_accepts_auto_fts5_with_short_exact_lexical_list(monkeypatch):
    monkeypatch.setattr(B, 'check_resources', lambda: {})
    monkeypatch.setattr(B, 'io_bytes', lambda: 0)
    li, ls, di, ds = [7], [2.5], list(range(100)), [1-i*.001 for i in range(100)]
    expected = B.rrf_reference(li, di)
    lexical_stats = dict(backend='sqlite-fts5-bm25', fallback_reason='small_posting_lists', text_ms=.2)
    vector_stats = dict(total_ms=.3)
    cascade = SimpleNamespace(documents=1000, observed=None)
    class FakeIndex:
        def __init__(self):
            self.calls = 0
            self.observed = None
        def hybrid_search(self, wrapped, vector, text, **options):
            self.calls += 1
            assert options['rank_window'] == 100 and options['lexical_window'] == 100
            self.observed = li, ls, lexical_stats
            wrapped.observed = di, ds, vector_stats
            return *expected, dict(total_ms=.6, text=lexical_stats, vector=vector_stats)
    index = FakeIndex()
    query = dict(id='q', text='rareword', vector=None)
    oracle = dict(lexical=dict(ids=li, scores=ls), dense=dict(ids=di), rrf=dict(ids=expected[0]))
    result = LAYOUT.measured(index, cascade, query, oracle, 'retained', None)
    assert index.calls == 1
    assert result['lexical_exact'] and result['fusion_exact']
    assert result['dense_recall_at_10'] == result['dense_recall_at_100'] == result['rrf_recall_at_10'] == 1
    assert result['stats']['text']['fallback_reason'] == 'small_posting_lists'


def test_frozen_configuration_keeps_unmet_target_and_binds_library_provenance(tmp_path):
    path = tmp_path/'calibration.json'
    B.exclusive(path, dict(split='calibration', queries=16, source_unchanged=True,
        native_sha256='native-library-sha', cascade_sha256='cascade-library-sha',
        attempts=[dict(probes=6144, lexical_window=100, pool=16000, rerank=2000,
                       lexical_all_exact=True, fusion_all_exact=True, rrf_recall_at_10=dict(mean=.975))]))
    frozen = tmp_path/'config.json'
    LAYOUT.freeze_configuration(path, 6144, frozen)
    value = LAYOUT.checked_configuration(frozen)
    assert value['target'] == .98 and value['target_met'] is False
    assert value['calibration_quality'] == .975
    assert value['selection']['rerank'] == 2000
    value['target_met'] = True
    frozen.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='misstates'):
        LAYOUT.checked_configuration(frozen)
    value['target_met'] = False
    value['native_sha256'] = 'different-library'
    frozen.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='libraries'):
        LAYOUT.checked_configuration(frozen)
