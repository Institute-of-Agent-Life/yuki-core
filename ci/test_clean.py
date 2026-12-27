"""A file clean.py claimed stays when anything changed it after the claim checked it, also where its change time
cannot show the change."""
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

CI = Path(__file__).resolve().parent
sys.path.insert(0, str(CI / 'v4'))
import clean  # noqa: E402


@unittest.skipUnless(hasattr(os, 'setxattr'), 'only Linux sets an extended attribute through os')
class ClaimedAttributes(unittest.TestCase):
    def test_a_new_extended_attribute_on_a_claimed_empty_file_is_a_change_even_at_the_same_change_time(self):
        # Linux's tmpfs moves a change time only at the kernel's clock tick: in the arm64 container 1998 of 2000
        # setxattr calls right after a rename left it as it was (ci-arm64/f/tmpfs-ctime-xattr-probe.txt). The
        # stat calls here show the change time the claim saw, as such a tick does.
        real_lstat, real_fstat = os.lstat, os.fstat

        def frozen(read, seen):
            def call(*args, **kwargs):
                now = read(*args, **kwargs)
                return SimpleNamespace(st_mode=now.st_mode, st_dev=now.st_dev, st_ino=now.st_ino,
                                       st_size=now.st_size, st_mtime_ns=now.st_mtime_ns, st_ctime_ns=seen)
            return call
        # The win runner mounts ext4 at /tmp for this xattr probe. Its inner tmpfs lacks user xattrs.
        directory = "/tmp" if os.environ.get("YUKI_WIN_IMAGE") else None
        for tagged in (False, True):
            with self.subTest(tagged=tagged), TemporaryDirectory(dir=directory) as tmp:
                place = Path(tmp) / 'tagged.bin'
                place.write_bytes(b'')
                handle = os.open(place, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    info = os.lstat(place)
                    item = clean.Claimed(place, place, info, handle, changed=os.fstat(handle).st_ctime_ns,
                                         digest=clean.claimed_digest(place, handle),
                                         attributes=clean.attributes(place, handle))
                    if tagged:
                        os.setxattr(place, 'user.kept', b'v')
                    with patch.object(clean.os, 'lstat', frozen(real_lstat, item.changed)), \
                            patch.object(clean.os, 'fstat', frozen(real_fstat, item.changed)):
                        kept = clean.unchanged(item)
                finally:
                    os.close(handle)
                self.assertEqual(kept, not tagged)


if __name__ == '__main__':
    unittest.main()
