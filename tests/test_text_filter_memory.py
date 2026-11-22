"""Prevent the real-corpus OOM: filter shapes and statement caches stay bounded."""
import sqlite3

from fissiondb import TextIndex


def test_filter_uses_one_template_for_partial_blocks_without_reading_text(tmp_path):
    with TextIndex(tmp_path/'text.db', cache_bytes=1024**2, readers=1) as index:
        index.upsert_batch((i, 'word '*(1+i%19)+('rare ' if i%7 else ''),
                            {'chars': i*7}) for i in range(257))
        index.rebuild_block_max(block_size=16)
        with index._lease() as c:
            expected = index._search(c, 'word rare', 100, {'chars': ('range', 500, 1500)}, 'any', 'fts5')
            templates, bindings = set(), []
            class Recording:
                def execute(self, sql, params=()):
                    if sql.startswith('WITH d(id)'):
                        templates.add(sql)
                        bindings.append(len(params))
                    return c.execute(sql, params)
                def __getattr__(self, name):
                    return getattr(c, name)
            def authorizer(action, table, column, database, trigger):
                if action == sqlite3.SQLITE_READ and table == 'documents':
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK
            c.set_authorizer(authorizer)
            try:
                actual = index._search(Recording(), 'word rare', 100, {'chars': ('range', 500, 1500)}, 'any', 'block-max-wand')
            finally:
                c.set_authorizer(None)
            assert actual[:2] == expected[:2]
            assert len(templates) == 1
            assert len(bindings) > 1 and set(bindings) == {128+1001}


def test_reader_statement_cache_is_bounded_separately_from_page_cache(tmp_path, monkeypatch):
    connect = sqlite3.connect
    settings = []
    def recording(*args, **kw):
        settings.append(kw.get('cached_statements'))
        return connect(*args, **kw)
    monkeypatch.setattr(sqlite3, 'connect', recording)
    with TextIndex(tmp_path/'text.db', cache_bytes=4*1024**2, readers=4) as index:
        assert settings == [64, 16, 16, 16, 16]
        assert index.stats()['reader_statement_cache_entries'] == 16
