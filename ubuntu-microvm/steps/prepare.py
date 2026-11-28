#!/usr/bin/env python3
"""ubuntu — PREPARE: build the files this microvm boots, and publish each to its own tag.

= WHAT THIS STAGE IS, AND WHAT IT IS NOT ==============================================

    PREPARE TALKS TO UPSTREAM AND PUSHES TO ghcr. It is the only stage that does. The install stage
    pulls from ghcr and NEVER falls back to a vendor URL, so a leg's bytes are what this
    organisation published rather than whatever a mirror served this afternoon.

    IT NEEDS NO MACHINE. The files are assembled with `chroot` and `mke2fs -d` on a DIRECTORY, which
    is why this is a plain `python3 prepare.py` and not an `easyvm-run-async` leg: a daemon that
    started a qemu here would be a machine nothing uses.

    IT DOES NEED THE TOOLCHAIN AND ROOT - e2fsprogs, util-linux, qemu-utils - and in the client
    image both hold: the process is root and those packages are installed for `seed-ssh.sh`.

= THREE FILES, THREE TAGS =============================================================

    ubuntu-vmlinuz           -> rootfs-ubuntu-vmlinuz
    ubuntu-initramfs         -> rootfs-ubuntu-initramfs
    ubuntu.qcow2             -> rootfs-ubuntu-disk

    ONE TAG PER FILE, because they are independent downloads (the disk is the big one) and a re-push
    of an unchanged kernel transfers nothing. A `.tar` was the old shape, and it existed only because
    `oras` was invoked per FILE; the manifest is already a list of layers.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess

from easyvm.assets import push_many
from easyvm.oci import Registry

# THE FILES THIS GUEST NEEDS, from its own walk's `needs:`. The name is what the console script's
# argv passes to qemu; the tag is where it lives in the package.
OUTPUTS = [('rootfs-ubuntu-vmlinuz', 'ubuntu-vmlinuz'), ('rootfs-ubuntu-initramfs', 'ubuntu-initramfs'), ('rootfs-ubuntu-disk', 'ubuntu.qcow2')]

# THE SCRIPT THAT BUILDS THEM - the repository's own, so this file carries no distro knowledge.
BUILD_SCRIPT = '.github/ubuntu-rootfs.sh'


def _run_build(work: pathlib.Path) -> None:
    """Run the distribution's rootfs script, which writes the files into `work`.

    IT IS A SUBPROCESS AND NOT A REIMPLEMENTATION. The build is `chroot`, a package manager and
    `mke2fs -d`, each with its own flags; a second copy in Python would be 221 measured
    lines to keep in step for no gain.
    """
    script = work / BUILD_SCRIPT
    if not script.exists():
        raise SystemExit("no %s in %s - the repository's own rootfs script is missing"
                         % (BUILD_SCRIPT, work))
    os.chmod(script, 0o755)
    print("=== building %s (chroot + packages + mke2fs, as root)" % BUILD_SCRIPT)
    r = subprocess.run(["sh", str(script), str(work)], cwd=str(work))
    if r.returncode != 0:
        raise SystemExit("the rootfs build failed (exit %d)" % r.returncode)


async def prepare(work: pathlib.Path) -> None:
    """Build the files, then push each to its own tag - all the pushes AT ONCE."""
    work = pathlib.Path(work)

    # THE BUILD IS SYNCHRONOUS AND IT IS THE SLOW PART. It runs in a thread so the loop is free,
    # though there is nothing to overlap it with: the pushes need its files.
    await asyncio.to_thread(_run_build, work)

    missing = [name for _, name in OUTPUTS
               if not (work / name).exists() or (work / name).stat().st_size == 0]
    if missing:
        raise SystemExit("the build did not produce %s" % ", ".join(missing))
    for _, name in OUTPUTS:
        print("  %s: %d MiB" % (name, (work / name).stat().st_size >> 20))

    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    registry = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))

    print("=== pushing %d tags to %s, at once" % (len(OUTPUTS), repo))
    digests = await push_many(registry, [(tag, work / name) for tag, name in OUTPUTS])
    for tag, digest in digests.items():
        print("  %s -> %s" % (tag, digest))


# `python3 prepare.py --work /work`, with NO daemon: this stage builds files and publishes them.
if __name__ == "__main__":
    import sys

    ap = argparse.ArgumentParser(prog="prepare.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    asyncio.run(prepare(pathlib.Path(a.work)))
