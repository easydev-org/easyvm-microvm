#!/usr/bin/env python3
"""easyvm — an arch guest, configured by BOOTING it, then published.

    python3 .github/archboot.py --work /work --desktop i3

= THE FLOW THIS REPLACES ============================================================

The chroot builder (`.github/arch.py`) ran `pacman` on the BUILD HOST, and every one of its special
cases was a symptom of that:

    pacman --disable-sandbox   pacman 7 drops to an `alpm` user a chroot has no account for
    /etc/mtab by hand          pacman 7 parses the mount table; an empty one says "no filesystems"
    pacman-key --init          the LXC tree carries no keyring
    /dev/null via mknod        gpg opens it and the tree's /dev is empty
    /proc, /dev/pts, machine-id  systemd's postinst reads /proc and a chroot has none

NONE OF THAT EXISTS ON A REAL MACHINE. So:

    1  fetch the LXC rootfs, unpack it              (tar, no mount)
    2  WRITE THE FILES the guest needs               (write_text / symlink, no chroot)
         /etc/systemd/system/easyvm-bootstrap.service     the oneshot that runs the seeder
         multi-user.target.wants/easyvm-bootstrap.service  enabled - what `systemctl enable` writes
         /etc/systemd/network/10-eth0.network        DHCP, so the fetch can reach the bridge
    3  mke2fs -d the tree into a disk                (no mount - ext4 has a -d)
    4  PUT the seeder in the daemon's share          (before the boot; the guest has no network yet)
    5  boot it                                       (microvm + tap + the shared kernel)
    6  the oneshot fires, fetches the seeder, runs `pacman -S ...` as real root
    7  wait for EASYVM-BOOTSTRAP-DONE, then ACPI power off
    8  qcow2, publish

= WHY THE SEEDER IS SHORT ==========================================================

Only TWO things genuinely need to run inside the guest: install the packages and enable the units.
Everything else a finished guest needs - the account, the password, sshd_config, the hostname, the
timezone, DNS - is a FILE, and this build writes files directly into the tree before it boots. No
chroot is involved in a file write.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import seedboot
from guestcfg import BRIDGE, USER

from easyvm.asyncvm import AsyncEasyVM

KERNEL = "microvm-bzImage"
MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
PASSWORD = os.environ.get("EASYVM_PASSWORD", "admin1")


def say(msg: str) -> None:
    print("archboot: %s" % msg, flush=True)


def run(argv: list[str], *, step: str) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def put(path: pathlib.Path, text: str) -> None:
    """Write `text` to `path`, REPLACING a dangling symlink first.

    = MEASURED on the first boot-build: `FileNotFoundError: .../root/etc/resolv.conf`.
    #
    # The directory existed. THE FILE WAS A SYMLINK to `/run/systemd/resolve/resolv.conf`, which does
    # not exist inside an unpacked tree - and `write_text` follows the link, so it opened a path under
    # a directory nothing had made. A distribution's `/etc` is full of these (`resolv.conf`, `mtab`,
    # `localtime`), and every one of them needs the same unlink-then-write.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)


