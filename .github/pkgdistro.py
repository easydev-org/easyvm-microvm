#!/usr/bin/env python3
"""alpine, fedora and leap root filesystems, in Python — one builder, three package managers.

= THE THREE ARE ONE SHAPE ============================================================

    unpack a registry image, create the device nodes, install a kernel and e2fsprogs with the
    distribution's own package manager, build an initramfs, write the disk. What differs is WHICH
    PACKAGE MANAGER and WHICH KERNEL PACKAGE, and both are a table entry here.

= THE MEASURED DIFFERENCE THAT IS NOT COSMETIC ========================================

    ALPINE'S INITRAMFS IS REBUILT WITH ext4 EXPLICITLY. Its stock one carries 72 modules and ext4 is
    not among them, so a guest whose root is ext4 answers

        mount: /dev/vda: No such device

    and drops to an emergency shell. That is why Alpine's own `mkinitfs -o ... -F ext4` is called
    instead of the default, and why the console walk waits for `vda` before anything else: it is the
    line that proves the kernel claimed the disk.

    FEDORA AND LEAP USE `make-initramfs.py`, WHICH WRITES ONE FROM THE MODULES ON DISK. Their own
    dracut hooks want a running system; this repository's script builds a cpio the kernel can mount.
"""

from __future__ import annotations

import os
import pathlib
import sys

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image,
                           need_files, pull_image, run, to_qcow2, unpack_image)

# ONE ROW PER DISTRIBUTION: the image, the output prefix, the kernel package, the initramfs tool.
DISTRIBUTIONS = {
    "alpine": {
        "image": "alpine:3.21",
        "prefix": "alpine",
        "packages": ["alpine-base", "linux-virt", "mkinitfs", "e2fsprogs", "openssh"],
        "install": ["/sbin/apk", "add", "--no-cache"],
        # `-F ext4` IS THE MEASURED FLAG. Alpine's default initramfs has no ext4 and a disk root
        # then answers `mount: /dev/vda: No such device`.
        "initramfs": ["/sbin/mkinitfs", "-F", "ext4", "-o", "/boot/initramfs-ext4"],
        "initramfs_file": "/boot/initramfs-ext4",
        "kernel_glob": "boot/vmlinuz-*",
    },
    "fedora": {
        "image": "fedora:41",
        "prefix": "fedora",
        "packages": ["kernel-core", "e2fsprogs", "openssh-server", "systemd"],
        "install": ["dnf", "install", "-y", "--setopt=install_weak_deps=False"],
        # make-initramfs.py writes it from the modules on disk; dracut wants a running system.
        "initramfs": None,
        "initramfs_file": None,
        "kernel_glob": "boot/vmlinuz-*",
    },
    "leap": {
        "image": "opensuse/leap:16.0",
        "prefix": "leap",
        "packages": ["kernel-default", "e2fsprogs", "openssh", "systemd"],
        "install": ["zypper", "--non-interactive", "install"],
        "initramfs": None,
        "initramfs_file": None,
        "kernel_glob": "boot/vmlinuz-*",
    },
}


def build(work: pathlib.Path, distro: str) -> None:
    work = pathlib.Path(work)
    spec = DISTRIBUTIONS[distro]
    root = work / "root"
    prefix = spec["prefix"]

    image = work / "rootfs.tar"
    if not image.exists():
        pull_image(spec["image"], image)
    unpack_image(image, root)
    device_nodes(root)

    if distro == "alpine":
        # `/etc/apk/repositories` IS WHAT `apk add` READS, and the image ships it empty in some
        # tags; the two components are written so the kernel package resolves.
        repos = root / "etc/apk/repositories"
        repos.parent.mkdir(parents=True, exist_ok=True)
        base = "https://dl-cdn.alpinelinux.org/alpine/v3.21"
        repos.write_text("%s/main\n%s/community\n" % (base, base))
    elif distro == "leap":
        chroot(root, ["zypper", "--non-interactive", "--gpg-auto-import-keys", "refresh"],
               step="zypper refresh")

    install = chroot(root, spec["install"] + spec["packages"],
                     step="%s install" % spec["install"][0], capture=True)

    kernels = sorted(root.glob(spec["kernel_glob"]))
    if not kernels:
        log("package manager output:\n%s" % (install.stdout or install.stderr or "")[-2500:])
        raise BuildError("%s install" % spec["install"][0],
                         "no kernel under %s" % spec["kernel_glob"])

    if spec["initramfs"]:
        kver = kernels[0].name.removeprefix("vmlinuz-")
        chroot(root, spec["initramfs"] + [kver], step=spec["initramfs"][0])
        initramfs = root / spec["initramfs_file"].lstrip("/")
    else:
        # THE REPOSITORY'S OWN SCRIPT, which builds a cpio from the modules on disk. It is Python,
        # so this is a call rather than a shell pipeline.
        initramfs = work / "initramfs.img"
        run([sys.executable, str(work / ".github/make-initramfs.py"),
             "--root", str(root), "--out", str(initramfs)], step="make-initramfs")

    if not initramfs.exists() or initramfs.stat().st_size == 0:
        raise BuildError("initramfs", "%s is missing or empty" % initramfs)

    raw = work / "rootfs.raw"
    mke2fs_image(root, raw, size_mb=65536)
    to_qcow2(raw, work / (prefix + ".qcow2"))
    raw.unlink(missing_ok=True)

    (work / (prefix + "-vmlinuz")).write_bytes(kernels[0].read_bytes())
    (work / (prefix + "-initramfs")).write_bytes(initramfs.read_bytes())
    need_files(work, [prefix + "-vmlinuz", prefix + "-initramfs", prefix + ".qcow2"])


if __name__ == "__main__":
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    which = os.environ.get("DISTRO", "")
    if which not in DISTRIBUTIONS:
        print("::error::DISTRO must be one of %s, got %r"
              % (", ".join(DISTRIBUTIONS), which), file=sys.stderr)
        sys.exit(1)
    try:
        build(out, which)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: %s-vmlinuz, %s-initramfs, %s.qcow2" % (which, which, which))