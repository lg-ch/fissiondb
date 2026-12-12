"""Small adversarial contract tests; no corpus/native engine or benchmark."""
import copy
import importlib.util
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

from common import RUNTIME, header_state, hist, identity, parity, score_bits, sha
import campaign

spec = importlib.util.spec_from_file_location('nvme_bank_preparer', Path(__file__).with_name('prepare.py'))
prepare = importlib.util.module_from_spec(spec); spec.loader.exec_module(prepare)


class Contract(unittest.TestCase):
    def test_real_hardlinks_only_change_admitted_fields(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); path = root / 'tags'; path.write_bytes(b'unchanged payload')
            before = identity(path); digest = sha(path)
            for i in range(4):
                os.link(path, root / str(i))
            after = identity(path)
            prepare.unchanged_except_links(before, after, 4)
            self.assertEqual(sha(path), digest)
            for field in ('device', 'inode', 'size', 'mtime_ns'):
                bad = dict(after); bad[field] += 1
                with self.assertRaises(ValueError):
                    prepare.unchanged_except_links(before, bad, 4)
            bad = dict(after); bad['nlink'] += 1
            with self.assertRaises(ValueError):
                prepare.unchanged_except_links(before, bad, 4)

    def fixture(self, root):
        files = []
        for i, relative in enumerate(RUNTIME):
            target = root / relative; target.parent.mkdir(parents=True, exist_ok=True); target.write_bytes(bytes([i]) * 64)
            digest = sha(target)
            files.append(dict(source='/immutable/' + relative, target=str(target), sha256=digest, copy_sha256=digest,
                              destination_reread_sha256=digest, fsync_file=True, fsync_directory=True,
                              target_identity=identity(target)))
        return dict(status='complete', target_root=str(root), target_device=root.stat().st_dev, files=files)

    def test_migration_requires_exact_runtime_set_and_completed_checks(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); receipt = self.fixture(root)
            self.assertEqual(set(prepare.migration_files(receipt, root)), set(RUNTIME))
            for mutation in ('missing', 'duplicate', 'hash', 'fsync', 'unfinished', 'device'):
                bad = copy.deepcopy(receipt)
                if mutation == 'missing': bad['files'].pop()
                if mutation == 'duplicate': bad['files'].append(copy.deepcopy(bad['files'][0]))
                if mutation == 'hash': bad['files'][0]['destination_reread_sha256'] = 'bad'
                if mutation == 'fsync': bad['files'][0]['fsync_directory'] = False
                if mutation == 'unfinished': bad['status'] = 'copying'
                if mutation == 'device': bad['target_device'] += 1
                with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                    prepare.migration_files(bad, root)

    def test_migration_rejects_replaced_file_and_symlink(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); receipt = self.fixture(root); path = root / RUNTIME[0]
            path.rename(root / 'original'); path.write_bytes(b'x' * 64)
            with self.assertRaises(ValueError): prepare.migration_files(receipt, root)
            path.unlink(); path.symlink_to(root / 'original')
            with self.assertRaises(ValueError): prepare.migration_files(receipt, root)

    def test_empty_header_binding_and_no_append(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name); fingerprint, checksum = 123456, 987654
            (root / 'base-tags.bin').write_bytes(struct.pack('<8s9Q', b'FISBTG01', 1, 1_000_000_000, fingerprint, 1, 1, 1, 1, 80, checksum))
            values = [int.from_bytes(b'MNGRAVL1', 'little'), 1, fingerprint, 1_000_000_000, 128, 524288, 2, 0]
            (root / 'live.log').write_bytes(struct.pack('<8Q', *values))
            self.assertFalse(header_state(root)['bound'])
            values[-1] = checksum; (root / 'live.log').write_bytes(struct.pack('<8Q', *values))
            self.assertTrue(header_state(root)['bound'])
            values[-1] += 1; (root / 'live.log').write_bytes(struct.pack('<8Q', *values))
            with self.assertRaises(ValueError): header_state(root)
            values[-1] = checksum; (root / 'live.log').write_bytes(struct.pack('<8Q', *values) + b'record')
            with self.assertRaises(ValueError): header_state(root)

    def test_parity_checks_order_bits_candidates_and_filter(self):
        row = dict(query_id=7, ids=[1, 2], scores=[.5, .25], stats=dict(entries=20, bytes=100, snapshot=dict(filter_cardinality=30, journal_bytes=64)))
        parity(row, copy.deepcopy(row))
        for field in ('ids', 'scores', 'entries', 'filter', 'bytes', 'journal'):
            bad = copy.deepcopy(row)
            if field == 'ids': bad['ids'].reverse()
            if field == 'scores': bad['scores'][0] = .5000001
            if field == 'entries': bad['stats']['entries'] += 1
            if field == 'filter': bad['stats']['snapshot']['filter_cardinality'] += 1
            if field == 'bytes': bad['stats']['bytes'] += 1
            if field == 'journal': bad['stats']['snapshot']['journal_bytes'] += 1
            with self.subTest(field=field), self.assertRaises(ValueError): parity(bad, row)
        self.assertNotEqual(score_bits([0.0]), score_bits([-0.0]))

    def test_coordinator_rejected_before_launch_if_named_like_worker(self):
        with mock.patch.object(Path, 'read_text', return_value='0::/user.slice/fission-controller.service\n'), \
             mock.patch.object(campaign.subprocess, 'run') as command:
            with self.assertRaisesRegex(ValueError, 'Name the lightweight coordinator'):
                campaign.perform('/tmp/uncreated-proof', '/tmp/uncreated-output', 'fission-deep1b-nvme-test')
            command.assert_not_called()

    def test_nearest_rank_p95_and_invalid_latency(self):
        values = list(range(1, 65))
        self.assertEqual(hist(values), dict(count=64, median=32.5, p95=61.0, maximum=64.0))
        for values in ([], [float('nan')], [float('inf')], [-1.]):
            with self.assertRaises(ValueError): hist(values)


if __name__ == '__main__':
    unittest.main()
