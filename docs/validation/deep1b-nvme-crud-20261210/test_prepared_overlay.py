import hashlib
import os
from pathlib import Path
import tempfile
import unittest

from prepared_overlay import check_prepared_overlay, tag_identity


class PreparedOverlayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / 'crud'; self.live = self.output / 'live'
        self.live.mkdir(parents=True)
        (self.root / 'tags').write_bytes(b'fixture-readonly-tags')
        os.link(self.root / 'tags', self.live / 'base-tags.bin')
        for name, value in [('live.log',bytes(64)), ('live.rows',b''), ('ordered-fields.json',b'{}')]:
            (self.live / name).write_bytes(value)
        self.receipt = dict(live=str(self.live), shared_tags_identity=tag_identity(self.live / 'base-tags.bin'),
            private_initial_files={name:dict(identity=tag_identity(self.live / name),
                sha256=hashlib.sha256((self.live / name).read_bytes()).hexdigest())
                for name in ('live.log','live.rows','ordered-fields.json')})

    def test_accepts_prelinked_unchanged_overlay_without_mutation(self):
        before = tag_identity(self.root / 'tags')
        result = check_prepared_overlay(self.receipt,self.output)
        self.assertEqual(result['large_payload_copies'],0)
        self.assertEqual(result['new_hardlinks'],0)
        self.assertEqual(before,tag_identity(self.root / 'tags'))

    def test_rejects_used_attempt(self):
        (self.output / 'contract.json').write_text('{}')
        with self.assertRaises(ValueError):check_prepared_overlay(self.receipt,self.output)

    def test_rejects_modified_journal(self):
        (self.live / 'live.log').write_bytes(bytes(63)+b'x')
        with self.assertRaises(ValueError):check_prepared_overlay(self.receipt,self.output)

    def test_rejects_new_link_after_freeze(self):
        os.link(self.root / 'tags',self.root / 'unexpected-link')
        with self.assertRaises(ValueError):check_prepared_overlay(self.receipt,self.output)

    def test_rejects_redirected_tag(self):
        (self.live / 'base-tags.bin').unlink()
        (self.live / 'base-tags.bin').symlink_to(self.root / 'tags')
        with self.assertRaises(ValueError):check_prepared_overlay(self.receipt,self.output)


if __name__ == '__main__':
    unittest.main()