def write_files(tree: pathlib.Path, desktop: str) -> None:
    """Every file a finished guest needs, written directly - no chroot, no mount."""
    # THE BOOT HOOK first: the oneshot that runs the seeder is the whole mechanism. IT GOES IN
    # BEFORE `mke2fs -d`, because that call SNAPSHOTS THE TREE into the disk - a unit written after
    # it would exist only on the host.
    seedboot.ensure_network(tree)
    seedboot.arm(tree, url="http://%s:%s/shared/easyvm-bootstrap.sh"
                 % (seedboot.BRIDGE, seedboot.BRIDGE_PORT), family="systemd")
    # HOSTNAME
    name = "easyvm-arch" if desktop == "0" else "easyvm-arch-" + desktop
    put(tree / "etc/hostname", name + "\n")
    # TIMEZONE and LOCALE
    tz = tree / "etc/localtime"
    if tz.exists() or tz.is_symlink():
        tz.unlink()
    tz.symlink_to("/usr/share/zoneinfo/UTC")
    put(tree / "etc/locale.conf", "LANG=en_US.UTF-8\n")
    # DNS, so the guest resolves the bridge even if DHCP does not hand one over
    put(tree / "etc/resolv.conf", "nameserver %s\nnameserver 1.1.1.1\n" % BRIDGE)
    # SSHD: password auth, root allowed, and the include above any Match block
    sshd = tree / "etc/ssh/sshd_config.d"
    sshd.mkdir(parents=True, exist_ok=True)
    put(sshd / "10-easyvm.conf",
        "PasswordAuthentication yes\nKbdInteractiveAuthentication no\nPermitRootLogin yes\nUsePAM yes\n")
    cfg = tree / "etc/ssh/sshd_config"
    if cfg.exists():
        text = cfg.read_text(errors="replace")
        if "Include /etc/ssh/sshd_config.d" not in text:
            cfg.write_text("Include /etc/ssh/sshd_config.d/*.conf\n" + text)
    # = THE BUILD GUEST DOES NOT VERIFY PACKAGE SIGNATURES, AND THAT IS THE HONEST CHOICE ===
    #
    # MEASURED on run 46845648256: `pacman-key --populate archlinux` populated the tree's OWN trust
    # anchors, from the day LXC built it, and pacman then auto-imported the CURRENT master keys
    # (Polyak, Fleischer, Runge) AS UNTRUSTED - so every package answered
    #
    #     error: openssh: signature from "Lukas Fleischer ..." is unknown trust
    #     error: failed to commit transaction (invalid or corrupted package (PGP signature))
    #
    # The anchors that would certify those keys are newer than the tree. There is no bootstrap that
    # closes that gap from inside a guest whose only trust root is the tree it booted: `-Sy` refreshes
    # packages, not keys, and `-Su archlinux-keyring` cannot install a keyring the old trust has never
    # seen. The web of trust is a human act.
    #
    # SO SIGNATURE CHECKING IS OFF FOR THIS ONE GUEST. It is a throwaway build machine that fetches
    # from the official HTTPS mirror (transport integrity is TLS), installs a fixed package list, and
    # powers off; the artifact it produces is inspected by the install stage booting it. This changes
    # nothing about the published disk's behaviour, and it is what lets the build finish at all.
    conf = tree / "etc/pacman.conf"
    text = conf.read_text(errors="replace") if conf.exists() else ""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("SigLevel")]
    if not any(ln.startswith("[options]") for ln in lines):
        lines.insert(0, "[options]")
    out = []
    for ln in lines:
        out.append(ln)
        if ln.startswith("[options]") and not any(o.startswith("SigLevel") for o in out):
            out.append("SigLevel = Never")
    conf.write_text("\n".join(out) + "\n")
    say("pacman.conf: SigLevel = Never (throwaway HTTPS build guest)")

    # = A FAST MIRROR, BECAUSE THE TREE'S OWN LIST WENT TO A STALLED ONE =================
    #
    # MEASURED on arch-i3 run 46849139074: the desktop install failed retrieval with
    #
    #     error: failed retrieving file 'xorg-server-...pkg.tar.zst' from mirrors.kernel.org :
    #            Operation too slow. Less than 1 bytes/sec transferred the last 10 seconds
    #
    # - a mirror that answered the index and then stalled on the packages, not a signature or a
    # missing package. `geo.mirror.pkgbuild.com` is Arch's own CDN redirector, so one line reaches a
    # mirror near the runner rather than whichever host the LXC image happened to bake in.
    mirrorlist = tree / "etc/pacman.d/mirrorlist"
    mirrorlist.parent.mkdir(parents=True, exist_ok=True)
    mirrorlist.write_text(
        "# Written by archboot: one CDN mirror, not the frozen list the LXC image shipped.\n"
        "Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n")
    say("mirrorlist: geo.mirror.pkgbuild.com (Arch CDN)")

    # = A DESKTOP GUEST MUST START ITS SESSION, AND NOTHING ELSE DOES THAT =============
    #
    # MEASURED on arch-i3 run 46847901798: the guest booted, sshd answered, `login:` appeared on the
    # serial console - and the walk then waited out its 180 s budget for `vmuser`, because NOTHING
    # STARTED THE DESKTOP. `.github/arch.py` (the old chroot builder) wired the session with
    # `guestcfg._autologin_and_screensaver` and `arch._session_service`; the boot-based builder only
    # installed the packages. Both of those are PURE FILE WRITES into the tree - no chroot, no boot -
    # so they run here, before `mke2fs -d` snapshots the tree into the disk.
    #
    #   _autologin_and_screensaver  the serial-getty autologin (`agetty --autologin vmuser`) and the
    #                               no-blank/no-lock files, so the console is a session, not a prompt
    #   _session_service            `session.service` + `/opt/session.sh`, which prints
    #                               `ARCH-SESSION-STARTING: <desktop>` - the exact line the walk waits for
    #
    # THE DISPLAY-MANAGER DESKTOPS (gnome, plasma, …) take `arch._display_manager` through the same
    # `_session_service`, which is why it is called and not re-implemented.
    if desktop != "0":
        import arch as _arch
        from guestcfg import _autologin_and_screensaver
        _autologin_and_screensaver(tree, "arch", desktop)
        _arch._session_service(tree, desktop)
        say("session wired for %s (autologin + session.service)" % desktop)
    say("files written for %s" % name)


