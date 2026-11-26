"""HTTP smoke of the installed wheel; run from outside the checkout with -I.

No pytest, source-tree paths, external services or persistent collections.
"""
import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import fissiondb
from fissiondb.console import Catalog, ConsoleServer


package = Path(fissiondb.__file__).resolve().parent
prefix = Path(sys.prefix).resolve()
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--allow-system-install', action='store_true',
                    help='For a clean container with the wheel installed under sys.prefix')
options = parser.parse_args()
if (sys.prefix == sys.base_prefix and not options.allow_system_install) or not package.is_relative_to(prefix):
    raise AssertionError('Run this smoke using the wheel installed in an isolated virtual environment')


def run():
    mapping = {'version': 1, 'vector': {'dimensions': 768, 'model': 'installed-http-smoke',
                                      'metric': 'cosine'},
               'fields': {'body': 'text', 'category': 'keyword', 'revision': 'int64',
                          'published_at': 'timestamp'}}
    vector = [1.0] + [0.0] * 767
    eligible_vector = [.6, .8] + [0.0] * 766
    revision = 2**63 - 1
    lower, upper = 2**53+1, 2**53+4
    with TemporaryDirectory(prefix='fission-installed-http-') as directory:
        root = Path(directory)
        collections = root/'collections'
        collections.mkdir()
        catalog = Catalog([collections], root/'catalog.json')
        server = None
        thread = None
        try:
            server = ConsoleServer(('127.0.0.1', 0), catalog)
            thread = threading.Thread(target=server.serve_forever, name='installed-console-smoke')
            thread.start()
            url = f'http://127.0.0.1:{server.server_port}'

            def api(path, body=None, expected=200):
                data = None if body is None else json.dumps(body, allow_nan=False).encode('utf8')
                request = Request(url+path, data, {'Content-Type': 'application/json'})
                try:
                    with urlopen(request, timeout=30) as response:
                        status, payload = response.status, json.load(response)
                except HTTPError as error:
                    status, payload = error.code, json.load(error)
                if status != expected:
                    raise AssertionError(f'{path}: HTTP {status}, expected {expected}: {payload}')
                return payload

            def wait(job):
                deadline = time.monotonic() + 30
                while time.monotonic() < deadline:
                    rows = api('/api/indexes')['jobs']
                    found = next(row for row in rows if row['id'] == job['id'])
                    if found['state'] in ('done', 'failed'):
                        if found['state'] != 'done':
                            raise AssertionError(f'Console job failed: {found}')
                        return
                    time.sleep(.02)
                raise AssertionError(f'Console job timed out: {job["id"]}')

            # Fetch real packaged assets through their public HTTP routes.
            for path, content_type in (('/', 'text/html'), ('/app.js', 'text/javascript'),
                                       ('/documents.js', 'text/javascript'), ('/style.css', 'text/css')):
                with urlopen(url+path, timeout=10) as response:
                    assert response.status == 200
                    assert response.headers.get_content_type() == content_type
                    assert len(response.read()) > 100

            indexes = {}
            for name in ('installed-a', 'installed-b'):
                created = api('/api/create', {'name': name, 'mapping': mapping}, expected=202)
                wait(created['job'])
                key = indexes[name] = created['id']
                receipt = api(f'/api/indexes/{key}/upsert', {
                    'doc_id': 7, 'vector': eligible_vector, 'operation_id': 'initial-'+name,
                    'document_json': json.dumps({'body': 'installed smoke', 'category': 'news',
                                                 'revision': revision,
                                                 'published_at': lower if name=='installed-a' else upper-1})})
                assert receipt['sequence'] > 0 and receipt['accepted_at'] > 0 and not receipt['visible']
                if name == 'installed-a':
                    # A neighboring int64 must not match through JS/double rounding.
                    api(f'/api/indexes/{key}/upsert', {
                        'doc_id': 8, 'vector': vector, 'operation_id': 'neighbor',
                        'document_json': json.dumps({'body': 'smoke smoke smoke', 'category': 'news',
                                                     'revision': revision-1, 'published_at': lower})})
                # Every decoy is more relevant to the vector/text query. Exact
                # date boundaries, missing dates and category must exclude it.
                for doc,date,category in ((9,lower-1,'news'),(10,upper,'news'),
                                          (11,None,'news'),(12,lower,'other')):
                    document = {'body':'smoke '*32,'category':category,'revision':revision}
                    if date is not None: document['published_at'] = date
                    api(f'/api/indexes/{key}/upsert', {
                        'doc_id':doc,'vector':vector,'operation_id':f'decoy-{doc}',
                        'document_json':json.dumps(document)})
                wait(api(f'/api/indexes/{key}/flush', {}, expected=202)['job'])

            without_dates = api('/api/query', {
                'query': 'FROM "installed-*" SEARCH HYBRID(text=:q, vector=:v) '
                         'WHERE category="news" AND revision=:r LIMIT 10',
                'parameters_json': json.dumps({'q':'smoke','v':vector,'r':revision})})
            assert without_dates['hits'][0]['id'] in (9,10,11)
            assert {hit['id'] for hit in without_dates['hits']} == {7,9,10,11}
            result = api('/api/query', {
                'query': 'FROM "installed-*" SEARCH HYBRID(text=:q, vector=:v) '
                         'WHERE category="news" AND revision=:r '
                         'AND published_at>=:lo AND published_at<:hi LIMIT 10',
                'parameters_json': json.dumps({'q': 'smoke', 'v': vector, 'r': revision,
                                               'lo':lower,'hi':upper})})
            assert {(hit['index'], hit['index_id'], hit['id']) for hit in result['hits']} == {
                (name, key, 7) for name, key in indexes.items()}
            assert result['mode'] == 'hybrid'
            assert result['stats']['global_bm25']['documents'] == 11
            assert all(hit['score'] > 0 for hit in result['hits'])
            for key in indexes.values():
                document = api(f'/api/indexes/{key}/documents/7')
                assert document['metadata']['revision'] == revision
                assert document['metadata']['published_at'] in (lower,upper-1)
                assert document['typed_metadata'] and document['dimension'] == 768

            resources = api('/api/indexes?pattern=installed-*')
            totals = resources['totals']
            assert totals['indexes'] == totals['loaded'] == totals['tracked_indexes'] == 2
            assert totals['tracked_bytes'] > 0 and resources['process']['rss_bytes'] > 0
            assert totals['allocated_bytes'] > 0 and totals['logical_bytes'] > 0
            assert sum(row['documents'] for row in resources['indexes']) == 11
            one = api('/api/indexes?pattern=installed-a')
            assert one['totals']['indexes'] == 1
            assert one['totals']['allocated_bytes'] <= totals['allocated_bytes']

            for key in indexes.values():
                wait(api(f'/api/indexes/{key}/unload', {}, expected=202)['job'])
            assert api('/api/indexes')['totals']['loaded'] == 0
        finally:
            if server is not None:
                if thread is not None and thread.is_alive():
                    server.shutdown()
                server.server_close()
            try:
                if thread is not None:
                    thread.join(timeout=10)
                    if thread.is_alive():
                        raise AssertionError('Console HTTP thread did not stop')
            finally:
                catalog.close()
    return {'installed_console_smoke': 'passed', 'package': str(package),
            'dimensions': 768, 'collections': 2, 'typed_int64': revision,
            'query': 'global-BM25 hybrid pattern with category, exact timestamp range and int64',
            'timestamp_range': [lower,upper], 'assets': 'served'}


if __name__ == '__main__':
    print(json.dumps(run(), sort_keys=True))
