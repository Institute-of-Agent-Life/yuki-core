"""Read W17 test inputs from pinned Git objects without changing the working tree."""
import io
import subprocess

LOCK = "ci/v4/core-tools.lock.json"
CORE = "eee2dacbba8f876366a6c6e5858a91a915a7fd7a"


def git(root, *args, data=None):
    return subprocess.run(["git", "--no-optional-locks", *args], cwd=root, input=data,
                          capture_output=True, check=True).stdout


def committed(root, commit, files):
    """Read blobs from one revision, independent of edits in any checkout."""
    batch = "".join(f"{commit}:{name}\n" for name in files).encode()
    stream = io.BytesIO(git(root, "cat-file", "--batch", data=batch))
    for name, oid in files.items():
        found, kind, size = stream.readline().split()
        if kind != b"blob" or found.decode() != oid:
            raise ValueError("wrong Git object: " + name)
        data = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError("short Git object: " + name)
        yield name, data
