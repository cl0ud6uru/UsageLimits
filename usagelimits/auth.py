"""Local verifier allowlist. Credentials and verifier records never leave this module."""

import base64
import hashlib
import hmac
import os
import re
import stat
from pathlib import Path


def read_private_file(path: str, limit: int) -> bytes:
    """Read a bounded, owner-private regular file without following its final symlink."""
    if not path or not Path(path).is_absolute():
        raise ValueError("invalid private file")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or info.st_uid not in {0, os.geteuid()}
                or info.st_size > limit
            ):
                raise ValueError("invalid private file")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("invalid private file")
            return data
    except OSError:
        raise ValueError("invalid private file") from None


class Allowlist:
    def __init__(self, path: str):
        try:
            records = read_private_file(path, 32768).decode("ascii").splitlines()
            verifiers = set()
            names = set()
            if not 1 <= len(records) <= 256:
                raise ValueError()
            for record in records:
                match = re.fullmatch(r"([a-zA-Z0-9_-]{1,64}) ([0-9a-f]{64})", record)
                if not match:
                    raise ValueError()
                name, hex_digest = match.groups()
                digest = bytes.fromhex(hex_digest)
                if name in names or digest in verifiers:
                    raise ValueError()
                names.add(name)
                verifiers.add(digest)
        except ValueError:
            raise ValueError("invalid agent allowlist") from None
        self._verifiers = tuple(verifiers)

    def accepts(self, authorization: str) -> bool:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            return False
        raw = token.encode("ascii")
        # Canonical unpadded base64url of exactly 32 bytes.
        if base64.urlsafe_b64encode(base64.urlsafe_b64decode(raw + b"="))[:-1] != raw:
            return False
        candidate = hashlib.sha256(raw).digest()
        return bool(sum(hmac.compare_digest(candidate, v) for v in self._verifiers))
