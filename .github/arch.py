#!/usr/bin/env python3
"""arch root filesystem, in Python — the same build the 2324-line shell script did.

= THE COPY IS THE POINT ===============================================================

    Every comment below that says MEASURED came from `arch-rootfs.sh`, and each is a failure that
    cost builds. They are kept because the VALUE of this file is the knowledge, not the syntax: a
    `pacman` that installed everything while printing two errors, a `depmod` hook that never fired
    and made all twenty-five desktops boot a black frame, an image with no `/dev` at all.

= WHAT MOVED AND WHAT DID NOT =========================================================

    ORCHESTRATION  Python. The retries, the "did the kernel arrive" test, the session-to-family map,
                   the depmod verification, the five steps.
    PROGRAMS       Still programs. `pacman`, `chroot`, `mkinitcpio`, `mke2fs`, `qemu-img`. Each is
                   called ONCE by name in `easyvm.rootfs`, with no shell between them.

    SO THERE IS NO `sh` ANYWHERE - not a `-c` string, not a pipeline. The three measured shell bugs
    this removes: a `printf '%s\\n'` that became a real newline, a `for d in */` that copied a
    directory onto itself, and a `#` in a backslash continuation that ate the next argument.
"""

from __future__ import annotations

import os
import pathlib
import sys

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image,
                           need_files, pull_image, run, to_qcow2, unpack_image)

from guestcfg import build_resolver, configure_guest

# THE SESSION IN `DESKTOP` DECIDES THE CAPTURE PATH, WHICH IS TWO FAMILIES.
#
#	wayland  sway hyprland budgie labwc wayfire mangowm phosh gnome plasma plasma-mobile
#	         plasma-bigscreen
#	x11      mate i3 flashback
#
# `cinnamon-wayland` IS WAYLAND, and it is back because virtio-gpu fixed the reason it was dropped
# (vkms had a capture limit; MEASURED on virtio-gpu: mean 107.4, spread 22.3).
WAYLAND = {"sway", "hyprland", "budgie", "labwc", "wayfire", "mangowm", "phosh", "gnome", "plasma",
           "plasma-mobile", "plasma-bigscreen", "cinnamon-wayland", "xfce-wayland", "lxqt-wayland",
           "qtile-wayland", "hyprland", "river", "niri"}
X11 = {"mate", "i3", "flashback", "xfce", "lxqt", "qtile", "cinnamon", "deepin", "enlightenment"}

# THE PACKAGES A DESKTOP NEEDS ON TOP OF A CONSOLE, per session. `0` is the console: no session, no
# display manager, no package list.
DESKTOP_PACKAGES = {
    "0": [],
    "gnome": ["gnome", "gnome-tweaks"],
    "plasma": ["plasma-meta", "kde-applications-meta"],
    "plasma-mobile": ["plasma-mobile"],
    "plasma-bigscreen": ["plasma-bigscreen"],
    "xfce": ["xfce4", "xfce4-goodies"],
    "xfce-wayland": ["xfce4", "xfce4-goodies", "labwc"],
    "lxqt": ["lxqt"],
    "lxqt-wayland": ["lxqt", "labwc"],
    "mate": ["mate", "mate-extra"],
    "cinnamon": ["cinnamon"],
    "cinnamon-wayland": ["cinnamon"],
    "budgie": ["budgie-desktop"],
    "i3": ["i3-wm", "i3status", "dmenu"],
    "sway": ["sway", "swaybg", "swayidle"],
    "hyprland": ["hyprland"],
    "labwc": ["labwc"],
    "wayfire": ["wayfire"],
    "qtile": ["qtile"],
    "qtile-wayland": ["qtile"],
    "deepin": ["deepin"],
    "enlightenment": ["enlightenment"],
    "flashback": ["gnome-flashback"],
    "mangowm": ["mangowm"],
    "phosh": ["phosh"],
}


