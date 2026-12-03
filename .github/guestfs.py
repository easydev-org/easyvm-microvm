#!/usr/bin/env python3
"""easyvm-guestfs (this repository's APPLIANCE POLICY) — which disk and kernel to boot, per filesystem.

THE GENERIC EDITING PRIMITIVE IS `easyvm.guestfs.DiskEditor` in the client package: it attaches a
target disk to an appliance guest as /dev/vdb, runs ops in the guest, and converts the result. It knows
nothing about distributions or ghcr tags.

THIS FILE IS ONLY THE POLICY: `microvm-bzImage` vs a FreeBSD kernel, which published appliance disk to
pull, and which appliance OS goes with which target filesystem:

    linux   ext4, btrfs, xfs     the shared `microvm-bzImage` + `rootfs-alpine-minimal-disk`
    bsd     ufs (UFS2), zfs      the FreeBSD kernel + `rootfs-freebsd-minimal-disk`

WHY THE SPLIT MATTERS: a Linux appliance edits ext4/btrfs/xfs with its own kernel and mkfs; asking a
Linux appliance to write UFS2 (limited, experimental) or ZFS (needs OpenZFS modules) is the fragility
this repository already avoids when it builds those disks - so a BSD target is edited by a BSD
appliance, exactly as `makefs` for the UFS2 disks comes from the FreeBSD toolchain, never Linux.

    python3 .github/guestfs.py --fs ext4 --source in.qcow2 --output out.raw \
        --op 'mkfs.ext4 -F /dev/vdb' --op 'mount /dev/vdb /mnt' ...
"""
from __future__ import annotations

import argparse
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from easyvm.guestfs import DiskEditor  # the generic primitive, from the client package

KERNEL = "microvm-bzImage"
FREEDSD_KERNEL = "freebsd-kern.bin"

# TARGET FILESYSTEM -> (appliance os, the published disk tag it boots from).
APPLIANCE = {
    "ext4": ("linux", "rootfs-alpine-minimal-disk"),
    "btrfs": ("linux", "rootfs-alpine-minimal-disk"),
    "xfs": ("linux", "rootfs-alpine-minimal-disk"),
    "ufs": ("bsd", "rootfs-freebsd-minimal-disk"),
    "zfs": ("bsd", "rootfs-freebsd-minimal-disk"),
}


def say(msg: str) -> None:
    print("guestfs: %s" % msg, flush=True)


def _pull(tag: str, dest: pathlib.Path) -> pathlib.Path:
    """Pull a published appliance disk (a `.raw.zst`) if it is not already on disk, and unpack it."""
    if dest.exists():
        return dest
    from easyvm.oci import Registry
    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    reg = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))
    packed = dest.with_name(dest.name + ".zst")
    say("pulling %s" % tag)
    reg.pull(tag, packed)
    import subprocess
    subprocess.run(["zstd", "-d", "-q", "-f", "--sparse", str(packed), "-o", str(dest)], check=True)
    return dest


def _kernel(work: pathlib.Path, appliance: str) -> pathlib.Path:
    name = KERNEL if appliance == "linux" else FREEDSD_KERNEL
    dest = work / name
    if not dest.exists():
        from easyvm.oci import Registry
        repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
        reg = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))
        tag = "microvm-bzImage" if appliance == "linux" else "freebsd-kern.bin"
        reg.pull(tag, dest)
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guestfs.py",
                                 description="edit a disk image in a per-filesystem appliance guest")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--daemon", default=os.environ.get("EASYVM_HTTP", "http://daemon:8080"))
    ap.add_argument("--fs", required=True, choices=sorted(APPLIANCE),
                    help="the TARGET filesystem; chooses the appliance OS")
    ap.add_argument("--source", required=True, help="the disk to edit")
    ap.add_argument("--source-format", default="qcow2", choices=["qcow2", "raw", "vmdk", "vdi"])
    ap.add_argument("--op", action="append", default=[])
    ap.add_argument("--op-file", default=None)
    ap.add_argument("--output", required=True)
    ap.add_argument("--output-format", default="raw", choices=["raw", "qcow2"])
    ap.add_argument("--size-gib", type=int, default=None)
    ap.add_argument("--zstd", action="store_true")
    a = ap.parse_args(argv)

    work = pathlib.Path(a.work)
    appliance, tag = APPLIANCE[a.fs]
    # THE APPLIANCE DISK IS THE TAG'S NAME + `.raw`; `_pull` caches the unpacked form.
    appliance_disk = work / (tag + ".raw")
    _pull(tag, appliance_disk)
    kernel = _kernel(work, appliance)
    append = ("console=ttyS0 root=/dev/vda rw rootfstype=ext4" if appliance == "linux"
              else "console=ttyS0 root=/dev/vda rw")

    ops = list(a.op)
    if a.op_file:
        ops += [ln for ln in pathlib.Path(a.op_file).read_text().splitlines() if ln.strip()]

    say("appliance=%s disk=%s kernel=%s for fs=%s" % (appliance, appliance_disk.name, kernel.name, a.fs))
    with DiskEditor(work, daemon=a.daemon, appliance_disk=appliance_disk, kernel=kernel,
                    append=append) as ed:
        ed.open(a.source, format=a.source_format)
        for line in ops:
            status, out = ed.run(line)
            if status != 0:
                sys.stderr.write("op failed (%d): %s\n%s\n" % (status, line, out[-2000:]))
                return 1
        result = ed.close(a.output, format=a.output_format, size_gib=a.size_gib, zstd=a.zstd)
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())