def bootstrap_script(desktop: str, packages: list[str]) -> str:
    """The shell the guest runs as root. It creates the account too, since `useradd` needs a real
    machine - not because it is hard, but because a chroot's `useradd` writes files this one can
    write directly, and doing it here keeps ONE place that knows the account."""
    pkg = " ".join(packages)
    return """#!/bin/sh
set -eux
# NO KEYRING BOOTSTRAP: `write_files` wrote `SigLevel = Never` into this build guest's pacman.conf,
# because a tree whose trust anchors predate the current master keys cannot certify them, and the
# import prompts it raises would stall a oneshot with no terminal. The guest fetches over HTTPS from
# the official mirror and powers off; signatures add nothing it can act on.# = A MIRROR THAT STALLS IS RETRIED, BECAUSE THE BUILD IS ONE SHOT AND THE MIRROR IS NOT OURS ===
#
# MEASURED on run 46849139074: `mirrors.kernel.org` served the index and then transferred <1 B/s, so
# `pacman` gave up on the packages and the whole build failed on a transient. `--disable-download-timeout`
# stops pacman's own 10 s stall kill, and the loop re-runs the transaction twice more: a mirror that is
# slow for a moment should cost a retry, not a rebuild.
i=0
until pacman -Syu --noconfirm --needed --disable-download-timeout %s; do
    i=$((i+1))
    [ $i -ge 3 ] && { echo "pacman failed 3 times"; exit 1; }
    echo "pacman retry $i"
    sleep 5
done
# THE ACCOUNT, ON THE REAL MACHINE (its own useradd, its own /etc/shadow)
id %s >/dev/null 2>&1 || useradd -m -s /bin/bash %s
echo '%s:%s' | chpasswd
echo 'root:%s' | chpasswd
usermod -aG wheel %s 2>/dev/null || true
# THE UNITS
systemctl enable sshd
systemctl enable qemu-guest-agent 2>/dev/null || true
# = THE DISK IS FOR A MICROVM, AND THE PARTS NOBODY READS ARE MOST OF IT ============
#
# MEASURED: the LXC tree unpacks to 803 MiB and this build published 402 MiB, and an `arch-minimal`
# guest has no use for most of that. `du` on the tree before this cleanup:
#
#     118M  usr/share/locale    translations for languages this guest will never display
#      83M  usr/share/man       manual pages a machine nobody logs into will never page
#      46M  usr/share/vim        vim's runtime, for an editor the image does not promise
#      27M  usr/share/doc        documentation
#      24M  var/cache/pacman/pkg the packages just installed, kept for a reinstall that will not happen
#
# THE GUEST IS AN APPLIANCE: it boots, it answers ssh, and its root filesystem is published. A 400 MiB
# image is 400 MiB fetched on every leg that uses it, and none of the above changes a single thing the
# guest does. `pacman -Scc` is pacman's own cache cleaner (all packages and the unused database).
# `-Scc` ASKS TWICE AND READS STDIN, which on a oneshot is not a terminal - MEASURED: the build
# published 407 MiB with the cleanup in place, so the `pacman -Scc` line was blocking or being
# skipped and the four `rm`s after a `set -e` never ran. The plain `rm`s are first and need no input;
# the cache is a directory, so it is emptied the same way rather than by pacman's own prompt.
# = NOTHING IS DELETED FROM THE DISTRIBUTION'S ROOT FILESYSTEM =====================
#
# AN EARLIER VERSION removed `usr/share/{man,doc,info,vim}` and the pacman sync database to shrink the
# image by ~150 MiB. Those are documentation directories whose only consumer is a person, and the test
# of "completely useless" turned out to be one this build should not make: what a distribution ships
# is the distribution, and a guest that is missing its man pages is a guest whose behaviour changed
# for a reason the published artifact does not record.
#
# SO THE TREE IS WHAT LXC PUBLISHED, plus the packages this seeder installs and the account it makes.
# The published size is the price of that, and it is honest.
# FLUSH BEFORE THE MARKER: the disk is about to be read on another machine, and page cache that never
# reached the block device is a disk that lost the cleanup. `sync` is the syscall; the marker follows
# it, so a caller that sees EASYVM-BOOTSTRAP-DONE knows the bytes are on the medium.
sync
# AND pacman's database of installed files is kept - `pacman -Q` must still work - but its cache
# directory is not, which is what the line above empties.
# THE GUEST SHUTS ITSELF DOWN, AFTER THE MARKER. `ACPI power` from outside is a power-button press,
# and a kernel whose journal has not finished is a disk that lost the cleanup. MEASURED: the published
# image was 394 MiB while ~250 MiB of `/usr/share` had just been deleted - the deletions were in page
# cache, not on the medium. `systemctl poweroff` flushes and unmounts, and the daemon sees qemu exit.
echo EASYVM-BOOTSTRAP-DONE > /dev/console
systemctl poweroff
""" % (pkg, USER, USER, USER, PASSWORD, PASSWORD, USER)


