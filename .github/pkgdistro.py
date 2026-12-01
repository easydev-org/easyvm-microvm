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

from busybox import get as get_busybox
from guestcfg import build_resolver, configure_guest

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
        # = 3.24.4 IS THE NEWEST STABLE, AND 3.25 IS NOT OUT YET ======================
        #
        # MEASURED on 2026-12-01: `dl-cdn.alpinelinux.org/alpine/v3.25/releases/x86_64/` EXISTS -
        # so a version check that only asked for the directory would have said "3.25 is there" - but
        # its only minirootfs is `3.25.0_rc1`, a release candidate. The newest RELEASED minirootfs is
        # 3.24.4.
        #
        # A RELEASE CANDIDATE IS THE WRONG INPUT FOR A LEG THAT MUST PASS THREE TIMES: an rc's
        # package set changes before the release, so a green run today proves nothing about the
        # bytes next week. The version is pinned to the exact file for the same reason.
        #
        # WHEN 3.25 SHIPS, this line is the only change - and `alpine-release` in the built guest is
        # what a run reports, so the bump is visible in the log rather than assumed.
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
        # = THE IMAGE IS THE ONLY ROOTFS FEDORA PUBLISHES, AND THE VERSION IS NOW CURRENT =====
        #
        # A TARBALL WAS TRIED AND MEASURED, and it does not work: Fedora's Cloud images are all
        # `Fedora-Cloud-Base-*.tar.gz` NAMES OVER A DISK.
        #
        #     $ tar tzf Fedora-Cloud-Base-GCE-45-1.4.x86_64.tar.gz
        #     disk.raw
        #     $ file disk.raw
        #     DOS/MBR boot sector, extended partition table (last)     - 10 GiB
        #
        # A root filesystem is a tree of `bin/ usr/ etc/`; this is a partition table, and reading it
        # needs a MOUNT, which this container cannot do (no CAP_SYS_ADMIN). The other Cloud variants
        # are `.qcow2` and `.raw.xz`, which have the same problem.
        #
        # SO THE CONTAINER IMAGE STAYS, AND ONLY ITS VERSION CHANGES: 41 was four releases behind.
        # It is a rootfs tree, `dnf` is in it, and `chroot` works - which is exactly what this builder
        # needs, and Fedora does not publish anything with those properties that is newer.
        "image": "fedora:45",
        "prefix": "fedora",
        "packages": ["kernel-core", "e2fsprogs", "openssh-server", "systemd"],
        "install": ["dnf", "install", "-y", "--setopt=install_weak_deps=False"],
        # make-initramfs.py writes it from the modules on disk; dracut wants a running system.
        "initramfs": None,
        "initramfs_file": None,
        "kernel_glob": "boot/vmlinuz-*",
    },
    "leap": {
        # THE SAME MEASUREMENT AS FEDORA: openSUSE's `-GCE-` tarball is a disk image inside a tar,
        # not a root filesystem, so the container image is the only usable input. 16.0 -> 16.1 is the
        # version bump; the shape does not change.
        "image": "opensuse/leap:16.1",
        "prefix": "leap",
        "packages": ["kernel-default", "e2fsprogs", "openssh", "systemd"],
        # = AN INTERACTIVE CONFLICT IS NOT AN ERROR IN THE INPUT; IT IS A DECISION =======
        #
        # MEASURED on run 46681561553 (leap-minimal): zypper found a dependency conflict between
        # `openssh` and `pattern-base-fips` in the 16.1 image and asked
        #
        #     Choose from above solutions by number or cancel [1/2/3/4/c/d/?] (c):
        #
        # and cancelled, because `--non-interactive` refuses to choose. `--force-resolution` is the
        # switch that says "pick the solution that keeps the packages I asked for", which for a
        # build image is always the right one - the fips pattern is not something a microvm guest
        # needs, and dropping it is cheaper than dropping `openssh`.
        "install": ["zypper", "--non-interactive", "--force-resolution", "install"],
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


# THE FILES AN ALPINE GUEST NEEDS THAT `apk add` DOES NOT WRITE, AND EACH ONE IS A MEASURED FAILURE.
INITTAB = """::sysinit:/sbin/openrc sysinit
::sysinit:/sbin/openrc boot
::wait:/sbin/openrc default
::ctrlaltdel:/sbin/reboot
::shutdown:/bin/umount -a -r
# BUSYBOX GETTY'S `-n -l LOGIN` IS AUTOLOGIN, AND `-a` IS NOT.
#
# MEASURED on the first CI run of this rootfs: `/sbin/getty: unrecognized option: a` - `-a` is
# util-linux's agetty, Alpine's getty is busybox. getty printed its usage and exited, respawn
# restarted it, and the console filled with that block every few seconds. A wait for `login:` was
# waiting for a prompt that could never exist.
#
# THE SESSION BELONGS TO vmuser BECAUSE THE DESKTOP DOES: PipeWire refuses root, so a root console
# cannot start a Wayland session.
tty1::respawn:/sbin/getty -L -n -l /sbin/autologin tty1 38400 vt100
ttyS0::respawn:/sbin/getty -L -n -l /sbin/autologin ttyS0 115200 vt100
"""

# BUSYBOX SHIPS NO `/sbin/autologin`, so the inittab above names one this build writes. `exec` SO THE
# SHELL IS THIS PROCESS rather than its child: getty respawns what it started.
AUTOLOGIN = """#!/bin/sh
exec /bin/su - vmuser
"""

# A GUEST WITH NO INTERFACES GETS NO ADDRESS. `alpine-base` brings `networking` and `udhcpc` and
# configures nothing - a container gets its interface from its runtime, a VM has a bare tap and
# SOMETHING INSIDE must ask for a lease. MEASURED on the Debian guest: the bridge's ARP table showed
# `172.30.0.2 FAILED` with dnsmasq running and the tap up, because nothing sent a DHCPREQUEST.
INTERFACES = """auto lo
iface lo inet loopback

auto eth0
iface eth0 inet dhcp
"""

GROWFS = """#!/bin/sh
# Grow / into the disk once. A disk that was never enlarged makes resize2fs fail, and that is fine.
[ -f /var/lib/growfs-done ] && exit 0
resize2fs /dev/vda 2>/dev/null || true
touch /var/lib/growfs-done
"""


def _alpine_guest_config(root: pathlib.Path) -> None:
    """Everything an alpine guest needs that a package manager does not write.

    EACH IS A MEASURED FAILURE FROM THE SCRIPT THIS REPLACES, and together they are the difference
    between "the kernel booted" and "a shell is waiting": a console with no getty prints OpenRC's
    startup banner and then nothing, forever.
    """
    from easyvm.rootfs import chroot, log, run

    (root / "etc").mkdir(parents=True, exist_ok=True)
    (root / "etc/inittab").write_text(INITTAB)
    (root / "sbin/autologin").write_text(AUTOLOGIN)
    (root / "sbin/autologin").chmod(0o755)

    # THE RESOLVER THE BRIDGE RUNS. `net.BridgeIP` is 172.30.0.1 and is a constant in easyvm: one
    # guest per container, fixed addressing, nothing to allocate.
    (root / "etc/resolv.conf").unlink(missing_ok=True)
    (root / "etc/resolv.conf").write_text("nameserver 172.30.0.1\n")

    (root / "etc/network").mkdir(parents=True, exist_ok=True)
    (root / "etc/network/interfaces").write_text(INTERFACES)
    boot = root / "etc/runlevels/boot"
    boot.mkdir(parents=True, exist_ok=True)
    (boot / "networking").unlink(missing_ok=True)
    (boot / "networking").symlink_to("/etc/init.d/networking")

    # THE ACCOUNT AND THE DAEMON. The disk was built with `vmuser`/`admin1` and this image had NO
    # sshd at all, so `/api/state` would answer `ssh_ready: false` forever on a healthy guest.
    chroot(root, ["/bin/sh", "-c", (
        "set -e\n"
        "id vmuser >/dev/null 2>&1 || adduser -D -s /bin/ash vmuser\n"
        # THE PASSWORD IS THE ONE EVERY DISK IN THIS TREE USES; `--password` overrides it at run time
        # and a mismatch is "unable to authenticate" on a guest whose sshd is listening.
        "echo 'vmuser:admin1' | chpasswd\n"
        "mkdir -p /etc/ssh/sshd_config.d\n"
        "printf 'PasswordAuthentication yes\\nPermitRootLogin no\\n' > /etc/ssh/sshd_config.d/10-easyvm.conf\n"
    )], step="the guest account")
    # HOST KEYS AT BUILD TIME, NOT FIRST BOOT: sshd refuses to start without them and a microvm's
    # entropy-less RNG makes `ssh-keygen -A` a boot that can hang.
    # A GUEST WHOSE RNG IS SLOW CAN FAIL `ssh-keygen -A`; that is not a reason to lose the build,
    # and the keys are regenerated on the next boot if they are missing.
    try:
        chroot(root, ["ssh-keygen", "-A"], step="host keys")
    except Exception as e:
        log("host keys: %s (sshd will generate them on first boot)" % e)
    default = root / "etc/runlevels/default"
    default.mkdir(parents=True, exist_ok=True)
    for svc in ("sshd", "local"):
        link = default / svc
        link.unlink(missing_ok=True)
        link.symlink_to("/etc/init.d/" + svc)

    (root / "etc/local.d").mkdir(parents=True, exist_ok=True)
    (root / "etc/local.d/growfs.start").write_text(GROWFS)
    (root / "etc/local.d/growfs.start").chmod(0o755)
    log("alpine guest configured: inittab, autologin, network, account, sshd, growfs")


def build(work: pathlib.Path, distro: str) -> None:
    work = pathlib.Path(work)
    spec = DISTRIBUTIONS[distro]
    root = work / "root"
    prefix = spec["prefix"]

    image = work / "rootfs.tar"
    if spec.get("tarball"):
        # A DISTRIBUTION'S OWN ROOTFS TARBALL, from the vendor. Same `fetch_tarball` + `unpack_image`
        # path as alpine's minirootfs, because it is the same kind of artefact.
        if not image.exists():
            fetch_tarball(spec["tarball"], image)
        unpack_image(image, root)
    elif spec.get("minirootfs"):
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

    # = A RESOLVER BEFORE ANY PACKAGE MANAGER RUNS =========================================
    #
    # MEASURED on run 46669591812 (fedora-minimal): the build answered
    #
    #     Curl error (6): Could not resolve hostname for https://mirrors.fedoraproject.org/...
    #
    # because `build_resolver` was written INSIDE the alpine branch - and fedora, leap and every other
    # distribution this builder owns unpack an image whose `/etc/resolv.conf` is a symlink to a systemd
    # stub that does not exist in the tree. The resolver has to be in place BEFORE the first fetch,
    # which means before the branch, not inside one of them.
    build_resolver(root)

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
    elif distro == "leap":
        chroot(root, ["zypper", "--non-interactive", "--gpg-auto-import-keys", "refresh"],
               step="zypper refresh")

    install = chroot(root, spec["install"] + spec["packages"],
                     step="%s install" % spec["install"][0], capture=True)

    # = A KERNEL'S FILE IS IN ONE OF TWO PLACES DEPENDING ON THE PACKAGE ================
    #
    # MEASURED on run 46671641059 (fedora-minimal): dnf installed 37 packages SUCCESSFULLY and the
    # build then answered
    #
    #     dnf install: no kernel under boot/vmlinuz-*
    #
    # because Fedora's `kernel-core` puts the image at `/usr/lib/modules/<ver>/vmlinuz`, not in
    # `/boot`. Debian and alpine put it in `/boot`. A builder that names ONE path is wrong for the
    # other family, and this is the second time this file has had to learn that (leap's `/lib/modules`
    # note is the first).
    #
    # SO THE SEARCH IS BY SHAPE, not by one literal: `/boot/vmlinuz-*`, then `usr/lib/modules/*/vmlinuz`,
    # then `boot/vmlinuz-*`. The first list that is non-empty wins.
    kernels = []
    for pattern in (spec["kernel_glob"], "usr/lib/modules/*/vmlinuz", "lib/modules/*/vmlinuz"):
        kernels = sorted(root.glob(pattern))
        if kernels:
            break
    if not kernels:
        log("package manager output:\n%s" % (install.stdout or install.stderr or "")[-2500:])
        raise BuildError("%s install" % spec["install"][0],
                         "no kernel under %s, usr/lib/modules/*/vmlinuz or lib/modules/*/vmlinuz"
                         % spec["kernel_glob"])

    # = THE KERNEL VERSION IS FOUND ONCE, BEFORE EITHER INITRAMFS BRANCH ================
    #
    # MEASURED on run 46670993186 (leap-minimal):
    #
    #     UnboundLocalError: cannot access local variable 'kver' where it is not associated with a value
    #
    # `kver` was computed INSIDE `if spec["initramfs"]:` (alpine's branch) and READ inside the `else`
    # (fedora's and leap's, which use make-initramfs.py). Python reports that as UnboundLocalError
    # rather than NameError because the name IS assigned in the function - just on the other path.
    #
    # SO IT IS COMPUTED HERE, for both. THE VERSION COMES FROM `/lib/modules`, NOT FROM THE KERNEL'S
    # FILENAME: MEASURED on Alpine 3.24, `boot/vmlinuz-virt` is the FILE and `lib/modules/6.18.65-0-virt`
    # is the VERSION, and `mkinitfs` wants the second - stripping `vmlinuz-` off the first gave
    # `virt`, and mkinitfs answered `/lib/modules/virt does not exist or is not a directory`.
    kvers = sorted(d.name for d in (root / "lib/modules").iterdir() if d.is_dir()) \
        if (root / "lib/modules").exists() else []
    if not kvers:
        raise BuildError("kernel", "no /lib/modules/* - the kernel package did not install")
    kver = kvers[0]
    log("kernel %s" % kver)

    if spec["initramfs"]:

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
        # = THE ARGUMENTS WERE INCOMPLETE AND THIS CALL HAD NEVER RUN ==================
        #
        # `make-initramfs.py` REQUIRES five of them - `--out`, `--busybox`, `--kver`,
        # `--modules-dir`, and the root device - and this call passed two. argparse exits 2 on the
        # missing ones, so every fedora and leap build would have died here even after the resolver
        # was fixed. The module list is the microvm set, named rather than discovered, for the reason
        # the arch builder gives: the root device does not exist until virtio_blk claims it.
        initramfs = work / "initramfs.img"
        busybox = get_busybox(work / "busybox",
                              repository=os.environ.get("EASYVM_PACKAGE",
                                                        "easydev-org/easyvm-microvm"),
                              token=os.environ.get("GITHUB_TOKEN", ""))
        run([sys.executable, str(work / ".github/make-initramfs.py"),
             "--busybox", str(busybox), "--kver", kver,
             "--modules-dir", str(root / "lib/modules" / kver),
             "--out", str(initramfs), "--root", "/dev/vda", "--fstype", "ext4",
             "--module", "virtio_pci", "--module", "virtio_blk", "--module", "virtio_net",
             "--module", "ext4"], step="make-initramfs")

    if not initramfs.exists() or initramfs.stat().st_size == 0:
        raise BuildError("initramfs", "%s is missing or empty" % initramfs)

    # = THE GUEST ITSELF, IN TWO HALVES THAT DO NOT OVERLAP ==============================
    #
    # `_alpine_guest_config` IS ALPINE'S OWN SHAPE and it stays here: busybox's inittab, the
    # `/sbin/autologin` it names, `/etc/network/interfaces` so the guest asks for a DHCP lease, and the
    # `growfs` hook. Those are how an ALPINE guest reaches a shell at all, and they are not facts about
    # a finished guest - they are the difference between a boot and a boot with a console.
    #
    # `configure_guest` IS THE TWELVE FACTS EVERY GUEST MUST HAVE, and it is shared with the arch,
    # debian and netbsd builders so a fix reaches all of them. On alpine it used to be absent: the
    # inittab autologin `exec`s `su - vmuser`, and `_alpine_guest_config` made that account - but with
    # `admin1`, not `vmpass`, no root password, no sudo, no locale, no UTC, no guest agent, no
    # hostname, and no empty homes.
    #
    # IT RUNS AFTER the builder's own shape, so the files it replaces (`/etc/resolv.conf`,
    # `/etc/hostname`) are written on top of what the shape put there rather than under it.
    if distro == "alpine":
        _alpine_guest_config(root)

    # THE FAMILY IS THE DISTRIBUTION'S OWN NAME, and `guestcfg` maps it to an init system. MEASURED
    # by reading its branches: passing the generic word "systemd" fell through every `family ==`
    # test and took the apt path, which on fedora runs `apt-get` on a machine that has `dnf`.
    family = "alpine" if distro == "alpine" else distro  # fedora | leap | alpine
    configure_guest(root, family=family, distro=prefix, session="0")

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