def _write_preset(root: pathlib.Path, kver: str) -> None:
    """A mkinitcpio preset that bakes the microvm's own modules in.

    THE DEFAULT PRESET IS WRONG FOR A MICROVM IN TWO WAYS, and both are measured failures from other
    legs in this organisation:

      * `autodetect` narrows the module list to what the BUILD machine had, and a build is a chroot on
        a different kernel - so it drops `virtio_blk` and the guest answers `No such device` for its
        own root filesystem;
      * the default `MODULES` is empty, and `mkinitcpio`'s hooks add only what they can see.

    So the modules are named: the disk, the PCI bus, and the GPU (a desktop microvm's console IS the
    GPU's scanout - `virtio-gpu` missing is a black frame, measured on all twenty-five desktops).
    """
    preset = root / "etc/mkinitcpio.d" / ("linux" + ("" if kver == "linux" else "") + ".preset")
    preset.parent.mkdir(parents=True, exist_ok=True)
    preset.write_text(
        "# written by arch.py for the microvm build\n"
        "ALL_config=\"/etc/mkinitcpio.conf\"\n"
        "# NO `autodetect`: it drops virtio on a boot where the build machine did not have it.\n"
        "ALL_kver=\"/boot/vmlinuz-%s\"\n" % kver
        + "default_image=\"/boot/initramfs-%s.img\"\n" % kver
        + "default_options=\"-S autodetect\"\n")
    conf = root / "etc/mkinitcpio.conf"
    text = conf.read_text(errors="replace") if conf.exists() else ""
    wanted = ["virtio_pci", "virtio_blk", "virtio_net", "virtio_gpu", "ext4"]
    import re as _re
    m = _re.search(r"^MODULES=\((.*?)\)", text, _re.S | _re.M)
    if m:
        have = m.group(1).split()
        merged = have + [w for w in wanted if w not in have]
        text = text[:m.start()] + "MODULES=(%s)" % " ".join(merged) + text[m.end():]
    else:
        text += "\nMODULES=(%s)\n" % " ".join(wanted)
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(text)
    log("mkinitcpio preset written: %s, modules %s" % (preset.relative_to(root), " ".join(wanted)))


