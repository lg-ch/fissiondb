"""Run from outside the checkout against an installed wheel (no pytest needed)."""
from pathlib import Path
from tempfile import TemporaryDirectory
import ctypes as C
import json
import numpy as np

from fissiondb import Collection, IndexMapping, compile_query
from fissiondb.native import CASCADE_VARIANTS, cascade_library, text_library
from fissiondb.collection_backup import create as backup, restore
from fissiondb.collection_compact import compact

for prefix, total in CASCADE_VARIANTS:
    library = C.CDLL(str(cascade_library(prefix, total)))
    library.sc_bits.restype = C.c_uint32
    library.sc_total_bits.restype = C.c_uint32
    assert library.sc_bits() == prefix and library.sc_total_bits() == total
assert text_library().is_file()
import fissiondb.console as console
assert (Path(console.__file__).with_name('web')/'index.html').is_file()

mapping = IndexMapping(768, 'installed-smoke', {
    'body':'text', 'language':'keyword', 'revision':'int64', 'date':'timestamp'})
vector = np.zeros(768, 'f4'); vector[0] = 1
with TemporaryDirectory(prefix='fission-installed-') as directory:
    root = Path(directory)
    with Collection.create(root/'index', mapping, start_worker=False, query_sessions=2) as index:
        receipt = index.upsert(1, vector, {'body':'installed smoke', 'language':'fr',
            'revision':2**53+1, 'date':'2026-11-26T00:00:00Z'}, operation_id='add')
        assert index.count == 0
        assert index.publish() == receipt.sequence
        query = compile_query('FROM "test-*" SEARCH HYBRID(text=:q, vector=:v) '
            'WHERE revision = :r LIMIT 1', {'q':'smoke','v':vector.tolist(),'r':2**53+1}, mapping=mapping)
        result = index.search(query.vector, query.text, mode=query.mode, where=query.where, top_k=1)
        assert result[0] == [1]
        assert index.documents()['rows'][0]['metadata']['revision'] == 2**53+1
        index.upsert(1, -vector, {'body':'replacement', 'language':'en'}, operation_id='replace')
        index.publish()
        assert index.search(text='replacement', mode='text')[0] == [1]
    compact(root/'index', root/'consolidated')
    with Collection(root/'consolidated', start_worker=False) as index:
        assert index.count == 1 and index.live.stats()['delta_vectors'] == 0
        assert index.search(text='replacement', mode='text')[0] == [1]
        index.delete(1, operation_id='delete')
    backup(root/'consolidated', root/'snapshot')
    restore(root/'snapshot', root/'restored')
    with Collection(root/'restored', start_worker=False) as index:
        assert index.count == 1 and index.live.stats()['pending'] == 1
        index.publish()
        assert index.count == 0 and index.search(vector)[0] == []
print(json.dumps({'installed_smoke':'passed','native_variants':len(CASCADE_VARIANTS)}))
