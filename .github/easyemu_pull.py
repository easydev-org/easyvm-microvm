#!/usr/bin/env python3
"""Pull our guest artifacts from ghcr (ghcr.io/easydev-org/easyvm-microvm) by tag.

    python3 .github/easyemu_pull.py --work /work --tags microvm-bzImage rootfs-alpine-minimal-disk ...

Reads GITHUB_TOKEN from the environment. Writes `<work>/<local-name>` for each tag; `.zst` names are
decompressed to their plain `.raw` (the layer is a zstd stream, per bootdistro.py). Best-effort: a
missing tag prints WARN and continues, so the probe reports per-guest SKIP rather than dying.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request

REG = "https://ghcr.io"
REPO_PATH = "easydev-org/easyvm-microvm"

# tag -> local filename under --work
DEFAULT = [
    ("microvm-bzImage",                "microvm-bzImage"),
    ("rootfs-alpine-minimal-disk",     "alpine.raw.zst"),
    ("rootfs-debian-minimal-disk",     "debian.raw.zst"),
    ("freebsd-kern.bin",               "freebsd-kern.bin"),
    ("rootfs-freebsd-minimal-disk",    "freebsd.raw.zst"),
    ("rootfs-netbsd-minimal-MICROVM",  "netbsd-MICROVM"),
    ("rootfs-netbsd-minimal-disk",     "netbsd.raw.zst"),
    ("rootfs-unikraft-minimal-kernel", "unikraft-kernel"),
]


def _get(url: str, headers: dict) -> bytes:
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=240).read()


def _token() -> str:
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    q = REG + "/token?scope=" + urllib.parse.quote("repository:%s:pull" % REPO_PATH)
    return json.loads(_get(q, {"Authorization": "Bearer " + tok}))["token"]


def pull(tag: str, out: str, tok: str) -> None:
    h = {"Authorization": "Bearer " + tok,
         "Accept": ("application/vnd.oci.image.manifest.v1+json,"
                    "application/vnd.docker.distribution.manifest.v2+json")}
    man = json.loads(_get(f"{REG}/v2/{REPO_PATH}/manifests/{tag}", h))
    with open(out, "wb") as f:
        for layer in man["layers"]:
            f.write(_get(f"{REG}/v2/{REPO_PATH}/blobs/{layer['digest']}", h))
    print("pulled %s -> %s (%d bytes)" % (tag, out, os.path.getsize(out)), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/work")
    ap.add_argument("--tags", nargs="*", default=None,
                    help="tag names to pull (default: the guest set)")
    a = ap.parse_args()
    os.makedirs(a.work, exist_ok=True)
    pairs = DEFAULT if not a.tags else [(t, t) for t in a.tags]
    tok = _token()
    for tag, local in pairs:
        dst = os.path.join(a.work, os.path.basename(local))
        try:
            pull(tag, dst, tok)
        except Exception as e:  # noqa: BLE001
            print("WARN pull %s: %s" % (tag, e), flush=True)
    # decompress any .zst streams (zstd layer transport -> plain raw)
    for fn in os.listdir(a.work):
        if fn.endswith(".zst"):
            src = os.path.join(a.work, fn)
            dst = src[:-4]
            subprocess.run(["zstd", "-d", "--force", src, "-o", dst], check=True)
            os.unlink(src)
            print("decompressed %s -> %s" % (src, dst), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
