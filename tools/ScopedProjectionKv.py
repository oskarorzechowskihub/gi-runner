"""Use the reviewed publisher with a single-purpose KV writer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from gi_projection_input import verify_fresh_input

ORIGIN = "https://sd-gi-projection-writer.oskarorzechowski02.workers.dev"
POINTER = "gi-public/v1/current"
WORKER_USER_AGENT = "Swiat-Dzisiaj-GI-Projection/1.0"
READBACK_DELAYS = (0, 2, 5, 10, 20, 35)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ScopedKv:
    def __init__(self, *, staged_only=False):
        token = os.environ["GI_PROJECTION_WRITER_TOKEN"]
        if len(token) < 32 or token.strip() != token:
            raise ValueError("Invalid projection writer credential")
        self.authorization = "Bearer " + token
        self.connection = build_opener(NoRedirect())
        self.staged_only = staged_only

    def key(self, key, *, missing_ok=False):
        try:
            return self.request(key)
        except HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise

    def put(self, key, data):
        self.request(key, data)

    def request(self, key, data=None):
        headers = {"Authorization": self.authorization, "User-Agent": WORKER_USER_AGENT}
        if data is not None:
            headers["Content-Type"] = "application/octet-stream"
        request = Request(ORIGIN + "/values/" + quote(key, safe=""), data=data, headers=headers,
                          method="GET" if data is None else "PUT")
        with self.connection.open(request, timeout=30) as reply:
            if reply.status != (200 if data is None else 204):
                raise RuntimeError("Unexpected projection writer response")
            return reply.read()

    def values(self, keys):
        keys = tuple(keys)
        with ThreadPoolExecutor(max_workers=5) as pool:
            return dict(zip(keys, pool.map(lambda key: self.key(key, missing_ok=True), keys)))

    def put_files(self, files):
        if self.staged_only and files:
            raise RuntimeError("Staged-only promotion requires all immutable v1 files to exist")
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(lambda item: self.put(*item), files.items()))

    def pointer(self):
        data = self.key(POINTER, missing_ok=True)
        return json.loads(data) if data is not None else None

    def put_pointer(self, value):
        before = self.pointer()
        if (before["current"] if before else None) != value["previous"]:
            raise RuntimeError("The projection pointer changed before the serialized write")
        self.put(POINTER, json.dumps(value, separators=(",", ":")).encode())
        for delay in READBACK_DELAYS:
            if delay:
                sleep(delay)
            actual = self.pointer()
            if actual == value:
                return
            if actual != before:
                raise RuntimeError("The projection pointer changed unexpectedly after the write")
        raise RuntimeError("The projection pointer write is awaiting consistent readback")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publisher", type=Path, required=True)
    parser.add_argument("--projection", type=Path, required=True)
    parser.add_argument("--staged-generation")
    parser.add_argument("--fresh-generation")
    parser.add_argument("--fresh-input-sha256")
    args = parser.parse_args()
    fresh_pin = (args.fresh_generation, args.fresh_input_sha256)
    fresh = any(value is not None for value in fresh_pin)
    if fresh and (not all(fresh_pin) or args.staged_generation is not None):
        parser.error("Fresh GI requires a separate complete pin")
    from gi_publisher_gate import EXPECTED_SHA256

    if (os.environ.get("GITHUB_ACTIONS"), os.environ.get("GITHUB_REF"), os.environ.get("GITHUB_JOB")) != (
            "true", "refs/heads/main", "portal-projection"):
        raise SystemExit("Projection is restricted to the serialized workflow on main")
    raw = args.publisher.read_bytes()
    if sha256(raw).hexdigest() != EXPECTED_SHA256:
        raise SystemExit("Publisher bytes differ from the signature gate pin")
    if fresh:
        try:
            verify_fresh_input(args.projection, *fresh_pin)
        except ValueError as error:
            raise SystemExit(str(error)) from None
    namespace = {"__name__": "approved_gi_publisher", "__file__": str(args.publisher)}
    exec(compile(raw, str(args.publisher), "exec"), namespace)
    manifest, files = namespace["read_projection"](args.projection)
    if args.staged_generation is not None and str(manifest["generation"]) != args.staged_generation:
        raise SystemExit("Signed projection does not match the authorized staged generation")
    if args.fresh_generation is not None and str(manifest["generation"]) != args.fresh_generation:
        raise SystemExit("Signed projection does not match the authorized fresh generation")
    created = datetime.fromisoformat(manifest["generated_at"])
    if not -timedelta(minutes=5) <= datetime.now(timezone.utc) - created <= timedelta(hours=36):
        raise SystemExit("Projection is outside the publication window")
    status = namespace["publish"](ScopedKv(staged_only=args.staged_generation is not None), manifest, files)
    print(json.dumps({"status": status, "generation": manifest["generation"],
                      "generated_at": manifest["generated_at"], "files": len(manifest["files"]),
                      "manifest_sha256": sha256(namespace["encoded"](manifest)).hexdigest()}))


if __name__ == "__main__":
    main()