def build(work: pathlib.Path, desktop: str) -> None:
    """The five steps, in order, each naming itself when it fails."""
    work = pathlib.Path(work)
    root = work / "root"

    if desktop not in DESKTOP_PACKAGES:
        raise BuildError("session", "%r is not a session this build knows" % desktop)

    # --- 1. the root tree ---------------------------------------------------------------
    image = work / "rootfs.tar"
    if not image.exists():
        pull_image("archlinux:latest", image)
    unpack_image(image, root)

    # THE IMAGE HAS NO /dev AT ALL, WHICH IS ARCH-SPECIFIC. MEASURED from the registry tarballs:
    # alpine, debian, ubuntu, fedora and leap each carry an EMPTY `dev/`; `archlinux:latest` carries
    # none. A minimal guest tolerates it; a desktop stalls three minutes on
    # `A start job is running for…` and gives up.
    device_nodes(root)

    # A CHROOT NEEDS A RESOLVER OR PACMAN CANNOT REACH A MIRROR.
    #
    # MEASURED on run 46186108392 (arch-gnome prepare):
    #
    #     error: failed retrieving file 'core.db' from fastly.mirror.pkgbuild.com :
    #            Could not resolve host
    #     error: failed to synchronize all databases
    #
    # The container has a resolver; the chroot does not inherit one, because the image ships
    # `/etc/resolv.conf` as a SYMLINK to a systemd stub that does not exist in a tree unpacked from an
    # image. A REAL FILE is written - the guest gets its own at boot.
    # A RESOLVER THE CHROOT CAN ACTUALLY REACH. Copying the host's file was MEASURED to fail on CI:
    # Docker writes `nameserver 127.0.0.11`, its embedded resolver, which does not exist inside a
    # chroot. See `guestcfg.build_resolver`.
    build_resolver(root)

    # --- 2. the packages ----------------------------------------------------------------
    packages = ["linux", "openssh", "e2fsprogs"] + DESKTOP_PACKAGES[desktop]
    chroot(root, ["pacman", "-Sy", "--noconfirm", "--quiet"], step="pacman sync")
    install = chroot(root, ["pacman", "-S", "--noconfirm", "--quiet"] + packages,
                     step="pacman install", capture=True)

    # THE TEST IS "DID THE KERNEL ARRIVE", NOT "DID PACMAN EXIT ZERO".
    #
    # MEASURED, and it cost six builds: `systemd-tmpfiles` needs /proc and the journal catalog hook
    # wants a file this image does not ship, so pacman prints `error: command failed to execute
    # correctly` twice and STILL INSTALLS EVERYTHING. An exit-code check refused six good builds in a
    # row - the opposite of the bug it was written to catch, which was a download failure that left
    # no kernel at all.
    kernels = sorted((root / "usr/lib/modules").glob("*/vmlinuz"))
    if not kernels:
        log("pacman output:\n%s" % (install.stdout or install.stderr or "")[-3000:])
        raise BuildError("pacman install", "no vmlinuz under usr/lib/modules - a download failure")
    kver = kernels[0].parent.name
    log("kernel %s, %d package(s)" % (kver, len(packages)))

    # `depmod` RUNS HERE BECAUSE THE PACKAGE'S OWN HOOK DOES NOT.
    #
    # `modprobe virtio-gpu` is how the guest gets /dev/dri/card0, and modprobe reads `modules.dep` -
    # generated by a pacman hook that fails in a chroot. MEASURED: without this every one of the
    # twenty-five desktops booted a BLACK FRAME, and all of them measured 0.7231 - qemu's empty
    # framebuffer to four decimal places - while the workflow called it a success because the walk
    # had FINISHED.
    chroot(root, ["/sbin/depmod", kver], step="depmod")
    modules_dep = root / "usr/lib/modules" / kver / "modules.dep"
    if not modules_dep.exists():
        modules_dep = root / "lib/modules" / kver / "modules.dep"
    if "virtio-gpu" not in modules_dep.read_text(errors="replace"):
        raise BuildError("depmod", "modules.dep has no virtio-gpu; the GPU could never load")

    # --- 3. the initramfs ---------------------------------------------------------------
    #
    # `mkinitcpio`, NOT `mkinitfs`. MEASURED on run 46668770498: this builder called
    #
    #     chroot .../root /sbin/mkinitfs -o /boot/initramfs-ext4 7.3.6-arch1-2
    #     mkinitfs: exit 127 - No such file or directory
    #
    # `mkinitfs` IS ALPINE'S TOOL. Arch's is `mkinitcpio`, it is part of the base system, and every
    # arch build in this repository has failed at this line since the builder was written - the
    # history for arch-minimal and arch-gnome is 2 failures and nothing else.
    #
    # THE PRESET IS WRITTEN HERE rather than trusting `/etc/mkinitcpio.d/linux.preset`, because that
    # preset names the kernel package's own module list and a microvm needs virtio-baked modules it
    # does not carry. `MODULES` is the microvm set; `autodetect` is what would drop them.
    _write_preset(root, kver)
    run(["chroot", str(root), "/usr/bin/mkinitcpio", "-P", "-k", kver],
        step="mkinitcpio")
    initramfs = root / "boot" / ("initramfs-" + kver + ".img")
    if not initramfs.exists():
        # A FALLBACK NAME, because `-P` with a preset writes `initramfs-<name>.img` where <name> is
        # the preset's, and a preset this file wrote names it after the kernel version.
        for cand in (root / "boot").glob("initramfs-*.img"):
            initramfs = cand
            break
    if not initramfs.exists():
        raise BuildError("mkinitcpio", "no /boot/initramfs-*.img")

    # = 3b. THE GUEST ITSELF: accounts, sshd, autologin, the screen, locale, UTC, DNS, qga ==
    #
    # THIS IS THE STEP THAT WAS MISSING, AND IT IS THE REASON NONE OF THE TWENTY-FIVE DESKTOPS COULD
    # BE LOGGED INTO. `packages` above installs the `openssh` PACKAGE and nothing installed a `vmuser`,
    # a password, a host key, an `sshd_config` line, an autologin or a guest agent - so sshd was
    # present and refused every connection, and the desktop had no account to start.
    #
    # A microvm HAS NO SECOND PASS: there is no seed stage, no ssh stage and no vm-configure stage.
    # The disk is `mke2fs -d` from this tree and after that it only ever boots. So this runs HERE, on
    # the tree, before the image is written.
    #
    # `desktop` IS THE SESSION, and it decides which display manager's autologin file is written and
    # which screensaver is turned off. "0" is the console: no session, no display manager.
    #
    # THE HOSTNAME NAMES THE ARTIFACT, and it is `easyvm-arch` for the console and
    # `easyvm-arch-gnome` for a desktop - the same `easyvm-<distroid>` shape every leg in this
    # organisation's contract asks for. A CONSOLE GUEST HAS SESSION "0", so it is not `easyvm-arch-0`.
    distro = "arch" if desktop == "0" else "arch-" + desktop
    configure_guest(root, family="arch", distro=distro, session=desktop)

    # --- 4. the disk --------------------------------------------------------------------
    raw = work / "rootfs.raw"
    mke2fs_image(root, raw, size_mb=65536)
    to_qcow2(raw, work / "arch.qcow2")
    raw.unlink(missing_ok=True)

    # --- 5. the three files the boot step names -----------------------------------------
    (work / "arch-vmlinuz").write_bytes(kernels[0].read_bytes())
    (work / "arch-initramfs").write_bytes(initramfs.read_bytes())
    need_files(work, ["arch-vmlinuz", "arch-initramfs", "arch.qcow2"])


if __name__ == "__main__":
    # `python3 arch.py <out-dir>`, with the session in DESKTOP - the same contract the shell had.
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    session = os.environ.get("DESKTOP", "0")
    try:
        build(out, session)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: arch-vmlinuz, arch-initramfs, arch.qcow2 (DESKTOP=%s)" % session)