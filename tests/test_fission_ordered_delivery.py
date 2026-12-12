"""Exact ordered Fission metadata through CLI, HTTP and portable backups."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from fissiondb import AnchorIndex
from fissiondb.backup import create as backup, restore
from serve_anchors import AnchorServer, native_where

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = {'published_at': 'timestamp', 'rank': 'int64'}
VECTOR = [1.0] + [0.0] * 63
START = '2026-12-05T12:00:00.000001Z'
END = '2026-12-05T12:00:00.000002Z'


def test_native_schema_guard_does_not_copy_the_tag_dictionary(tmp_path, monkeypatch):
    from fissiondb.anchors import _has_tag_prefix
    if _has_tag_prefix is None:
        pytest.skip('Independently supplied legacy library uses compatibility guard')
    root = tmp_path/'native'
    with AnchorIndex.create(root, 64, auto_pack_bytes=0) as index:
        index.insert(VECTOR, {'category': 'legacy'})
        assert _has_tag_prefix(index._handle, b'category=') == 1
        assert _has_tag_prefix(index._handle, b'#ord:') == 0
        for invalid in (None, b'', b'x'*256):
            assert _has_tag_prefix(index._handle, invalid) == -1
    def forbidden(*args):
        raise AssertionError('Schema guard must not materialize the tag dictionary')
    monkeypatch.setattr(AnchorIndex, 'keys', forbidden)
    with reopen(root) as index:
        assert not index.ordered_fields
    typed = tmp_path/'typed'
    with AnchorIndex.create(typed, 64, ordered_fields=SCHEMA, auto_pack_bytes=0) as index:
        index.insert(VECTOR, {'published_at': START})
        assert _has_tag_prefix(index._handle, b'#ord:') == 1
    (typed/'live/ordered-fields.json').unlink()
    with pytest.raises(ValueError, match='declaration'):
        reopen(typed)


def reopen(root, **kwargs):
    return AnchorIndex(root, root/'base.f16bin', live_dir=root/'live',
                       residual_dir=root/'residual', auto_pack_bytes=0, **kwargs)


def test_create_cli_persists_exact_schema_and_reopen_uses_it(tmp_path):
    root = tmp_path/'native'
    result = subprocess.run([sys.executable, '-m', 'fissiondb.cli', 'create',
        '--index', str(root), '--dim', '64', '--ordered-fields', json.dumps(SCHEMA)],
        capture_output=True, text=True, env={**os.environ, 'PYTHONPATH': str(ROOT/'scripts')}, check=True)
    reported = json.loads(result.stdout)
    assert reported['ordered_fields'] == SCHEMA
    assert reported['count'] == 0
    with reopen(root) as index:
        assert dict(index.ordered_fields) == SCHEMA
        doc = index.insert(VECTOR, {'category': 'science', 'published_at': START, 'rank': -(1 << 63)})
        with index.context(nprobe=16, rerank=32) as query:
            ids, _, _ = query.search(VECTOR, where={'category': 'science',
                'published_at': {'gte': START, 'lt': END}, 'rank': -(1 << 63)})
            assert list(ids) == [doc]


def test_create_cli_refuses_conflicting_or_invalid_schema_before_creation(tmp_path):
    env = {**os.environ, 'PYTHONPATH': str(ROOT/'scripts')}
    for suffix in (['--mapping', 'not-read.json', '--ordered-fields', '{}'],
                   ['--dim', '64', '--ordered-fields', '{"published_at":"invalid"}']):
        root = tmp_path/str(len(list(tmp_path.iterdir())))
        result = subprocess.run([sys.executable, '-m', 'fissiondb.cli', 'create',
                                '--index', str(root), *suffix], capture_output=True, text=True, env=env)
        assert result.returncode == 2
        assert not root.exists()


def test_http_category_and_microsecond_ranges_survive_update_and_delete(tmp_path):
    root = tmp_path/'native'
    with AnchorIndex.create(root, 64, ordered_fields=SCHEMA, auto_pack_bytes=0) as index:
        server = AnchorServer(('127.0.0.1', 0), index, workers=2, nprobe=16, rerank=32)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        def request(path, data):
            connection = http.client.HTTPConnection(*server.server_address, timeout=5)
            connection.request('POST', path, json.dumps(data), {'Content-Type': 'application/json'})
            response = connection.getresponse()
            status, payload = response.status, json.loads(response.read())
            connection.close()
            return status, payload
        try:
            first = {'vec': VECTOR, 'metadata': {'category': 'science', 'published_at': START},
                     'idempotency_key': 'http-science'}
            status, row = request('/insert', first)
            assert status == 200
            first_id = row['doc_id']
            assert request('/insert', first) == (200, row)
            assert request('/insert', {**first, 'metadata': {'category': 'science', 'published_at': END}})[0] == 409
            status, row = request('/insert', {'vec': VECTOR, 'metadata': {'category': 'science', 'published_at': END}})
            assert status == 200
            second_id = row['doc_id']
            status, row = request('/insert', {'vec': VECTOR, 'metadata': {'category': 'other', 'published_at': START}})
            assert status == 200
            request_body = {'qvec': VECTOR, 'where': {'category': 'science',
                'published_at': {'gte': START, 'lt': END}}}
            assert request('/search', request_body)[1]['ids'] == [first_id]
            # Same UTC instant in another timezone is still the exact lower endpoint.
            zoned = {**request_body, 'where': {'category': 'science', 'published_at': {
                'eq': '2026-12-05T13:00:00.000001+01:00'}}}
            assert request('/search', zoned)[1]['ids'] == [first_id]
            assert request('/search', {**request_body, 'where': {'published_at': {'gt': END, 'lt': START}}})[1]['ids'] == []
            assert request('/update', {'doc_id': first_id, 'vec': VECTOR,
                'metadata': {'category': 'science', 'published_at': END}})[0] == 200
            assert request('/search', request_body)[1]['ids'] == []
            assert request('/update', {'doc_id': second_id, 'vec': VECTOR,
                'metadata': {'category': 'science', 'published_at': START}})[0] == 200
            assert request('/search', request_body)[1]['ids'] == [second_id]
            assert request('/delete', {'doc_id': second_id})[0] == 200
            assert request('/search', request_body)[1]['ids'] == []
            assert request('/insert', {'vec': VECTOR, 'metadata': {'published_at': '2026-12-05T12:00:00'}})[0] == 400
            assert request('/search', {'qvec': VECTOR, 'where': {'published_at': {'unsupported': START}}})[0] == 400
        finally:
            server.shutdown()
            thread.join(timeout=10)
            server.server_close()
        assert not thread.is_alive()


def test_native_where_keeps_legacy_rules_and_passes_declared_exact_conditions():
    condition = {'published_at': {'gte': START, 'lt': END}, 'year': {'range': [2025, 2027]}}
    assert native_where(condition, SCHEMA) == {'published_at': condition['published_at'], 'year': ('range', 2025, 2027)}
    assert native_where({'published_at': {'in': [START, END]}}, SCHEMA) == {'published_at': {'in': [START, END]}}
    with pytest.raises(ValueError):
        native_where({'legacy': {'gte': 1}})


def test_backup_restores_schema_and_exact_metadata_without_redeclaration(tmp_path):
    root, saved, target = tmp_path/'native', tmp_path/'backup', tmp_path/'restored'
    with AnchorIndex.create(root, 64, ordered_fields=SCHEMA, auto_pack_bytes=0) as index:
        doc = index.insert(VECTOR, {'category': 'science', 'published_at': START, 'rank': (1 << 63)-1}, idempotency_key='backup-row')
        backup(index, saved)
    manifest = json.loads((saved/'backup.json').read_text())
    assert manifest['ordered_fields'] == SCHEMA
    assert 'live/ordered-fields.json' in manifest['files']
    kwargs = restore(saved, target)
    with AnchorIndex(**kwargs, auto_pack_bytes=0) as index:
        assert dict(index.ordered_fields) == SCHEMA
        assert index.insert(VECTOR, {'category': 'science', 'published_at': START, 'rank': (1 << 63)-1}, idempotency_key='backup-row') == doc
        with index.context(nprobe=16, rerank=32) as query:
            ids, _, _ = query.search(VECTOR, where={'category': 'science', 'published_at': {'gte': START, 'lt': END}, 'rank': {'gt': (1 << 63)-2}})
            assert list(ids) == [doc]
    # A backup cannot silently change the interpretation of persisted keys.
    manifest['ordered_fields']['published_at'] = 'int64'
    (saved/'backup.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='schema differs'):
        restore(saved, tmp_path/'changed-schema')
    assert not (tmp_path/'changed-schema').exists()
    manifest['ordered_fields']['published_at'] = 'timestamp'
    # The checksummed inventory must include the schema whenever declared.
    del manifest['files']['live/ordered-fields.json']
    (saved/'backup.json').write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='inventory'):
        restore(saved, tmp_path/'incomplete')
    assert not (tmp_path/'incomplete').exists()


def test_legacy_backup_roundtrip_remains_supported(tmp_path):
    root = tmp_path/'native'
    with AnchorIndex.create(root, 64, auto_pack_bytes=0) as index:
        index.insert(VECTOR, {'category': 'legacy'})
        backup(index, tmp_path/'backup')
    manifest = json.loads((tmp_path/'backup/backup.json').read_text())
    assert 'ordered_fields' not in manifest
    assert 'live/ordered-fields.json' not in manifest['files']
    with AnchorIndex(**restore(tmp_path/'backup', tmp_path/'restored'), auto_pack_bytes=0) as index:
        assert not index.ordered_fields
        with index.context(nprobe=16, rerank=32) as query:
            assert list(query.search(VECTOR, where={'category': 'legacy'})[0]) == [0]


def test_missing_ordered_schema_cannot_reopen_as_legacy(tmp_path):
    root = tmp_path/'native'
    with AnchorIndex.create(root, 64, ordered_fields=SCHEMA, auto_pack_bytes=0) as index:
        doc = index.insert(VECTOR, {'category': 'science', 'published_at': START, 'rank': 7})
    declaration = root/'live/ordered-fields.json'
    original = declaration.read_bytes()
    declaration.unlink()
    with pytest.raises(ValueError, match='[Dd]eclaration|schema|ordered_fields'):
        reopen(root)
    declaration.write_bytes(original)
    with reopen(root) as index:
        with index.context(nprobe=16, rerank=32) as query:
            ids, _, _ = query.search(VECTOR, where={'category': 'science',
                'published_at': {'gte': START, 'lt': END}, 'rank': 7})
            assert list(ids) == [doc]


def test_invalid_python_create_schema_leaves_no_directory(tmp_path):
    root = tmp_path/'invalid'
    with pytest.raises((ValueError, TypeError)):
        AnchorIndex.create(root, 64, ordered_fields={'date': 'not-a-kind'})
    assert not root.exists()