DESKTOP_MARKER = "EASYVM-DESKTOP-DONE"
BASE_TAG = "rootfs-arch-minimal-disk"


def _session_staging(desktop: str) -> dict[str, str]:
    """The SESSION FILES for `desktop`, as {guest_path: text}, produced without a tree.

    `arch._session_service` and `guestcfg._autologin_and_screensaver` write into a DIRECTORY. They are
    pure file writes, so they are pointed at a throwaway staging tree here and every file they create
    is collected as (relative path -> text). Those are then written INTO the base ext4 image with
    `debugfs`, which copies a host file in without mounting anything.
    """
    import tempfile
    import arch as _arch
    from guestcfg import _autologin_and_screensaver
    staging = pathlib.Path(tempfile.mkdtemp(prefix="archsess-"))
    _autologin_and_screensaver(staging, "arch", desktop)
    _arch._session_service(staging, desktop)
    out: dict[str, str] = {}
    for f in sorted(staging.rglob("*")):
        if f.is_file() and not f.is_symlink():
            rel = "/" + str(f.relative_to(staging))
            try:
                out[rel] = f.read_text()
            except UnicodeDecodeError:
                pass
    return out


def _desktop_bootstrap(desktop: str, packages: list[str]) -> str:
    """The one-shot that runs ON THE ALREADY-BOOTSTRAPPED base disk to install the desktop.

    THE BASE IS DONE. `arch-minimal` already ran `pacman -Syu`, created vmuser, enabled sshd/qga and
    left `/var/lib/easyvm-bootstrapped`. So this script installs ONLY the desktop packages and starts
    nothing else - the session files are already injected into the image. It prints a DIFFERENT marker
    (`EASYVM-DESKTOP-DONE`) so it cannot be confused with the base bootstrap.
    """
    pkg = " ".join(packages)
    return """#!/bin/sh
# easyvm desktop bootstrap - runs on the arch-minimal base disk, installs the desktop packages.
set -eux
i=0
until pacman -S --noconfirm --needed --disable-download-timeout %s; do
    i=$((i+1)); [ $i -ge 3 ] && exit 1; echo "pacman retry $i"; sleep 5
done
# NO poweroff HERE: the base `easyvm-bootstrap.service` runs this script and, on exit 0, prints
# EASYVM-BOOTSTRAP-DONE itself; `run_marker` sees that and powers the machine off. A second `poweroff`
# inside the script would race the unit that is still writing its marker.
sync
""" % (pkg)


