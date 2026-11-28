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
        # NOT A CONTAINER IMAGE. Alpine publishes a MINIROOTFS - a tarball of a root filesystem meant
        # to be chrooted into - and that is what the script this replaces used. MEASURED on the first
        # real build (run 46177760643): `alpine:3.21` from the registry answered
        #
        #     /sbin/apk install: exit 5: required by: world[openssh]
        #
        # because the container image's apk database and the packages its own release expects are not
        # the same set a fresh minirootfs has. The minirootfs is the artefact designed for this.
        "image": None,
        # 3.24 IS THE CURRENT STABLE, and this file pinned 3.21 because the shell script it replaced
        # pinned 3.21. A version is a DECISION, not a constant to copy: MEASURED, Alpine publishes
        # one repository per MINOR release, and v3.24's latest minirootfs is 3.24.4.
        "minirootfs": "https://dl-cdn.alpinelinux.org/alpine/v3.24/releases/x86_64/"
                      "alpine-minirootfs-3.24.4-x86_64.tar.gz",
        "prefix": "alpine",
        "packages": ["alpine-base", "linux-virt", "mkinitfs", "e2fsprogs", "openssh"],
        "install": ["/sbin/apk", "add", "--no-cache"],
        # THE FEATURES ARE EDITED INTO `/etc/mkinitfs/mkinitfs.conf`, WHICH IS WHAT THE SCRIPT THIS
        # REPLACES DID. `-F ext4` ADDS a feature to the default list; it does not REMOVE the
        # default's gaps, and `CONFIG_VIRTIO_BLK=m` means virtio_blk is a MODULE that must be named
        # or the guest never finds /dev/vda. MEASURED: `-F ext4` alone produced an initramfs whose
        # only modules were ext4, jbd2, mbcache and three crc32s - no virtio_blk, no virtio_pci.
        "initramfs": ["/sbin/mkinitfs", "-o", "/boot/initramfs-ext4"],
        "initramfs_features": "ext4 virtio_blk virtio_pci ata_piix sd_mod",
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


def fetch_tarball(url: str, dest: pathlib.Path, *, attempts: int = 3) -> pathlib.Path:
    """Download a plain file, resuming nothing and retrying everything.

    A MINIROOTFS IS 3 MiB, so a resume buys nothing; what matters is that a truncated file is never
    left under the final name, because the next run would unpack three quarters of a root filesystem
    and fail in a way that names no cause.
    """
    import urllib.request
    dest = pathlib.Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(1, attempts + 1):
        try:
            log("fetch %s" % dest.name)
            with urllib.request.urlopen(url, timeout=300) as r, open(part, "wb") as f:
                while True:
                    chunk = r.read(1 << 20)
                    if not chunk:
                        break
                    f.write(chunk)
            part.replace(dest)
            log("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
            return dest
        except Exception as e:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise BuildError("fetch %s" % dest.name, str(e)) from e
            log("attempt %d/%d failed (%s)" % (attempt, attempts, e))
    raise BuildError("fetch %s" % dest.name, "unreachable")


def build(work: pathlib.Path, distro: str) -> None:
    work = pathlib.Path(work)
    spec = DISTRIBUTIONS[distro]
    root = work / "root"
    prefix = spec["prefix"]

    image = work / "rootfs.tar"
    if spec.get("minirootfs"):
        # A MINIROOTFS ARRIVES AS A `.tar.gz`, and it goes through `unpack_image` like every other
        # image - which means `tar`, not `tarfile`. MEASURED: a tree unpacked with `tarfile` answers
        # `/sbin/apk --version` and runs `/bin/sh`, and then `apk add` fails with
        #
        #     ERROR: busybox-1.37.0-r14.trigger: failed to execute: No such file or directory
        #
        # on files that exist; the same tarball unpacked with `tar -xzf` installed 54 packages. The
        # difference is directory modes and hard links.
        if not image.exists():
            fetch_tarball(spec["minirootfs"], image)
        unpack_image(image, root)
    else:
        if not image.exists():
            pull_image(spec["image"], image)
        unpack_image(image, root)
    device_nodes(root)

    if distro == "alpine":
        # THE MIRROR IS WRITTEN EXPLICITLY, at the version the IMAGE is - not at one this file
        # picked. MEASURED on the first real build (run 46177760643): a hard-coded `v3.21` against an
        # image that had moved answered
        #
        #     /sbin/apk install: exit 5: required by: world[openssh]
        #
        # - apk could not resolve the package because the repository index was for another release.
        # The image's own `/etc/alpine-release` is the authority on which release it is.
        release = "3.24"
        marker = root / "etc/alpine-release"
        if marker.exists():
            # `/etc/alpine-release` IS `3.21.0` AND THE REPOSITORY PATH IS `v3.21`. MEASURED on the
            # first local run of this build: taking the file verbatim produced
            #
            #     WARNING: fetching .../alpine/v3.21.0/main: No such file or directory
            #     ERROR: unable to select packages: alpine-base (no such package)
            #
            # - every package "did not exist" because the INDEX did not. A patch release is not a
            # repository: Alpine publishes one repository per MINOR version.
            raw = marker.read_text().strip()
            parts = raw.split(".")
            if len(parts) >= 2:
                release = "%s.%s" % (parts[0], parts[1])
        base = "https://dl-cdn.alpinelinux.org/alpine/v" + release
        repos = root / "etc/apk/repositories"
        repos.parent.mkdir(parents=True, exist_ok=True)
        repos.write_text("%s/main\n%s/community\n" % (base, base))
        log("alpine release %s, repositories written to %s" % (release, base))

        # THE CHROOT NEEDS A RESOLVER. MEASURED in the script this replaces: the image ships
        # `/etc/resolv.conf` as a SYMLINK to a systemd stub that does not exist in a tree dumped out
        # of an image, so apk answers `temporary failure in name resolution` and installs nothing.
        # A REAL FILE is written - the guest gets its own at boot.
        resolv = root / "etc/resolv.conf"
        resolv.unlink(missing_ok=True)
        if pathlib.Path("/etc/resolv.conf").exists():
            resolv.write_text(pathlib.Path("/etc/resolv.conf").read_text())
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
        # THE VERSION COMES FROM `/lib/modules`, NOT FROM THE KERNEL'S FILENAME.
        #
        # MEASURED on Alpine 3.24: `boot/vmlinuz-virt` is the FILE and `lib/modules/6.18.65-0-virt`
        # is the VERSION, and `mkinitfs` wants the second. Stripping `vmlinuz-` off the first gave
        # `virt`, and mkinitfs answered
        #
        #     /lib/modules/virt does not exist or is not a directory
        #
        kvers = sorted(d.name for d in (root / "lib/modules").iterdir() if d.is_dir()) \
            if (root / "lib/modules").exists() else []
        if not kvers:
            raise BuildError("kernel", "no /lib/modules/* - the kernel package did not install")
        kver = kvers[0]
        log("kernel %s" % kver)

        if spec.get("initramfs_features"):
            conf = root / "etc/mkinitfs/mkinitfs.conf"
            if conf.exists():
                text = conf.read_text()
                import re as _re
                m = _re.search(r'^features="([^"]*)"', text, _re.M)
                if m:
                    have = m.group(1).split()
                    want = [f for f in spec["initramfs_features"].split() if f not in have]
                    if want:
                        conf.write_text(text.replace(m.group(0),
                            'features="%s"' % " ".join(have + want)))
                        log("initramfs features += %s" % " ".join(want))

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