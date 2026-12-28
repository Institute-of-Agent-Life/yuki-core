"""Give an isolated test file a real extended attribute without changing access."""
import errno
import os
import stat
import struct
import sys


def tag(path):
    try:
        os.setxattr(path, "user.kept", b"v")
    except OSError as error:
        if sys.platform != "linux" or error.errno != errno.EOPNOTSUPP:
            raise
        # Some WSL tmpfs kernels support POSIX ACLs but no user namespace. An explicit
        # mask matching the group bits keeps this ACL extended while preserving file mode.
        mode = stat.S_IMODE(os.stat(path).st_mode)
        group = mode >> 3 & 7
        entries = [(1, mode >> 6 & 7), (4, group), (16, group), (32, mode & 7)]
        acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", key, bits, 0xffffffff)
                                           for key, bits in entries)
        os.setxattr(path, "system.posix_acl_access", acl)
        if stat.S_IMODE(os.stat(path).st_mode) != mode or os.getxattr(path, "system.posix_acl_access") != acl:
            raise RuntimeError("extended ACL did not round-trip with the same access mode")
