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

from busybox import get as get_busybox
from guestcfg import bind_pseudo_filesystems, build_resolver, configure_guest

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


# THE RELEASE IS PART OF THE URL, so it is named once.
ARCH_BOOTSTRAP = ("https://geo.mirror.pkgbuild.com/iso/2026.11.01/"
                  "archlinux-bootstrap-2026.11.01-x86_64.tar.zst")


def _fetch_bootstrap(zst: pathlib.Path, tar: pathlib.Path) -> None:
    """Fetch the Arch bootstrap tarball and turn its `.zst` into a plain `.tar`.

    `unpack_image` runs `tar` and takes a `.tar`; the bootstrap is zstd-compressed. `zstd -dc` is the
    tool, and it is checked for by name so a missing one says which package to install rather than
    failing inside a pipe.
    """
    import shutil
    import subprocess
    import urllib.request

    if not zst.exists():
        log("fetch %s" % ARCH_BOOTSTRAP)
        with urllib.request.urlopen(ARCH_BOOTSTRAP, timeout=600) as r, open(zst, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    log("bootstrap: %d MiB" % (zst.stat().st_size >> 20))
    if shutil.which("zstd") is None:
        raise BuildError("bootstrap", "zstd is not installed; it is needed to read the Arch tarball")
    with open(tar, "wb") as out:
        r = subprocess.run(["zstd", "-dc", str(zst)], stdout=out, check=False)
    if r.returncode != 0 or not tar.exists() or tar.stat().st_size == 0:
        raise BuildError("bootstrap", "zstd could not decompress %s" % zst.name)


def build(work: pathlib.Path, desktop: str) -> None:
    """The five steps, in order, each naming itself when it fails."""
    work = pathlib.Path(work)
    root = work / "root"

    if desktop not in DESKTOP_PACKAGES:
        raise BuildError("session", "%r is not a session this build knows" % desktop)

    # --- 1. the root tree ---------------------------------------------------------------
    #
    # = THE OFFICIAL BOOTSTRAP TARBALL, NOT A CONTAINER IMAGE ==========================
    #
    # `archlinux:latest` WAS A DOCKER IMAGE. Arch publishes no cloud tarball, but it DOES publish
    # `archlinux-bootstrap-<release>-x86_64.tar.zst` beside every ISO - the same minimal root
    # filesystem the installer uses, with `pacman` in it and nothing else. MEASURED on 2026-12-01:
    # the current release is 2026.11.01, the file is 86 MiB, and `chroot root.x86_64 /bin/sh` runs
    # `pacman 7.1.0` in it.
    #
    # TWO DIFFERENCES FROM EVERY OTHER ROOTFS HERE, AND BOTH ARE HANDLED BELOW:
    #   * it unpacks into a `root.x86_64/` SUBDIRECTORY, so the tree is that child;
    #   * it is `.tar.zst`, which `unpack_image` cannot read (`tar` handles it, but the function takes
    #     a `.tar`).
    archive = work / "arch-bootstrap.tar"
    if not archive.exists():
        _fetch_bootstrap(work / "arch-bootstrap.tar.zst", archive)
    unpack_image(archive, work / "bootstrap-out")
    bootstrap_root = work / "bootstrap-out" / "root.x86_64"
    if not bootstrap_root.is_dir():
        raise BuildError("bootstrap", "no root.x86_64/ in the Arch bootstrap tarball")
    # MOVED, NOT COPIED: the tree is 86 MiB and this is the only place it will be.
    if root.exists():
        import shutil as _shutil
        _shutil.rmtree(root)
    bootstrap_root.rename(root)

    # = THE BOOTSTRAP'S MIRRORLIST IS A FILE OF COMMENTS ==============================
    #
    # MEASURED on run 46679873120 (arch-minimal): after switching to the official bootstrap tarball,
    #
    #     chroot .../root pacman -Sy --noconfirm --quiet
    #     error: failed to synchronize all databases (no servers configured for repository)
    #
    # `etc/pacman.d/mirrorlist` in the bootstrap is the DISTRIBUTION'S TEMPLATE - every line begins
    # with `#Server =` - and `pacman.conf` includes it. So the bootstrap has a package manager and no
    # repository, which is not a broken file: it is a file meant for the installer to fill in.
    #
    # ONE MIRROR IS ENOUGH AND `geo.mirror.pkgbuild.com` IS THE ONE THIS REPOSITORY ALREADY USES for
    # the bootstrap itself, so it is known reachable from CI. `$repo`/`$arch` are pacman's own
    # substitutions and must be left as written.
    mirrorlist = root / "etc/pacman.d/mirrorlist"
    if mirrorlist.parent.is_dir():
        mirrorlist.write_text(
            "## written by arch.py: the bootstrap ships only comments\n"
            "Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n"
            "Server = https://fastly.mirror.pkgbuild.com/$repo/os/$arch\n")
        log("pacman mirrorlist written (%d bytes)" % mirrorlist.stat().st_size)

    # THE IMAGE HAS NO /dev AT ALL, WHICH IS ARCH-SPECIFIC. MEASURED from the registry tarballs:
    # alpine, debian, ubuntu, fedora and leap each carry an EMPTY `dev/`; `archlinux:latest` carries
    # none. A minimal guest tolerates it; a desktop stalls three minutes on
    # `A start job is running for…` and gives up.
    device_nodes(root)

    # = pacman READS /proc/self/mountinfo WHEN IT COMMITS A TRANSACTION ==============
    #
    # MEASURED on run 46686990883, after `/etc/mtab` was finally a real file:
    #
    #     :: Proceed with installation? [Y/n] error: could not determine filesystem mount points
    #     error: failed to commit transaction (unexpected error)
    #
    # A regular `/etc/mtab` was not enough - pacman asks the KERNEL which paths are mountpoints, and
    # a chroot with no `/proc` mounted cannot answer. The workflows now carry `--cap-add SYS_ADMIN`
    # and this mounts it for real; a container that cannot gets a log line and pacman's own message.
    bind_pseudo_filesystems(root)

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
    # = PACMAN WANTS /etc/mtab, AND A CONTAINER HAS NO /proc TO LINK IT TO =============
    #
    # MEASURED on run 46683154367:
    #
    #     error: could not open file: /etc/mtab: No such file or directory
    #     error: could not determine filesystem mount points
    #     error: failed to commit transaction (unexpected error)
    #
    # On a real system `/etc/mtab` is a SYMLINK to `/proc/self/mounts`, and this container cannot
    # mount /proc. An EMPTY REGULAR FILE answers the same question the same way for a chroot: nothing
    # is mounted inside it, which is true.
    #
    # IT IS WRITTEN HERE, BEFORE THE FIRST pacman, AND THAT ORDER IS THE BUG A PREVIOUS FIX HAD:
    # `-Sy` happens not to need it, so a version that wrote it just before `-Syu` looked right until
    # the transaction was reached - and the traceback then pointed at the write rather than at the
    # order. `device_nodes` has just made the tree, which is the natural place.
    # = THE FACT THIS NEEDS IS THE TREE ITSELF, SO IT IS PRINTED ======================
    #
    # MEASURED: three runs in a row failed at `mtab.write_text` with
    #
    #     FileNotFoundError: ... /root/etc/mtab
    #
    # while the SAME build had just logged `pacman mirrorlist written (172 bytes)` into
    # `root/etc/pacman.d/mirrorlist`. Both cannot be true unless something between them removed
    # `etc/`, and guessing at that has now cost two runs. So the state is printed: what `root` is,
    # whether it is a directory, and what it holds.
    log("root=%s exists=%s isdir=%s entries=%d"
        % (root, root.exists(), root.is_dir(),
           len(list(root.iterdir())) if root.is_dir() else -1))
    etc = root / "etc"
    log("etc=%s exists=%s isdir=%s islink=%s"
        % (etc, etc.exists(), etc.is_dir(), etc.is_symlink()))
    etc.mkdir(parents=True, exist_ok=True)
    mtab = etc / "mtab"
    # = `/etc/mtab` IS A DANGLING SYMLINK AND `exists()` SAYS FALSE ====================
    #
    # MEASURED, and the diagnostic above is what settled it after three guessed fixes:
    #
    #     root=.../root exists=True isdir=True entries=18
    #     etc=.../root/etc exists=True isdir=True islink=False
    #     FileNotFoundError: .../root/etc/mtab
    #
    # A directory that exists cannot fail a write INTO it, so the failure had to be the FILE. It is:
    #
    #     $ tar --zstd -tvf archlinux-bootstrap-*.tar.zst | grep etc/mtab
    #     lrwxrwxrwx root/root  0 2025-10-12 root.x86_64/etc/mtab -> ../proc/self/mounts
    #
    # The bootstrap ships it as a symlink to `/proc/self/mounts`, exactly as a real Arch system has
    # it. `Path.exists()` FOLLOWS the link, so a dangling one answers False - the `if not
    # mtab.exists()` guard was TRUE and `write_text` opened the link's target, which does not exist,
    # and ENOENT was raised against the LINK's path. That is why the message names `/etc/mtab` while
    # the directory is demonstrably there.
    #
    # THE LINK IS REMOVED, not written through. `unlink` with `missing_ok` covers both a link that is
    # there and one that is not, and then a regular empty file takes its place.
    mtab.unlink(missing_ok=True)
    mtab.write_text("")

    build_resolver(root)

    # --- 2. the packages ----------------------------------------------------------------
    packages = ["linux", "openssh", "e2fsprogs"] + DESKTOP_PACKAGES[desktop]
    # = PACMAN'S SANDBOX USER DOES NOT EXIST IN A FRESH BOOTSTRAP ==================
    #
    # MEASURED on run 46681528210:
    #
    #     error: switching to sandbox user 'alpm' failed!
    #     error: failed to synchronize all databases (failed to retrieve some files)
    #
    # pacman 7 runs downloads as an unprivileged user named `alpm` (added to the bootstrap image at
    # INSTALL time by the installer, not present in the tarball), so inside this chroot it has no
    # account to switch to and every download fails. `--disable-sandbox` is pacman's own switch for
    # exactly this: build environments that run pacman as root with no such user.
    chroot(root, ["pacman", "-Sy", "--noconfirm", "--quiet", "--disable-sandbox"],
           step="pacman sync")
    # = THE BOOTSTRAP'S OWN PACKAGES ARE OLDER THAN THE REPOSITORY'S ================
    #
    # MEASURED on run 46682586164:
    #
    #     :: installing openssl (4.1.0-1) breaks dependency 'libcrypto.so=3-64' required by pacman
    #     error: failed to prepare transaction (could not satisfy dependencies)
    #
    # The bootstrap tarball is a snapshot, and its `pacman` links `libcrypto.so.3`; the repository now
    # ships openssl 4, which `pacman -S` would install in the same transaction that breaks it. Arch's
    # own answer is a FULL UPGRADE first (`-Syu`, not `-Sy`), which replaces the bootstrap's packages
    # and the new ones together so the dependency graph is solved as a whole. `-Sy` followed by
    # `-S <new package>` is the "partial upgrade" Arch explicitly does not support.
    #
    # `/etc/mtab` WAS WRITTEN EARLIER, before the first pacman - see the block after `device_nodes`.
    chroot(root, ["pacman", "-Syu", "--noconfirm", "--quiet", "--disable-sandbox",
                  "--overwrite", "/etc/localtime"],
           step="pacman -Syu (full upgrade)")
    install = chroot(root, ["pacman", "-S", "--noconfirm", "--quiet", "--disable-sandbox"]
                     + packages,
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
    # = THREE TOOLS WERE TRIED HERE AND ONLY THE THIRD CAN WORK IN A CONTAINER =========
    #
    # 1  `/sbin/mkinitfs -o ... -F ext4` (what this builder shipped): ALPINE'S TOOL. MEASURED on run
    #    46668770498, `mkinitfs: exit 127  No such file or directory` - and the history for both
    #    arch-minimal and arch-gnome is 2 failures and nothing else, so this line had never passed.
    #
    # 2  `mkinitcpio -P` (arch's own): MEASURED on run 46669546049,
    #
    #        ==> ERROR: /proc must be mounted!
    #
    #    - and this container CANNOT mount /proc (no CAP_SYS_ADMIN). `make-initramfs.py`'s own
    #    docstring says the same thing about dracut and mkinitcpio: "refuses outright with ERROR:
    #    /proc must be mounted".
    #
    # 3  `.github/make-initramfs.py`: THE ONE WRITTEN FOR THIS. It builds a cpio from the modules on
    #    disk with a static busybox, so it needs no /proc, no /dev/fd and no mount at all. It is what
    #    fedora and leap already use.
    #
    # THE MODULES ARE NAMED EXPLICITLY, which is the whole reason a hand-built initramfs is correct
    # here: a microvm's root device does not exist until `virtio_blk` claims it, and `virtio_gpu` is
    # what makes a desktop microvm's console anything but black.
    initramfs = work / "initramfs.img"
    # THE STATIC BUSYBOX AN INITRAMFS NEEDS, from this package first and the vendor last. See
    # `.github/busybox.py`: it is published because busybox.net answered two jobs with a failure in
    # one day, and it is verified either way.
    busybox = get_busybox(work / "busybox",
                          repository=os.environ.get("EASYVM_PACKAGE", "easydev-org/easyvm-microvm"),
                          token=os.environ.get("GITHUB_TOKEN", ""))
    run([sys.executable, str(work / ".github/make-initramfs.py"),
         "--busybox", str(busybox),
         "--kver", kver,
         "--modules-dir", str(root / "usr/lib/modules" / kver),
         "--out", str(initramfs), "--root", "/dev/vda", "--fstype", "ext4",
         "--module", "virtio_pci", "--module", "virtio_blk", "--module", "virtio_net",
         "--module", "ext4", "--module", "virtio_gpu"],
        step="make-initramfs")
    if not initramfs.exists() or initramfs.stat().st_size == 0:
        raise BuildError("make-initramfs", "no initramfs was written")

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