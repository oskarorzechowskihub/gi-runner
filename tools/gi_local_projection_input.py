"""IND-010: local archival copy of one already approved projection input.

Run only on private storage. Supply the generation and SHA-256 from the
existing receipt independently of the files. The destination of recover must
be new, with a single writer. No network, ledger update, upload or promotion.
"""
from argparse import ArgumentParser
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from gi_projection_input import (MAX_BYTES, input_name, pack_input, restore_input,
                                 verify_fresh_input)


def _read(file, identity):
    limit = (MAX_BYTES + 2) // 3 * 4 + 128_000
    with file.open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit or sha256(raw).hexdigest() != identity["manifest_sha256"]:
        raise ValueError("Local copy differs from the expected projection input")
    return raw


def _stage(raw, target, identity):
    restore_input(raw, target)
    verify_fresh_input(target, str(identity["generation"]), identity["manifest_sha256"])


def preserve(source, vault, identity):
    """Preserve exactly the packed input, with create-only and identical replay semantics."""
    file = vault / input_name(identity)
    raw = pack_input(source)
    if sha256(raw).hexdigest() != identity["manifest_sha256"]:
        raise ValueError("Source differs from the expected projection input")
    vault.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=vault) as work:
        _stage(raw, Path(work) / "check", identity)
        candidate = Path(work) / "input"
        with candidate.open("xb") as stream:
            os.chmod(candidate, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        status = "STORED"
        try:
            os.link(candidate, file)  # same filesystem, never replaces an existing version
        except FileExistsError:
            status = "IDENTICAL"
        if _read(file, identity) != raw:
            raise ValueError("Local copy differs after write")
        return status


def recover(vault, target, identity):
    """Validate in a sibling temporary directory before publishing a new local folder."""
    file = vault / input_name(identity)
    if target.exists():
        raise FileExistsError(target)
    raw = _read(file, identity)
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with TemporaryDirectory(dir=target.parent) as work:
        staged = Path(work) / "candidate"
        _stage(raw, staged, identity)
        staged.chmod(0o700)
        if target.exists():
            raise FileExistsError(target)
        staged.rename(target)
    return "RESTORED_LOCAL"


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("preserve", "recover"))
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("--projection", type=Path, required=True)
    parser.add_argument("--generation", required=True)
    parser.add_argument("--manifest-sha256", required=True)
    args = parser.parse_args()
    identity = {"generation": args.generation, "manifest_sha256": args.manifest_sha256}
    if args.action == "preserve":
        status = preserve(args.projection, args.vault, identity)
    else:
        status = recover(args.vault, args.projection, identity)
    print(json.dumps({**identity, "status": status, "release_authorized": False}))


if __name__ == "__main__":
    main()