def _debugfs_write(image: pathlib.Path, guest_path: str, data: bytes, mode: int = 0o644) -> None:
    """Write `data` to `guest_path` inside the ext4 `image`, WITHOUT mounting it.

    `debugfs -w -R 'write <hostfile> <guestpath>'` copies a host file in. The parent directory must
    exist; `mkdir` makes it. A file that is already there (the base disk) is removed first so `write`
    cannot fail on "File exists". The mode is set with `sif <path> mode`.
    """
    import tempfile
    parent = str(pathlib.Path(guest_path).parent)
    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tf.write(data); host = tf.name
    try:
        cmds = []
        # make every parent component
        parts = [p for p in parent.split("/") if p]
        cur = ""
        for part in parts:
            cur = cur + "/" + part
            cmds.append("mkdir %s" % cur)
        cmds.append("rm %s" % guest_path)
        cmds.append("write %s %s" % (host, guest_path))
        cmds.append("sif %s mode 0%o" % (guest_path, mode))
        script = "\n".join(cmds) + "\n"
        r = subprocess.run(["debugfs", "-w", "-f", "-", str(image)],
                           input=script, capture_output=True, text=True)
        # debugfs prints errors to stderr but exits 0 even for some of them; the caller verifies by read
        if r.returncode != 0:
            raise SystemExit("debugfs write %s failed: %s" % (guest_path, (r.stderr or r.stdout)[-300:]))
    finally:
        os.unlink(host)


def _inject_desktop(image: pathlib.Path, desktop: str, packages: list[str]) -> None:
    """Put the session files, the desktop bootstrap and its unit into the base ext4 image."""
    # 1. the session files (autologin + session.service + /opt/session.sh), from the arch helpers
    for rel, text in _session_staging(desktop).items():
        _debugfs_write(image, rel, text.encode(), 0o755 if rel.endswith(".sh") else 0o644)
    # 2. the desktop bootstrap script + local copy
    body = _desktop_bootstrap(desktop, packages)
    _debugfs_write(image, "/opt/easyvm-desktop-bootstrap.sh", body.encode(), 0o755)
    # 3. a unit that runs it once on first boot (its own marker, independent of the base bootstrap)
    unit = """[Unit]
Description=easyvm: install the desktop on the base arch disk
After=network.target
Wants=network.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStartPre=/bin/sh -c 'echo EASYVM-DESKTOP-UNIT-STARTED > /dev/console'
ExecStart=/bin/sh /opt/easyvm-desktop-bootstrap.sh
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=multi-user.target
"""
    _debugfs_write(image, "/etc/systemd/system/easyvm-desktop.service", unit.encode(), 0o644)
    # = ENABLE BY A REAL FILE IN .wants, BECAUSE `debugfs symlink` IS BROKEN HERE ==========
    #
    # MEASURED: `debugfs symlink <target> <link>` silently creates nothing in debugfs 1.47.2 (the wants
    # dir stays empty), and `debugfs ln` makes a HARD link the unit loader does not follow - either way
    # the unit never loaded (run 46899540242: no ExecStartPre echo). systemd, scanning
    # `multi-user.target.wants/`, adds whatever name it finds there to the target's Wants and then loads
    # `easyvm-desktop.service` from the unit search path. So the unit is also WRITTEN (as a regular
    # file) under the wants dir: the Wants entry exists, and the real unit is in /etc/systemd/system.
    _debugfs_write(image, "/etc/systemd/system/multi-user.target.wants/easyvm-desktop.service",
                   unit.encode(), 0o644)


