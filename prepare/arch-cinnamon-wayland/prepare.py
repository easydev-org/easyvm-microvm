#!/usr/bin/env python3
"""arch-cinnamon-wayland — PREPARE: build it, and publish each file to its own tag.

= WHAT THIS IS ========================================================================

    UPSTREAM -> ghcr, and nothing else. The ONLY stage that talks to a vendor URL. The install stage
    pulls from ghcr and NEVER falls back, so a leg's bytes are what this organisation published.

    NO MACHINE IS NEEDED. The build is `chroot`, a package manager and `mke2fs -d` on a DIRECTORY, so
    this is a plain `python3 prepare.py` rather than an `easyvm-run-async` leg: a daemon that started
    a qemu here would be a machine nothing uses.

    IT DOES NEED ROOT AND THE TOOLCHAIN (e2fsprogs, util-linux, qemu-utils). In the client image both
    hold: the process is root and those packages are installed for `seed-ssh.sh`.

= THE BUILD ===========================================================================

    .github/arch.py .github/arch.py cinnamon-wayland

= THE TAGS ============================================================================

arch-vmlinuz                       rootfs-arch-cinnamon-wayland-vmlinuz
    arch-initramfs                     rootfs-arch-cinnamon-wayland-initramfs
    arch.qcow2                         rootfs-arch-cinnamon-wayland-disk

    ONE TAG PER FILE. They are independent downloads - the disk is the big one - and a re-push of an
    unchanged kernel transfers nothing because the registry already has that digest.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys

from easyvm.assets import push_many
from easyvm.oci import Registry

# THE FILES THIS ARTIFACT PRODUCES, and the tag each one publishes to.
OUTPUTS = [('rootfs-arch-cinnamon-wayland-vmlinuz', 'arch-vmlinuz'), ('rootfs-arch-cinnamon-wayland-initramfs', 'arch-initramfs'), ('rootfs-arch-cinnamon-wayland-disk', 'arch.qcow2')]

BUILD_SCRIPT = '.github/arch.py'
# THE VARIABLE THE SCRIPT READS FOR ITS VARIANT, and the value: `DESKTOP=gnome`, `DESKTOP=1`, or
# nothing at all for a distribution with one build.
BUILD_ENV = {'DESKTOP': 'cinnamon-wayland'}


def _run_build(work: pathlib.Path) -> None:
    """Run the distribution's own rootfs script - not a reimplementation of it.

    THE BUILDER IS PYTHON AND IS RUN BY THE SAME INTERPRETER: it writes into the directory it is given and
    reads its variant from `BUILD_ENV`. Passing the variant as an argument instead would build the
    default (`DESKTOP=0`), which for a desktop artifact is a guest with no screen.
    """
    script = work / BUILD_SCRIPT
    if not script.exists():
        raise SystemExit("no %s in %s - the repository's own rootfs script is missing"
                         % (BUILD_SCRIPT, work))
    os.chmod(script, 0o755)
    env = dict(os.environ)
    env.update(BUILD_ENV)
    print("=== building %s %s" % (BUILD_SCRIPT, BUILD_ENV or ""))
    # A PYTHON BUILDER, RUN BY THE SAME INTERPRETER. It is `python3 <builder> <out>`, with the
    # variant in the environment - the contract the shell had, without the shell.
    r = subprocess.run([sys.executable, str(script), str(work)], cwd=str(work), env=env)
    if r.returncode != 0:
        raise SystemExit("the build failed (exit %d)" % r.returncode)


async def prepare(work: pathlib.Path) -> None:
    """Build the files, then push each to its own tag - all the pushes AT ONCE."""
    work = pathlib.Path(work)

    # THE BUILD IS SYNCHRONOUS AND IT IS THE SLOW PART (ten to forty minutes of packages). It runs in
    # a thread so the loop is free, though nothing can overlap it: the pushes need its files.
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
    import argparse

    ap = argparse.ArgumentParser(prog="prepare.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    asyncio.run(prepare(pathlib.Path(a.work)))
