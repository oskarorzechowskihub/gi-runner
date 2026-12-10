"""Use the reviewed publisher with a single-purpose KV writer."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener


ORIGIN = "https://sd-gi-projection-writer.oskarorzechowski02.workers.dev"
POINTER = "gi-public/v1/current"
WORKER_USER_AGENT = "Swiat-Dzisiaj-GI-Projection/1.0"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ScopedKv:
    def __init__(self):
        token = os.environ["GI_PROJECTION_WRITER_TOKEN"]
        if len(token) < 32 or token.strip() != token:
            raise ValueError("Invalid projection writer credential")
        self.authorization = "Bearer " + token
        self.connection = build_opener(NoRedirect())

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
        with ThreadPoolExecutor(max_workers=5) as pool:
            list(pool.map(lambda item: self.put(*item), files.items()))

    def pointer(self):
        data = self.key(POINTER, missing_ok=True)
        return json.loads(data) if data is not None else None

    def put_pointer(self, value):
        self.put(POINTER, json.dumps(value, separators=(",", ":")).encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publisher", type=Path, required=True)
    parser.add_argument("--projection", type=Path, required=True)
    args = parser.parse_args()
    from gi_publisher_gate import EXPECTED_SHA256

    if (os.environ.get("GITHUB_ACTIONS"), os.environ.get("GITHUB_REF"), os.environ.get("GITHUB_JOB")) != (
            "true", "refs/heads/main", "portal-projection"):
        raise SystemExit("Projection is restricted to the serialized workflow on main")
    raw = args.publisher.read_bytes()
    if sha256(raw).hexdigest() != EXPECTED_SHA256:
        raise SystemExit("Publisher bytes differ from the signature gate pin")
    namespace = {"__name__": "approved_gi_publisher", "__file__": str(args.publisher)}
    exec(compile(raw, str(args.publisher), "exec"), namespace)
    manifest, files = namespace["read_projection"](args.projection)
    created = datetime.fromisoformat(manifest["generated_at"])
    if not -timedelta(minutes=5) <= datetime.now(timezone.utc) - created <= timedelta(hours=36):
        raise SystemExit("Projection is outside the publication window")
    status = namespace["publish"](ScopedKv(), manifest, files)
    print(json.dumps({"status": status, "generation": manifest["generation"],
                      "generated_at": manifest["generated_at"], "files": len(manifest["files"]),
                      "manifest_sha256": sha256(namespace["encoded"](manifest)).hexdigest()}))


if __name__ == "__main__":
    main()