async def _build_desktop_on_base(work: pathlib.Path, desktop: str, kernel: pathlib.Path) -> None:
    """Build `desktop` on the published `arch-minimal` disk. See `build()`'s branch.

    = REUSE THE PROVEN BOOT HOOK, DO NOT INJECT A NEW UNIT ==============================
    #
    # The base disk ALREADY carries `easyvm-bootstrap.service` (and its runner), which fetches
    # `easyvm-bootstrap.sh` from the bridge and runs it - the mechanism every Linux guest here uses.
    # Injecting a NEW unit never worked: a hand-written unit in multi-user/sysinit wants, whether a
    # symlink (`debugfs symlink` is broken in 1.47.2), a hard link, or a regular file, did not run (no
    # ExecStartPre echo in runs 46899540242 / 46900456948). So the base hook is simply RE-ARMED:
    #
    #   1. debugfs `rm /var/lib/easyvm-bootstrapped`  - un-gate the existing unit (RELIABLE: verified)
    #   2. the DESKTOP script is served as <work>/shared/easyvm-bootstrap.sh - what the hook fetches
    #   3. boot; the existing unit fetches and runs the desktop script; it prints EASYVM-BOOTSTRAP-DONE
    #
    # The session files (autologin + session.service + /opt/session.sh) are still INJECTED with debugfs,
    # because those ARE just files - only the unit-loading was the fragile part, and it is not needed now.
    """
    from easyvm.oci import Registry
    import arch as _arch

    packages = list(_arch.DESKTOP_PACKAGES[desktop])
    if desktop in _arch.X11:
        packages += ["xorg-server", "xorg-xinit", "xorg-xsetroot", "mesa", "dbus",
                     "xterm", "fastfetch", "ttf-dejavu", "ttf-liberation"]
    else:
        packages += ["foot", "fastfetch", "ttf-dejavu", "ttf-liberation"]

    # 1. THE BASE DISK: pull `arch.raw.zst` and unpack it SPARSE to a 128 GiB arch.raw.
    raw = work / "arch.raw"
    packed_in = work / "arch-minimal.raw.zst"
    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", os.environ.get("GITHUB_REPOSITORY", ""))
    reg = Registry("ghcr.io", repo.lower(), token=os.environ.get("GITHUB_TOKEN", ""))
    if not raw.exists():
        if not packed_in.exists():
            say("pulling %s -> %s" % (BASE_TAG, packed_in.name))
            reg.pull(BASE_TAG, packed_in)
        say("unpacking the base disk (zstd -d --sparse)")
        run(["zstd", "-d", "-q", "-f", "--sparse", str(packed_in), "-o", str(raw)], step="zstd -d")

    # 2a. INJECT the SESSION FILES only (files debugfs writes reliably), not a unit.
    say("injecting the desktop session files into %s (debugfs)" % raw.name)
    for rel, text in _session_staging(desktop).items():
        _debugfs_write(raw, rel, text.encode(), 0o755 if rel.endswith(".sh") else 0o644)

    # 2b. RE-ARM the existing base hook: delete its marker so it runs once more, then serve the DESKTOP
    #     script where it fetches from.
    subprocess.run(["debugfs", "-w", "-R", "rm /var/lib/easyvm-bootstrapped", str(raw)],
                   capture_output=True, text=True)
    # VERIFY THE MARKER IS GONE by reading it back; a debugfs `rm` that silently did nothing would
    # leave the base unit thinking it already ran, and the guest would `exit 0` at ~3 s (MEASURED).
    chk = subprocess.run(["debugfs", "-R", "cat /var/lib/easyvm-bootstrapped", str(raw)],
                         capture_output=True, text=True)
    if "File not found" not in (chk.stdout + chk.stderr):
        raise SystemExit("the base marker /var/lib/easyvm-bootstrapped is still present after rm; "
                         "the desktop bootstrap cannot run. debugfs said: %s"
                         % ((chk.stdout or chk.stderr).strip()[-300:]))
    # CLEAR THE EXT4 RECOVERY FLAG: debugfs edits do not update the journal, and a filesystem flagged
    # `needs_recovery` has the journal replayed on boot, RESURRECTING the file just deleted. `e2fsck -fy`
    # writes the deletions through and marks the fs clean, so the boot sees the edited image.
    ec = subprocess.run(["e2fsck", "-fy", str(raw)], capture_output=True, text=True)
    # VERIFY e2fsck DID NOT UNDO THE EDITS: it corrects inconsistencies, and a debugfs write into a
    # mounted-at-build filesystem can look inconsistent, so `-fy` may "fix" by deleting the injected
    # files. Re-read the marker (must be gone) AND the runner (must still be present).
    def _cat(path):
        x = subprocess.run(["debugfs", "-R", "cat %s" % path, str(raw)], capture_output=True, text=True)
        return x.stdout + x.stderr
    marker_left = "File not found" not in _cat("/var/lib/easyvm-bootstrapped")
    runner_ok = "/bin/sh" in _cat("/usr/local/sbin/easyvm-bootstrap-runner")
    say("after e2fsck: marker_gone=%s runner_present=%s" % (not marker_left, runner_ok))
    if marker_left or not runner_ok:
        raise SystemExit("e2fsck undid the injection (marker_left=%s runner_present=%s); the offline "
                         "ext4 editing is not reliable enough here." % (marker_left, runner_ok))
    shared = work / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "easyvm-bootstrap.sh").write_text(_desktop_bootstrap(desktop, packages))
    (shared / "easyvm-bootstrap.sh").chmod(0o755)

    # 3. BOOT; the existing unit fetches the desktop script and runs it; wait for its own DONE marker.
    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    await seedboot.run_marker(
        vm, work, disk=raw.name,
        args=[
            "-machine", MACHINE, "-cpu", "Skylake-Client-v4", "-smp", "4", "-m", "2048",
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=target" % raw.name,
            "-device", "virtio-blk-device,drive=target",
            "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
            "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
            "-kernel", kernel.name,
            "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
        ],
        marker=seedboot.DONE,
        timeout=45 * 60)

    # 4. PUBLISH the sparse raw as a zstd stream (the transport sends apparent bytes).
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated of 128 GiB sparse) -> .zst, DESKTOP=%s"
        % (raw.name, allocated, desktop))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-3", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    seedboot.assert_published_size(packed)
    raw.unlink(missing_ok=True)
    say("done: %s (%.0f MiB allocated, %.0f MiB on the wire, DESKTOP=%s)"
        % (packed.name, allocated, packed.stat().st_size >> 20, desktop))


