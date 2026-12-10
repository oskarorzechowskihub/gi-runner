"""Read and authenticate the pinned public-GI publisher from its private repository."""
import argparse
import base64
import binascii
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

EXPECTED_BLOB = "da0e9eb2e417b1ce9b52cc122c1b3945925b207c"
EXPECTED_SHA256 = "f5d135d82d2af2b1bc5548e4c37cfd3db3e37a5fececd2b0e4c4da567f7af29b"
EXPECTED_SIZE = 11239
PRINCIPAL = "sd-gi-publisher"


class VerificationError(ValueError):
    """The reviewed commit or publisher was not verified."""


def git_object_id(kind, raw):
    header = f"{kind} {len(raw)}\x00".encode("ascii")
    return sha1(header + raw, usedforsecurity=False).hexdigest()


def approved_ssh_key(text, fingerprint):
    match = re.fullmatch(r"ssh-ed25519 ([A-Za-z0-9+/]{68})(?: [^\r\n]*)?", text.strip())
    if not match:
        raise VerificationError("a single owner-approved Ed25519 public key is required")
    encoded = match.group(1)
    raw = base64.b64decode(encoded, validate=True)
    prefix = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"
    if len(raw) != len(prefix) + 32 or not raw.startswith(prefix):
        raise VerificationError("invalid Ed25519 public key encoding")
    calculated = "SHA256:" + base64.b64encode(sha256(raw).digest()).decode("ascii").rstrip("=")
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", fingerprint) or calculated != fingerprint:
        raise VerificationError("the public key does not match the approved SSH fingerprint")
    return f"ssh-ed25519 {encoded}"


def verify_commit(document, commit, key):
    if document.get("sha") != commit:
        raise VerificationError("GitHub returned a different commit")
    evidence = document.get("verification")
    if not isinstance(evidence, dict) or evidence.get("verified") is not True or evidence.get("reason") != "valid":
        raise VerificationError("GitHub has not verified the pinned commit")
    payload_text = evidence.get("payload")
    armor = evidence.get("signature")
    if not isinstance(payload_text, str) or not isinstance(armor, str) or not re.fullmatch(
        r"-----BEGIN SSH SIGNATURE-----\n(?:[A-Za-z0-9+/=]+\n)+-----END SSH SIGNATURE-----\n?",
        armor,
    ):
        raise VerificationError("the verified commit must have an SSH signature")
    payload = payload_text.encode("utf-8")
    headers, separator, body = payload.partition(b"\n\n")
    if not separator or b"\x00" in payload or b"\r" in payload or not headers.startswith(b"tree "):
        raise VerificationError("invalid signed Git commit payload")
    if any(line.startswith(b"gpgsig") for line in headers.splitlines()):
        raise VerificationError("invalid embedded signature header in payload")
    signature = armor.rstrip("\n").encode("ascii")
    signed_raw = headers + b"\ngpgsig " + signature.replace(b"\n", b"\n ") + separator + body
    if git_object_id("commit", signed_raw) != commit:
        raise VerificationError("signed Git commit object does not match the reviewed SHA")

    with TemporaryDirectory(prefix="sd-gi-verify-") as directory:
        root = Path(directory)
        allowed_signers = root / "allowed_signers"
        signature_path = root / "commit.sig"
        allowed_signers.write_bytes(f'{PRINCIPAL} namespaces="git" {key}\n'.encode("ascii"))
        signature_path.write_bytes(signature + b"\n")
        result = subprocess.run(
            ["ssh-keygen", "-Y", "verify", "-f", str(allowed_signers), "-I", PRINCIPAL,
             "-n", "git", "-s", str(signature_path)],
            input=payload, capture_output=True, timeout=15, check=False,
        )
        if result.returncode:
            raise VerificationError("the commit signature is not from the approved key")


def verify_publisher(commit, approved_key, get_json, *, approved_fingerprint, repository, publisher_path):
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise VerificationError("an exact commit SHA is required")
    key = approved_ssh_key(approved_key, approved_fingerprint)
    source = re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/([A-Za-z0-9_.-]{1,100})", repository)
    if not source or source[1] in {".", ".."}:
        raise VerificationError("a protected publisher repository is required")
    if not re.fullmatch(r"scripts/[A-Za-z0-9_-]+\.py", publisher_path):
        raise VerificationError("a protected publisher script path is required")
    repo = "repos/" + repository
    verify_commit(get_json(f"{repo}/git/commits/{commit}"), commit, key)
    file = get_json(f"{repo}/contents/{publisher_path}?ref={commit}")
    if (
        file.get("path") != publisher_path or file.get("type") != "file"
        or file.get("encoding") != "base64" or file.get("size") != EXPECTED_SIZE
        or file.get("sha") != EXPECTED_BLOB or not isinstance(file.get("content"), str)
    ):
        raise VerificationError("GitHub returned different or incomplete publisher metadata")
    raw = base64.b64decode("".join(file["content"].split()), validate=True)
    if len(raw) != EXPECTED_SIZE or git_object_id("blob", raw) != EXPECTED_BLOB or sha256(raw).hexdigest() != EXPECTED_SHA256:
        raise VerificationError("downloaded publisher bytes do not match the reviewed blob and SHA-256")
    return raw


def github_get(path):
    result = subprocess.run(
        ["gh", "api", "--hostname", "github.com", "--method", "GET", path],
        capture_output=True, timeout=25, check=False,
    )
    if result.returncode:
        raise VerificationError("GitHub read failed for the pinned portal repository")
    document = json.loads(result.stdout)
    if not isinstance(document, dict):
        raise VerificationError("invalid GitHub response")
    return document


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        raw = verify_publisher(
            args.commit, os.environ.get("GI_PORTAL_PUBLISHER_SSH_PUBLIC_KEY", ""), github_get,
            approved_fingerprint=os.environ.get("GI_PORTAL_PUBLISHER_SSH_FINGERPRINT", ""),
            repository=os.environ.get("SD_PUBLISHER_REPOSITORY", ""),
            publisher_path=os.environ.get("SD_PUBLISHER_PATH", ""),
        )
        with args.output.open("xb") as target:
            target.write(raw)
    except (ValueError, OSError, subprocess.SubprocessError, binascii.Error) as error:
        detail = str(error) if isinstance(error, VerificationError) else "verification could not be completed"
        parser.exit(1, f"Publisher blocked: {detail}\n")
    print(json.dumps({"status": "PUBLISHER_VERIFIED", "commit": args.commit,
                      "git_blob": EXPECTED_BLOB, "sha256": EXPECTED_SHA256}))


if __name__ == "__main__":
    main()
