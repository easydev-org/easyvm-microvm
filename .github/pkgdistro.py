#!/usr/bin/env python3
"""alpine's root filesystem, in Python — the one distribution this builder still owns.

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
from guestcfg import build_resolver, configure_guest, fetch_tarball, lxc_rootfs_url

# ONE ROW PER DISTRIBUTION: the image, the output prefix, the kernel package, the initramfs tool.
DISTRIBUTIONS = {
    "alpine": {
        # = FROM LXC, LIKE EVERY OTHER ROW ==================================================
        #
        # Alpine's own `alpine-minirootfs-*.tar.gz` is the canonical artefact and was used here before;
        # LXC's `rootfs.tar.xz` is the same kind of thing (a rootfs TREE, not a container image and not
        # a disk) built from it. ONE upstream with ONE lookup is the arrangement of this file, so the
        # source moved with the rest.
        #
        # NOT A REGISTRY IMAGE, AND THAT WAS MEASURED: `alpine:3.21` pulled from a container registry
        # answered
        #
        #     /sbin/apk install: exit 5: required by: world[openssh]
        #
        # because a container image's apk database is not the set a fresh rootfs has.
        "lxc": {"distro": "alpine", "release": "3.24"},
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
        # = NO `linux-virt`, AND NO INITRAMFS, BECAUSE THE KERNEL IS OURS =================
        #
        # THE KERNEL PACKAGE USED TO BE HERE. `linux-virt` is 13 MiB and carries
        # `CONFIG_VIRTIO_BLK=m` - a MODULE - so the guest needed an INITRAMFS (built by `mkinitfs`,
        # with `initramfs_features` naming virtio_blk or the guest never found /dev/vda).
        #
        # THE KERNEL IS NOW BUILT BY `.github/kernel.py` FROM Linux 7.3.7 WITH FIRECRACKER'S MICROVM
        # CONFIG, and MEASURED on that build:
        #
        #     CONFIG_VIRTIO_BLK=y   CONFIG_VIRTIO_MMIO=y   =m: 0
        #
        # ZERO MODULES AND VIRTIO BUILT IN means NO INITRAMFS AT ALL: the kernel mounts its own root
        # filesystem. So `mkinitfs`, `initramfs_features` and `initramfs_file` are all gone, and
        # `kernel_glob` is gone with them - this builder no longer produces a kernel, it produces a
        # ROOT FILESYSTEM and nothing else.
        #
        # `kmod` STAYS IN THE PACKAGES because userspace tools (`modprobe`, `lsmod`) are part of a
        # normal Alpine system even when the running kernel has no modules.
        "packages": ["alpine-base", "kmod", "e2fsprogs", "openssh"],
        "install": ["/sbin/apk", "add", "--no-cache"],
        "kernel_glob": None,
    },

    # = VOID LINUX: RUNIT AND XBPS, WHICH IS NEITHER SYSTEMD NOR OPENRC ================
    #
    # Void publishes an official ROOTFS tarball - not a container image, not a disk - so this is the
    # same `tarball` path as every other vendor artefact here:
    #
    #     https://repo-default.voidlinux.org/live/current/void-x86_64-ROOTFS-<date>.tar.xz
    #
    # MEASURED 2026-12-02: 47 MiB (glibc) / 35 MiB (musl), and `tar tJf` shows a plain directory
    # tree (`./bin/`, `./etc/`, `./var/`) - the shape `unpack_image` wants.
    #
    # WHY IT IS WORTH A SEVENTH DISTRIBUTION: Void is the only glibc distribution here whose init is
    # RUNIT. Every other row is systemd (arch, debian, fedora, opensuse) or openrc (alpine) or BSD rc.
    # A guest that boots Void proves the harness is not accidentally coupled to systemd's unit
    # layout - `runsvdir` supervises `/var/service`, a symlink farm with no equivalent anywhere else
    # in this file. It is also a rolling release built from source, so its package set differs from
    # every binary distribution above.
    #
    # = BOTH LIBCs ARE ROWS, BECAUSE THEY ARE DIFFERENT SYSTEMS =======================
    #
    # `void` (glibc) and `void-musl` are two separate artifacts, not one with a flag: the libc is
    # statically part of every binary in the tree, so a guest built against musl is a different
    # machine. Void publishes both (`void-x86_64-ROOTFS-*` and `void-x86_64-musl-ROOTFS-*`), and
    # images.linuxcontainers.org has both as variants (`default` and `musl`).
    #
    # = THE GUEST AGENT IS A GLIBC BINARY, AND THAT IS THE ONE REAL DIFFERENCE =========
    #
    # `qemu-guest-agent` from void's repository is built for the guest's OWN libc, so it is installed
    # per row like any other package - no special case. What musl-ness changes is the set of
    # binaries that will RUN: `guestcfg`'s helper calls into the tree use the guest's own shell and
    # coreutils, which exist for musl too.
    "void": {
        # FROM LXC NOW, LIKE EVERY OTHER ROW. Its own ROOTFS tarball is equally good, but the point of
        # this file's arrangement is ONE upstream with ONE lookup: a version bump is an edit to
        # `release` and nothing else. `current` is void's only channel - it is a ROLLING release and
        # publishes no version numbers to pin.
        "lxc": {"distro": "voidlinux", "release": "current"},
        "prefix": "void",
        # THE ROOTFS IS MINIMAL BY DESIGN. It carries `base-files`, `xbps` and busybox and little
        # else; `xbps-install` is what makes it a usable guest. `kmod` for modprobe/lsmod as on
        # alpine; `e2fsprogs` for resize2fs; `openssh` for sshd, which `guestcfg` enables.
        "packages": ["base-system", "kmod", "e2fsprogs", "openssh"],
        # `-S` syncs the repository index, `-y` answers yes. Without `-S` on a fresh ROOTFS, xbps
        # answers "package not found" for every name because it has no index yet.
        "install": ["/usr/bin/xbps-install", "-S", "-y"],
        # NO KERNEL, for the same reason as alpine: the microvm bzImage is built by `.github/kernel.py`
        # with virtio built in and no modules, so this build produces a ROOT FILESYSTEM only.
        "kernel_glob": None,
    },

    # = VOID, MUSL BUILT: THE SAME DISTRIBUTION AGAINST A DIFFERENT LIBC ================
    #
    # Its own artifact (`void-musl.qcow2` -> `rootfs-void-musl-minimal-disk`) because the libc is in
    # every binary: a musl guest is not a variant of a glibc one, it is a different system that
    # happens to share a package manager.
    #
    # MEASURED 2026-12-02: `images.linuxcontainers.org/images/voidlinux/current/amd64/musl/` has a
    # `rootfs.tar.xz` just like `default`, so the same lookup works with `"variant": "musl"`.
    "void-musl": {
        "lxc": {"distro": "voidlinux", "release": "current", "variant": "musl"},
        "prefix": "void-musl",
        "packages": ["base-system", "kmod", "e2fsprogs", "openssh"],
        "install": ["/usr/bin/xbps-install", "-S", "-y"],
        "kernel_glob": None,
    },

    # = openSUSE LEAP 16.1: STABLE, SYSTEMD, ZYPPER =====================================
    #
    # = THE "LEAP HAS ONLY DISK IMAGES" NOTE WAS WRONG, AND THIS ROW IS THE CORRECTION ===
    #
    # The reason Leap was excluded from the catalogue was: "its only rootfs is a disk image that has
    # to be mounted". That is true of `Leap-16.1-Minimal-VM.x86_64-*.qcow2` - but it is NOT true of
    # the appliance directory, which also publishes a plain root filesystem:
    #
    #     https://download.opensuse.org/distribution/leap/16.1/appliances/
    #         opensuse-leap-image.x86_64-1.0.0-networkd-Build3.30.tar.xz     34.8 MiB
    #         opensuse-leap-image.x86_64-networkd.tar.xz                    (same file, "latest")
    #
    # MEASURED 2026-12-02: 7191 entries, a directory tree (`bin/ boot/ dev/ etc/ home/ lib/ ...`), and
    # `etc/os-release` says `NAME="openSUSE Leap" VERSION="16.1"`. `zypper` and `rpm` are inside.
    #
    # STABLE ONLY, AS ASKED: 16.1 is the release; `tumbleweed` (rolling) is deliberately not a row.
    #
    # THE EXACT BUILD IS PINNED, not the `-networkd.tar.xz` symlink: the symlink tracks whatever the
    # newest build is, so two runs a month apart would build two different systems from one line.
    #
    # = IT SHIPS NO sshd, SO ONE IS INSTALLED - AND `zypper` NEEDS TWO THINGS FIRST =====
    #
    # The `-networkd` image is LXC's minimal container rootfs: systemd + systemd-networkd and no
    # server daemons. `openssh`, `kmod` and `e2fsprogs` are installed by the chroot below, exactly as
    # alpine's spec does - and `guestcfg`'s systemd branch then enables `sshd`.
    #
    # MEASURED, in a chroot over the unpacked tarball, and BOTH failed the obvious way:
    #
    # 1. `zypper` answered
    #
    #        libgpgme error in 'gpgme_ctx_set_engine_info': <GPGME> Invalid crypto engine
    #
    #    on EVERY repository - not a signature problem, a gpgconf one. `gpgconf --check-programs`
    #    said why: `Fatal: failed to open '/dev/null': No such file or directory`. The tarball's
    #    `dev/` is EMPTY, and `device_nodes(root)` (called above) is what puts the `1,3` node there.
    #    `--no-gpg-checks` does NOT help: the engine is broken before verification starts. NO FIX IS
    #    NEEDED - it works once the node exists - but a build that skipped `device_nodes` would fail
    #    here with a message that names neither the node nor the cause.
    #
    # 2. `--no-recommends` IS NOT A `zypper install` FLAG here (`The flag --no-recommends is not
    #    known.`; zypper 1.14.101). It is a global option on newer zypper, not a subcommand one, so it
    #    is not passed.
    #
    # 3. AND THE ROOTFS SHIPS `crypto-policies` 3.1 WHILE `repo-oss` STILL CARRIES 2.1, so installing
    #    `openssh` is refused:
    #
    #        cannot install both crypto-policies-...-160100.3.1.noarch and ...-160100.2.1.noarch
    #        not installable providers: openssh-clients-...-160100.2.4.x86_64[openSUSE:repo-oss]
    #
    #    zypper offers four solutions; this spec takes the one that touches no version at all - REMOVE
    #    `patterns-base-fips`, the only thing pulling the older `crypto-policies` in - and installs
    #    `openssh` cleanly after it. The pattern is a meta-package of FIPS policy files, not a
    #    dependency of `openssh` itself.
    "opensuse": {
        # FROM images.linuxcontainers.org NOW, the same upstream as debian, fedora and ubuntu below.
        # The vendor tarball this replaced (opensuse-leap-image.*-networkd.tar.xz) was already a
        # directory tree, so nothing about the build changes - but ONE upstream for every row is
        # easier to keep current than seven, and LXC rebuilds daily.
        "lxc": {"distro": "opensuse", "release": "16.1"},
        "prefix": "opensuse",
        # `-n` is non-interactive, zypper's answer to apt's `-y`.
        "packages": ["openssh", "kmod", "e2fsprogs"],
        "install": ["/usr/bin/zypper", "-n", "install"],
        # A COMMAND RUN BEFORE `install`, because the version conflict above has no package-manager
        # flag that resolves it the way this does. `remove` is non-fatal if the pattern is absent
        # (`|| true`), so a future rootfs that does not ship it builds the same way.
        "pre_install": [["/bin/sh", "-c",
                         "/usr/bin/zypper -n remove patterns-base-fips || true"]],
        "kernel_glob": None,
        # THE FAMILY IS `leap` FOR `guestcfg`, whose systemd branch keys on that name - it enables
        # `ssh.socket`/`ssh.service` with `systemctl` and writes `sshd_config.d`. The directory on
        # disk is `opensuse`; the two names are for different readers.
        "family": "leap",
    },

    # = DEBIAN: THE ONLY OFFICIAL ARTEFACT IS A disk.raw, SO LXC'S TREE IS THE INPUT ======
    #
    # MEASURED: `debian-13-genericcloud-amd64.tar.xz` (231 MiB) contains EXACTLY ONE entry -
    # `disk.raw` - a partitioned, formatted disk. Reaching into it needs `mount`, which this container
    # cannot do (no CAP_SYS_ADMIN), so the previous options were `debootstrap` from apt (a new tool,
    # and a package set decided by whatever the mirror held that hour).
    #
    # images.linuxcontainers.org publishes the same system as `rootfs.tar.xz`, a plain tree -
    # MEASURED 15696 entries, `systemd` + `apt`/`dpkg`, NO sshd and NO cloud-init - so the chroot
    # below installs the daemon exactly as it does for alpine.
    #
    # `trixie` IS DEBIAN 13, THE CURRENT STABLE. `forky` (testing) and `bookworm` (oldstable) are one
    # line away and are deliberately not rows.
    "debian": {
        "lxc": {"distro": "debian", "release": "trixie"},
        "prefix": "debian",
        "packages": ["openssh-server", "kmod", "e2fsprogs"],
        "install": ["/usr/bin/apt-get", "install", "-y", "--no-install-recommends"],
        "kernel_glob": None,
    },

    # = FEDORA: THE OFFICIAL ARTEFACT IS OCI, WHICH NEEDS umoci; LXC'S IS A TREE =========
    #
    # MEASURED: `Fedora-Container-Base-Generic-45-*.oci.tar.xz` (71 MiB) is an OCI layout
    # (`index.json`, `oci-layout`, `blobs/sha256/...`) that has to be `umoci unpack`ed before there is
    # a rootfs. LXC publishes `rootfs.tar.xz` directly - MEASURED, `systemd` + `dnf`/`rpm`, no sshd.
    #
    # 45 IS THE CURRENT STABLE (`dl.fedoraproject.org/.../releases/45/` exists; 43 is two releases
    # behind). Fedora's own tested policy: newest stable only.
    "fedora": {
        "lxc": {"distro": "fedora", "release": "45"},
        "prefix": "fedora",
        "packages": ["openssh-server", "kmod", "e2fsprogs"],
        "install": ["/usr/bin/dnf", "install", "-y"],
        "kernel_glob": None,
    },

    # = UBUNTU: LXC HAS THE SAME TREE AS ubuntu-base, AND ONE UPSTREAM IS THE POINT ======
    #
    # `ubuntu-base-*.tar.gz` from cdimage.ubuntu.com is already a good input (34 MiB tree). This row
    # uses LXC's copy instead so that EVERY distribution in this file comes from one host with one
    # lookup - the version can then be bumped by editing `release` and nothing else.
    #
    # = `resolute` IS 26.04, THE NEWEST STABLE, AND IT WAS MEASURED RATHER THAN ASSUMED =
    #
    # MEASURED 2026-12-02 by reading `usr/lib/os-release` out of each LXC rootfs:
    #
    #     jammy      Ubuntu 22.04.5 LTS
    #     noble      Ubuntu 24.04.5 LTS
    #     resolute   Ubuntu 26.04.1 LTS      <- newest STABLE
    #     stonking   Ubuntu 26.10            <- NOT LTS, so not the newest stable
    #
    # `etc/os-release` IS A SYMLINK to `usr/lib/os-release` in these images, which is why the version
    # is read from the latter: `tar -O ./etc/os-release` answers empty and names no reason.
    "ubuntu": {
        "lxc": {"distro": "ubuntu", "release": "resolute"},
        "prefix": "ubuntu",
        "packages": ["openssh-server", "kmod", "e2fsprogs"],
        "install": ["/usr/bin/apt-get", "install", "-y", "--no-install-recommends"],
        "kernel_glob": None,
        # UBUNTU IS DEBIAN FOR EVERY PURPOSE `guestcfg` HAS: apt, dpkg, systemd, `useradd`, PAM. Its
        # own name is not one of the families `guestcfg` branches on, so passing `"ubuntu"` would fall
        # through every `family ==` test exactly as the generic word `"systemd"` once did.
        "family": "debian",
    },
}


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
    if spec.get("lxc"):
        # = THE UPSTREAM IS images.linuxcontainers.org, WHICH PUBLISHES A PLAIN ROOTFS =====
        #
        # MEASURED per distribution (see `lxc_rootfs_url` for how the newest build is found): each
        # image directory carries `rootfs.tar.xz`, a DIRECTORY TREE - debian/trixie is 15696 entries
        # starting `./bin`, `./boot/`, `./etc/` - not a `disk.raw` and not an OCI layout.
        #
        # SO THIS REPLACES TWO TOOLS THAT ARE OTHERWISE NEEDED, WITH NONE:
        #
        #   debian   the ONLY official artefact is `debian-*-genericcloud-amd64.tar.xz`, which is a
        #            single `disk.raw` inside a tarball - MEASURED, `tar tJf` gives exactly one line.
        #            Reaching it needs `mount`, which this container cannot do (no CAP_SYS_ADMIN), so
        #            the alternative was `debootstrap` from apt.
        #   fedora   the official artefact is `Fedora-Container-Base-Generic-*.oci.tar.xz`, an OCI
        #            layout that needs `umoci unpack` before there is a tree.
        #
        # Both are ONE LINE here now. The distro/release are in the spec, the newest build is looked
        # up, and the tarball goes through the same `unpack_image` as everything else.
        lxc = spec["lxc"]
        url = lxc_rootfs_url(lxc["distro"], lxc["release"],
                             variant=lxc.get("variant", "default"))
        if not image.exists():
            fetch_tarball(url, image)
        unpack_image(image, root)
    elif spec.get("tarball"):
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

    # A SPEC MAY NEED A COMMAND BEFORE THE INSTALL - see opensuse's `patterns-base-fips` note.
    for pre in spec.get("pre_install") or []:
        chroot(root, pre, step="pre-install: %s" % pre[-1][:60])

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
    # = A BUILDER WITH NO `kernel_glob` PRODUCES NO KERNEL, AND THIS IS WHERE THAT IS HONOURED ==
    #
    # MEASURED on run 46703754418, the first run after alpine's `kernel_glob` became `None`:
    #
    #     TypeError: argument should be a str or an os.PathLike object where __fspath__ returns a
    #     str, not 'NoneType'
    #
    # `root.glob(None)` - the check for the kernel was OUTSIDE the conditional that was meant to skip
    # it, so `None` reached `glob`. The whole search now lives inside the conditional, and a builder
    # without a kernel simply has an empty `kernels`.
    kernels = []
    if spec.get("kernel_glob"):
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
    # = A KERNEL IS OPTIONAL HERE NOW, AND FOR ALPINE IT IS ABSENT =====================
    #
    # `kernel_glob: None` MEANS "this builder does not produce a kernel". Alpine's kernel comes from
    # `.github/kernel.py` - one shared microvm bzImage - so this build makes a ROOT FILESYSTEM and
    # stops there. The `lib/modules` check below is skipped for the same reason: there is no kernel
    # package to install modules.
    #
    # WHEN THERE IS A KERNEL GLOB, the old path is unchanged: find the version under `/lib/modules`
    # (NOT from the kernel's filename - MEASURED on Alpine 3.24, `boot/vmlinuz-virt` is the FILE and
    # `lib/modules/6.18.65-0-virt` is the VERSION), then build an initramfs from it.
    kver = ""
    initramfs = None
    if spec.get("kernel_glob"):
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
    else:
        log("no kernel package: this build produces a root filesystem only")

    if initramfs is not None and (not initramfs.exists() or initramfs.stat().st_size == 0):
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
    #
    # A SPEC MAY NAME ITS OWN FAMILY when the directory name and the `guestcfg` key differ: opensuse's
    # directory is `opensuse` but its init shape is `leap` (`guestcfg` keys the systemd branch on
    # "arch", "debian", "fedora", "leap", and has no "opensuse"), and passing "opensuse" would fall
    # through every `family ==` test exactly as "systemd" did. `spec["family"]` is that override.
    family = spec.get("family") or ("alpine" if distro == "alpine" else distro)
    configure_guest(root, family=family, distro=prefix, session="0")

    raw = work / "rootfs.raw"
    mke2fs_image(root, raw, size_mb=65536)
    to_qcow2(raw, work / (prefix + ".qcow2"))
    raw.unlink(missing_ok=True)

    # = ONLY THE FILES THIS BUILD ACTUALLY MADE =========================================
    #
    # `need_files` is the check that a build produced what its workflow's `assets` map names. For
    # alpine that is now the DISK ALONE - the kernel and initramfs come from the shared microvm build,
    # so naming them here would fail a correct build for a file this stage never makes.
    produced = [prefix + ".qcow2"]
    if spec.get("kernel_glob"):
        (work / (prefix + "-vmlinuz")).write_bytes(kernels[0].read_bytes())
        (work / (prefix + "-initramfs")).write_bytes(initramfs.read_bytes())
        produced += [prefix + "-vmlinuz", prefix + "-initramfs"]
    need_files(work, produced)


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