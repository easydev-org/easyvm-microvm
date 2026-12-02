#!/usr/bin/env python3
"""easyvm — a distribution's rootfs, configured by BOOTING it.

    python3 .github/bootseed.py --work /work --distro arch --desktop i3

= THE FLOW, AND WHAT IT REPLACES ====================================================

    BEFORE (chroot):                     NOW (boot):
      fetch rootfs.tar.xz                  fetch rootfs.tar.xz
      unpack to a directory                unpack to a directory
      write /etc/mtab by hand              write a boot hook (a FILE)
      pacman-key --init                    mke2fs -d the tree into a disk
      chroot pacman -S --disable-sandbox   boot the disk
      patch /proc, /dev/pts, machine-id    the guest runs its own `pacman -S`
      mke2fs -d                            it powers off
      publish                              publish

EVERY LINE OF THE OLD MIDDLE SECTION WAS A HACK FOR RUNNING A PACKAGE MANAGER ON A HOST IT DOES NOT
BELONG TO. A real machine needs none of them, so the guest is booted and does its own work.

= WHAT THE SEEDER DOES, AND WHY IT IS SHORT =========================================

`bash` inside the guest, as root: `pacman -Sy`, `pacman -S <packages>`, `systemctl enable ...`, and
then `echo EASYVM-BOOTSTRAP-DONE > /dev/console`. The twelve facts `guestcfg.configure_guest` writes are
ALREADY IN THE TREE - they are file writes, which need no chroot and no guest - so the seeder only
does the things that genuinely need to run: install packages and enable units.

= THE DISK ========================================================================

`mke2fs -d <tree> <disk.raw>` builds the ext4 from the directory with NO MOUNT, which is what every
image in this repository already does.MEASURED: it is how `mke2fs_image` has always worked, and it is
the reason this flow needs no CAP_SYS_ADMIN at either end.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import seedboot

from easyvm.asyncvm import AsyncEasyVM
from easyvm.oci import Registry
from easyvm.assets import push_many

# THE SHARED KERNEL. Every Linux guest boots `microvm-bzImage`, built once by `.github/kernel.py`.
KERNEL = "microvm-bzImage"

MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"


def say(msg: str) -> None:
    print("bootseed: %s" % msg, flush=True)


def run(argv: list[str], *, step: str, cwd: pathlib.Path | None = None) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def qemu_args(disk: pathlib.Path, kernel: pathlib.Path, *, memory: int = 2048) -> list[str]:
    """The kernel and the disk, over the transports `-machine microvm` actually has.

    THE SAME VECTOR `arch-microvm/steps/console.py` boots with, and for the same measured reasons:
    `virtio-blk-device` (the MMIO form; there is no PCIe), `virtio-net-device` on a tap, and the
    QGA port on `virtio-serial-device` + `virtserialport`.
    """
    return [
        "-machine", MACHINE,
        "-cpu", "Skylake-Client-v4", "-smp", "4", "-m", str(memory),
        "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
        "-device", "virtio-serial-device",
        "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
        "-serial", "file:console.log",
        "-drive", "file=%s,if=none,format=raw,discard=unmap,id=target" % disk.name,
        "-device", "virtio-blk-device,drive=target",
        "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
        "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
        "-kernel", kernel.name,
        "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
    ]


def bootstrap_script(*, packages: list[str], manager: str, extra: str = "") -> str:
    """The `easyvm-bootstrap.sh` the guest runs as root on first boot."""
    if manager == "pacman":
        install = ("pacman -Sy --noconfirm\npacman -S --noconfirm --needed %s"
                   % " ".join(packages))
        enable = "systemctl enable sshd qemu-guest-agent"
    elif manager == "apt":
        install = ("apt-get update -qq\n"
                   "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends %s"
                   % " ".join(packages))
        enable = "systemctl enable ssh sshd qemu-guest-agent 2>/dev/null || true"
    elif manager == "dnf":
        install = "dnf install -y %s" % " ".join(packages)
        enable = "systemctl enable sshd qemu-guest-agent"
    elif manager == "zypper":
        install = "zypper -n install %s" % " ".join(packages)
        enable = "systemctl enable sshd qemu-guest-agent"
    elif manager == "xbps":
        install = "xbps-install -S -y %s" % " ".join(packages)
        enable = "systemctl enable sshd qemu-guest-agent 2>/dev/null || true"
    else:
        raise SystemExit("no seeder for package manager %r" % manager)
    return """#!/bin/sh
# The easyvm seeder, run INSIDE the guest as root on its first boot. Written by bootseed.py.
# IT IS SHORT ON PURPOSE: the twelve facts `configure_guest` writes are already in the tree, because
# they are file writes and need no guest. Only these need to RUN.
set -eux
%s
%s
%s
echo EASYVM-BOOTSTRAP-DONE > /dev/console
""" % (install, enable, extra)


async def build(work: pathlib.Path, *, tree: pathlib.Path, disk: pathlib.Path, packages: list[str],
                manager: str, extra: str = "", memory: int = 2048) -> None:
    work = pathlib.Path(work)
    kernel = work / KERNEL
    if not kernel.exists():
        raise SystemExit("no %s in %s - the shared kernel must be pulled first" % (KERNEL, work))

    # A DISK FROM THE TREE, WITH NO MOUNT. This is the ext4 builder every image here uses.
    raw = disk
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", str(tree), "-b", "4096",
         str(raw), "4096M"], step="mke2fs (ext4 from a directory, no mount)")

    body = bootstrap_script(packages=packages, manager=manager, extra=extra)
    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    text = await seedboot.run(vm, work, tree=tree, disk=raw.name,
                              args=qemu_args(raw, kernel, memory=memory),
                              script=body, family="systemd", boot_marker="Linux version")
    say("guest configured (%d bytes of console)" % len(text))


def main() -> int:
    ap = argparse.ArgumentParser(prog="bootseed.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--tree", required=True, help="the unpacked root filesystem")
    ap.add_argument("--disk", required=True, help="where the raw disk is written and then configured")
    ap.add_argument("--manager", required=True, help="pacman | apt | dnf | zypper | xbps")
    ap.add_argument("--packages", required=True, help="space-separated package names")
    ap.add_argument("--extra", default="", help="extra shell for the seeder")
    ap.add_argument("--memory", type=int, default=2048)
    a = ap.parse_args()
    asyncio.run(build(pathlib.Path(a.work), tree=pathlib.Path(a.tree),
                      disk=pathlib.Path(a.disk), packages=a.packages.split(),
                      manager=a.manager, extra=a.extra, memory=a.memory))
    return 0


if __name__ == "__main__":
    sys.exit(main())