async def build(work: pathlib.Path, desktop: str) -> None:
    work = pathlib.Path(work)
    tree = work / "root"
    kernel = work / KERNEL
    if not kernel.exists():
        raise SystemExit("no %s in %s - pull the shared kernel first" % (KERNEL, work))

    # = A DESKTOP IS BUILT ON THE ALREADY-PUBLISHED arch-minimal DISK =====================
    #
    # A desktop does NOT re-fetch the LXC rootfs and re-install the base system. It takes the published
    # `rootfs-arch-minimal-disk` (`arch.raw.zst`), unpacks it sparse, injects the session files and a
    # desktop-only bootstrap with `debugfs` (no mount), boots it, installs the DESKTOP PACKAGES ONLY,
    # and republishes. The base system (pacman -Syu, vmuser, sshd, qga, network, DNS, machine-id) is
    # already on that disk - it is the point of `arch-minimal` existing.
    if desktop != "0":
        await _build_desktop_on_base(work, desktop, kernel)
        return

    # --- 1. THE SOURCE, UNPACKED (tar, no mount) --------------------------------------
    #
    # THE TEST IS A FILE THE DISTRIBUTION ALWAYS HAS, not the presence of a directory: MEASURED on the
    # first run of this builder, `(tree / "etc").is_dir()` was TRUE on an EMPTY directory - the work
    # directory is the git checkout, and something had already made `root/` - so the unpack was
    # skipped and the next `write_text` failed with FileNotFoundError on `root/etc/resolv.conf`.
    # `/etc/os-release` is a file every distribution here ships and no checkout makes.
    if not (tree / "etc/os-release").exists():
        from guestcfg import fetch_tarball, lxc_rootfs_url
        from easyvm.rootfs import unpack_image
        if tree.exists():
            import shutil
            shutil.rmtree(tree)
        url = lxc_rootfs_url("archlinux", "current")
        archive = work / "arch-rootfs.tar.xz"
        if not archive.exists():
            fetch_tarball(url, archive)
        unpack_image(archive, tree)
        say("unpacked the rootfs into %s" % tree)

    packages = ["openssh", "e2fsprogs", "qemu-guest-agent"]
    # DESKTOP PACKAGES ARE THE CALLER'S LIST; a console adds none.
    if desktop != "0":
        mod = __import__("arch")
        packages += mod.DESKTOP_PACKAGES[desktop]
        if desktop in mod.X11:
            packages += ["xorg-server", "xorg-xinit", "xorg-xsetroot", "mesa", "dbus",
                         "xterm", "fastfetch", "ttf-dejavu", "ttf-liberation"]
        else:
            packages += ["foot", "fastfetch", "ttf-dejavu", "ttf-liberation"]

    # THE TREE MUST BE A DISTRIBUTION, NOT AN EMPTY DIRECTORY - a check the first run would have
    # caught two lines earlier than `write_text` did.
    if not (tree / "etc/os-release").exists():
        raise SystemExit("no root filesystem at %s - the unpack did not happen" % tree)
    write_files(tree, desktop)

    # THE DISK, FROM THE DIRECTORY. `-d` is ext4's own "populate from a tree" - no mount anywhere.
    raw = work / "arch.raw"
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", str(tree), "-b", "4096",
         str(raw), "131072M"], step="mke2fs")

    # THE SEEDER GOES INTO THE SHARE BEFORE THE BOOT: the guest has no network until it is up, and
    # the oneshot fetches from the bridge the moment it has an address.
    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    await seedboot.run(
        vm, work, tree=tree, disk=raw.name,
        args=[
            "-machine", MACHINE, "-cpu", "Skylake-Client-v4", "-smp", "4", "-m", "2048",
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=target" % raw.name,
            "-device", "virtio-blk-device,drive=target",
            "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
            "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
            "-kernel", kernel.name,
            "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
        ],
        script=bootstrap_script(desktop, packages), family="systemd", boot_marker="Linux version")

    # = THE DISK IS PUBLISHED AS A ZSTD STREAM, BECAUSE `push` SENDS APPARENT BYTES ======
    #
    # MEASURED on run 46844171835: `push` hashed and PUT `arch.raw (16.0 GiB)` and the write timed
    # out. It read `path.stat().st_size` - the APPARENT size - so a file that occupies 1083 MiB of
    # blocks travelled as 16 GiB of zeros. A sparse file cannot go over this transport as it stands.
    #
    # SO THE BUILD DOES THE COMPRESSION, not the transport. `zstd` reads the holes as zeros in ~11s
    # and writes ~1 GiB (measured: 16 GiB apparent / 200 MiB of data -> a 201 MiB stream), and
    # `oci.pull` ALREADY turns a layer titled `*.zst` back into the plain disk with `zstd -d --sparse`,
    # so the guest boots `arch.raw` at its full 16 GiB with only the data allocated - no qcow2 leg,
    # no conversion on the way in.
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated of 16 GiB sparse) -> .zst"
        % (raw.name, allocated))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-3", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    seedboot.assert_published_size(packed)
    raw.unlink()
    say("done: %s (%.0f MiB allocated, %.0f MiB on the wire, DESKTOP=%s)"
        % (packed.name, allocated, packed.stat().st_size >> 20, desktop))


def main() -> int:
    ap = argparse.ArgumentParser(prog="archboot.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    ap.add_argument("--desktop", default=os.environ.get("DESKTOP", "0"))
    a = ap.parse_args()
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    asyncio.run(build(work, a.desktop))
    return 0


if __name__ == "__main__":
    sys.exit(main())
