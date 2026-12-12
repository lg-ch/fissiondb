"""Final bounded provenance check, outside all served measurements."""
import hashlib
import json
from pathlib import Path
import time

WORK = Path(__file__).resolve().parent


def sha(path):
    result = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(8 * 1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def main():
    config = json.loads((WORK/'config.json').read_text())
    initial = json.loads((WORK/'initialization.json').read_text())
    sources = []
    for row in initial['source_identity_before_and_after']:
        path = Path(row['path']); stat = path.stat()
        actual = dict(path=str(path), device=stat.st_dev, inode=stat.st_ino,
                      bytes=stat.st_size, mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)
        assert actual == row, str(path)
        sources.append(actual)
    truth = json.loads((WORK/'native-truth-a1/report.json').read_text())
    for path, row in truth['sources'].items():
        stat = Path(path).stat()
        actual = dict(device=stat.st_dev, inode=stat.st_ino, size=stat.st_size,
                      mtime_ns=stat.st_mtime_ns, ctime_ns=stat.st_ctime_ns)
        assert actual == row, path
        sources.append(dict(path=path, **actual))
    library = json.loads((WORK/'native/source-verification-438b5987.json').read_text())
    for row in [library['library'], *library['local_compiler_dependencies']]:
        assert sha(Path(row['path'])) == row['sha256'], row['path']
    metadata = Path(config['live'])/'base-tags.bin'
    digest = sha(metadata)
    assert digest == '1301a445231d6ed4b2bd263ba53e5bd1ac454bfac915e00044bd83b49017de89'
    assert sha(Path(config['truth'])) == truth['truth_sha256']
    result = dict(status='pass', checked_unix_ns=time.time_ns(),
        immutable_source_identities_unchanged=sources,
        native_library_and_23_dependencies_unchanged=True,
        base_tags_sha256=digest, truth_sha256=truth['truth_sha256'],
        source_validation='Identity comparison for large original files, full SHA for new metadata and small code/reference artifacts; no new whole-vector hash scan.')
    with (WORK/'final-source-verification.json').open('x') as out:
        json.dump(result,out,indent=2);out.write('\n')
    print(json.dumps(result))


if __name__ == '__main__': main()
