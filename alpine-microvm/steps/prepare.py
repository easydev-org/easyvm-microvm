#!/usr/bin/env python3
"""alpine-microvm — PREPARE: build the three files and publish each to its own tag.

= WHAT THIS STAGE IS, AND WHAT IT IS NOT ==============================================

    PREPARE TALKS TO UPSTREAM AND PUSHES TO ghcr. It is the only stage that does. The install stage
    pulls from ghcr and NEVER falls back to a vendor URL - so a leg's bytes are what this
    organisation published, not whatever a mirror served this afternoon.

    IT NEEDS NO MACHINE. A microvm's files are assembled with `chroot`, `apk` and `mke2fs -d` on a
    directory, which is why this is a plain `python3 prepare.py` and not an `easyvm-run-async` leg:
    a daemon that started a qemu here would be a machine nothing uses.

    IT DOES NEED THE SEED TOOLCHAIN (e2fsprogs, util-linux, qemu-utils) and it needs to be ROOT,
    because `mke2fs -d` writes a filesystem and `chroot` enters it. In the client image both hold:
    the process is root and those packages are installed for `seed-ssh.sh`.

= WHY THREE TAGS AND NOT ONE TAR ======================================================

    A microvm boots THREE files and they are independent downloads: the kernel is 12 MiB, the
    initramfs 6 MiB, the disk 70 MiB. One tag per file means a consumer fetches what it needs, a
    re-push of an unchanged kernel transfers nothing (the registry already has that digest), and a
    failed push of the disk leaves the kernel's tag intact.

    A `.tar` was the old shape, and it existed because `oras` was invoked per FILE and a tar made
    three files into one. The manifest is already a list of layers, so the tar was buying nothing.

= THE ENTRY POINT IS `prepare(work)`, NOT `run(vm, work)`

    The runner that drives a machine would give this a daemon it does not want. `prepare` is a
    coroutine so the three pushes happen AT ONCE - see `easyvm.assets.push_many` for the timing.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess

from easyvm.assets import push_many
from easyvm.oci import Registry

# THE THREE FILES, AND THE TAG EACH ONE PUBLISHES TO. The tag is not the filename: a tag has no
# suffix, and a consumer asks for `rootfs-alpine-disk` to get `alpine.qcow2`.
OUTPUTS = [
    ("rootfs-alpine-vmlinuz", "alpine-vmlinuz"),
    ("rootfs-alpine-initramfs", "alpine-initramfs"),
    ("rootfs-alpine-disk", "alpine.qcow2"),
]

# THE SCRIPT THAT BUILDS THEM, and it is the caller's own - this repository owns the rootfs
# knowledge, not the engine. `.github/alpine-rootfs.sh` is 299 lines of apk, mkinitfs and mke2fs.
BUILD_SCRIPT = ".github/alpine-rootfs.sh"


def _run_build(work: pathlib.Path) -> None:
    """Run the rootfs script, which writes the three files into `work`.

    IT IS A SUBPROCESS AND NOT A REIMPLEMENTATION. The build is `apk` inside a chroot, `mkinitfs`
    with the ext4 feature and `mke2fs -d`, and every one of those is a program with its own flags.
    Writing them again in Python would be a second copy of 299 measured lines for no gain.
    """
    script = work / BUILD_SCRIPT
    if not script.exists():
        raise SystemExit("no %s in %s - the repository's own rootfs script is missing"
                         % (BUILD_SCRIPT, work))
    os.chmod(script, 0o755)
    print("=== building the alpine rootfs (apk + mkinitfs + mke2fs, all as root)")
    r = subprocess.run(["sh", str(script), str(work)], cwd=str(work))
    if r.returncode != 0:
        raise SystemExit("the rootfs build failed (exit %d)" % r.returncode)


async def prepare(work: pathlib.Path) -> None:
    """Build the three files, then push each to its own tag - all three pushes AT ONCE."""
    work = pathlib.Path(work)

    # THE BUILD IS SYNCHRONOUS AND IT IS THE SLOW PART (ten minutes of apk). It runs in a thread so
    # the event loop is free, but there is nothing to overlap it with - the pushes need its files.
    await asyncio.to_thread(_run_build, work)

    missing = [name for _, name in OUTPUTS if not (work / name).exists() or
               (work / name).stat().st_size == 0]
    if missing:
        raise SystemExit("the build did not produce %s" % ", ".join(missing))
    for _, name in OUTPUTS:
        print("  %s: %d MiB" % (name, (work / name).stat().st_size >> 20))

    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    registry = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))

    print("=== pushing three tags to %s, at once" % repo)
    digests = await push_many(registry, [(tag, work / name) for tag, name in OUTPUTS])
    for tag, digest in digests.items():
        print("  %s -> %s" % (tag, digest))


# THE ENTRY POINT THE STAGE'S `run:` STEP CALLS.
#
# `python3 prepare.py --work /work`, with NO daemon: this stage builds files and publishes them.
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(prog="prepare.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    asyncio.run(prepare(pathlib.Path(a.work)))