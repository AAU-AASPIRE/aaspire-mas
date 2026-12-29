"""Who may give the line orders over HTTP: a key per person (the gateway's ``--keys``).

A key is a random secret, shown once when it is made; the file keeps only its SHA-256 hash (a key is 24 random bytes,
so there is nothing to guess from its hash). It is sent as ``Authorization: Bearer <key>``, and the order is
journaled in the name the key was made for. The file is read again when it changes: a key made or taken away counts at
once. A file that cannot be read lets nobody in.

The key travels as it is over plain HTTP: it keeps out who has none, not who listens on the network.

    python -m aaspire_mas.keys keys.json add anna        # prints anna's key, this once
    python -m aaspire_mas.keys keys.json remove anna
    python -m aaspire_mas.keys keys.json list
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import sys

log = logging.getLogger("aaspire_mas")


def hashed(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Keys:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._read: tuple | None = None
        self._hashes: dict[str, str] = {}

    def names(self) -> dict[str, str]:
        """The hash of each name's key (none where the file cannot be read)."""
        try:
            stat = self.path.stat()
            if (stat.st_mtime_ns, stat.st_size) != self._read:
                found = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(found, dict) or not all(isinstance(h, str) for h in found.values()):
                    raise ValueError("not an object of names and hashes")
                self._hashes, self._read = found, (stat.st_mtime_ns, stat.st_size)
        except (OSError, ValueError) as e:
            log.error("the keys %s cannot be read, nobody can log in: %s", self.path, e)
            self._hashes, self._read = {}, None
        return self._hashes

    def who(self, authorization: str | None) -> str | None:
        """Whose key the header ``Authorization`` carries; None: nobody's."""
        scheme, _, key = (authorization or "").partition(" ")
        given, found = hashed(key.strip()), None
        for name, known in self.names().items():             # all of them, whichever fits
            if hmac.compare_digest(given.encode(), known.encode()):
                found = name
        return found if scheme.lower() == "bearer" and key.strip() else None

    def add(self, name: str) -> str:
        """A new key for ``name`` (the one it had counts no more)."""
        name = name.strip()
        if not name:
            raise ValueError("a key is somebody's: a name")
        key = secrets.token_urlsafe(24)
        self._write({**self._known(), name: hashed(key)})
        return key

    def remove(self, name: str) -> None:
        known = self._known()
        del known[name]
        self._write(known)

    def _known(self) -> dict[str, str]:
        """What is in the file, to be written again: one that cannot be read is not written over."""
        return dict(json.loads(self.path.read_text(encoding="utf-8"))) if self.path.exists() else {}

    def _write(self, hashes: dict[str, str]) -> None:
        new = self.path.with_name(self.path.name + ".new")
        new.write_text(json.dumps(hashes, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(new, self.path)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aaspire_mas.keys", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file")
    parser.add_argument("what", choices=("add", "remove", "list"))
    parser.add_argument("name", nargs="?", default="")
    args = parser.parse_args(argv)
    keys = Keys(args.file)
    try:
        if args.what == "add":
            key = keys.add(args.name)
            print(f"the key of {args.name}, shown this once: {key}")
        elif args.what == "remove":
            keys.remove(args.name)
            print(f"the key of {args.name} counts no more")
        else:
            print("\n".join(sorted(keys.names())) or "no keys")
    except KeyError:
        print(f"{args.name} has no key in {args.file}", file=sys.stderr)
        return 1
    except (OSError, ValueError) as e:
        print(f"{args.file}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
