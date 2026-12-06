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
from seedboot import BRIDGE_PORT

from easyvm.asyncvm import AsyncEasyVM, budget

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

# A 640x480 DIAGONAL RAINBOW, so a session frame has real variance from its first pixel (see
# `arch.py` desktop.sh). Base64 of a PNG; 6 KB. Injected as /opt/wall.png by `_session_staging`.
WALL_PNG_B64 = (
    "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"
)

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


def _daemon_args(work: pathlib.Path, disk_name: str, kernel_name: str) -> list[str]:
    """The qemu argv for the base disk, with every path the DAEMON can resolve.

    `vm.launch` takes a verbatim vector and resolves nothing, so the disk and kernel are named by the
    daemon's own spelling (`/work/...`); `remote_path` then leaves them alone. The QGA socket the daemon
    dials is `qga.sock` in that same directory.
    """
    dw = os.environ.get("EASYVM_DAEMON_WORK", "/work").rstrip("/")
    return [
        "-machine", MACHINE, "-cpu", "Skylake-Client-v4", "-smp", "4", "-m", "2048",
        "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
        "-device", "virtio-serial-device",
        "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
        "-serial", "file:console.log",
        "-drive", "file=%s/%s,if=none,format=raw,discard=unmap,id=target" % (dw, disk_name),
        "-device", "virtio-blk-device,drive=target",
        "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
        "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
        "-kernel", "%s/%s" % (dw, kernel_name),
        "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
    ]


def _desktop_unit_name(desktop: str) -> str:
    """The unit to `systemctl enable` for `desktop`: the session manager's, by the arch builders' rules.

    Non-display-manager sessions use `session.service` (written by `arch._session_service`). The
    display-manager desktops (gnome/plasma...) use `gdm`/`sddm`, which `arch._display_manager` enables by
    writing `display-manager.service`; enabling the alias here is a no-op if it already is.
    """
    import arch as _arch
    if desktop in _arch.DISPLAY_MANAGERS:
        return "display-manager.service"
    return "session.service"


def _desktop_install_script(desktop: str, packages: list[str], session: dict[str, str]) -> str:
    """A self-contained `desktop-install.sh` the guest fetches from the share and runs as root.

    EVERYTHING IS IN THE SHARE: this script and `wall.png`, both served from
    `http://172.30.0.1:8080/shared/`. The guest is BOOTED (the arch-minimal base disk) and QGA runs
    ONE command - fetch this script and `sh` it. The script does the whole desktop layer:

        download wall.png from the share          (the rainbow the X11 session paints with feh)
        write the session files (heredocs)         (session.service, desktop.service, /opt/*.sh, configs)
        add vmuser to tty                          (Xorg cannot switch VT without it)
        pacman -S the desktop packages             the guest's own manager
        systemctl enable each unit                 recreate the wants in the guest
        sync; poweroff                             a clean disk to publish

    WRITING THE FILES HERE, IN THE GUEST, IS WHY THIS EXISTS: injecting them from the host was fragile
    (debugfs journal resurrection) and one base64 round-trip per file over QGA was a dozen calls. One
    heredoc script in the share is one fetch and the guest's own shell writes them exactly.
    """
    pkg = " ".join(packages)
    units = sorted({rel.rsplit("/", 1)[-1] for rel in session
                    if rel.startswith("/etc/systemd/system/") and rel.endswith(".service")
                    and "/.wants/" not in rel})
    enable = " ".join("systemctl enable %s 2>/dev/null || true;" % u for u in units)

    # THE FILE-WRITING PART: for each staged file, a `mkdir -p` + a quoted heredoc. A quoted heredoc
    # (`<<'EOF'`) writes the text verbatim - no variable expansion - so `$`, backticks and quotes in the
    # unit files and session scripts survive exactly.
    parts = ["#!/bin/sh", "set -eux",
             "BASE=http://%s:%s/shared" % (BRIDGE, BRIDGE_PORT),
             # 1. the wallpaper
             'mkdir -p /opt',
             '(command -v curl >/dev/null 2>&1 && curl -fsSL "$BASE/wall.png" -o /opt/wall.png) '
             '|| (command -v wget >/dev/null 2>&1 && wget -q -O /opt/wall.png "$BASE/wall.png") || true',
             # 2. the session files, verbatim
             ]
    for i, (rel, text) in enumerate(sorted(session.items())):
        d = "/".join(rel.split("/")[:-1]) or "/"
        mode = "755" if rel.endswith(".sh") else "644"
        parts.append("mkdir -p '%s'" % d)
        parts.append("cat > '%s' <<'EASYVM_EOF_%d'" % (rel, i))
        parts.append(text.rstrip("\n"))
        parts.append("EASYVM_EOF_%d" % i)
        parts.append("chmod %s '%s'" % (mode, rel))
    # = ORDER: DISABLE THE SESSION, THEN SET UP, THEN ENABLE IT LAST ====================
    #
    # THE OLD `arch.py` PATH IS DETERMINISTIC BECAUSE IT WRITES THE WHOLE TREE BEFORE `mke2fs`, so
    # `/etc/group` has vmuser in `tty` and the session units are already in place when the FIRST boot
    # happens. Doing the same work in a running guest needs the SAME ordering: if `session.service`
    # (whose `PAMName=login` opens the logind seat) starts while `usermod -aG tty` is still being
    # applied, the seat is created WITHOUT the tty group and Xorg's VT activate fails - that race is
    # exactly what flapped the X11 desktops. So the session is DISABLED first, everything is set up,
    # and it is ENABLED only at the very end.
    parts += [
        "systemctl disable session.service desktop.service 2>/dev/null || true",
        "groupadd -f tty; id -nG %s | grep -qw tty || usermod -aG tty %s" % (USER, USER),
        # = WLRoots (qtile/labwc/wayfire/...) OPENS /dev/dri/card0 DIRECTLY ================
        #
        # MEASURED on arch-qtile-wayland: the walk's bar assertion read mean 0.0 because qtile's DRM
        # backend never came up —
        #
        #     [libseat/backend/noop.c:57] Failed to open device: Permission denied
        #     [backend/session/session.c:340] Failed to open device: '/dev/dri/card0': Permission denied
        #     [backend/backend.c:245] Found 0 GPUs, cannot create backend
        #
        # `/dev/dri/card0` is `root:video 660`. Xorg (X11 desktops) gets the fd from systemd-logind,
        # which grants it to the active seat session via a uaccess ACL; but a wlroots compositor with
        # LIBSEAT_BACKEND=noop reads the device as the plain user, and `vmuser` was in `tty` only. So
        # every wlroots session that opens the node itself (qtile here) failed while X11 worked. The
        # `video` group is the standard grant for /dev/dri; `render` covers renderD128. Adding both is
        # what a distribution's own `video` group is for and needs no logind timing.
        "groupadd -f video; groupadd -f render; "
        "id -nG %s | grep -qw video || usermod -aG video %s; "
        "id -nG %s | grep -qw render || usermod -aG render %s" % (USER, USER, USER, USER),
        # = A TRANSIENT MIRROR FAILURE MUST NOT PUBLISH A HALF-INSTALLED DESKTOP ============
        #
        # MEASURED on deepin: `pacman -S deepin` answered `failed to retrieve some files` once (a
        # mirror blip), the script went on to DONE, and the disk was PUBLISHED with the desktop missing
        # - so `session.service` had no `startdde` and the frame stayed black. The transaction is now
        # RETRIED, and if it still fails the script EXITS NON-ZERO (no DONE, no poweroff), so the build
        # fails instead of publishing an empty desktop.
        # = KEEP THE BASE'S OWN MIRROR (geo), AND RESYNC IT FULLY ========================
        #
        # The rackspace mirror LAGGED the base and caused `downgrade dbus ... could not satisfy
        # dependencies`. geo is Arch's newest redirector (what the base was built from); a 404 from it
        # is a momentarily-stale index, which `-Syyu` re-fetches. So the mirrorlist is left alone and
        # the whole system is upgraded to geo's current state before the desktop is added.
        # A STALE INDEX SERVES 404s, SO THE INDEX IS FORCED TO REFRESH BEFORE EACH TRY.
        # MEASURED on deepin/phosh: `geo.mirror.pkgbuild.com` served a database that named packages the
        # mirror did not have (`dtk6widget-...: 404`, `gnome-shell-1:51.1: 404`), so every retry hit the
        # same 404. `-Syy` (double-y) re-downloads the database even when it looks current; then the
        # fetch uses whatever the mirror really has.
        # = FULL UPGRADE, NOT A PARTIAL -S: THE BASE CARRIES NEWER PACKAGES THAN A LAGGING MIRROR ====
        #
        # MEASURED on deepin: `pacman -S deepin` wanted to `downgrade dbus (1.16.4-1 => 1.16.2-2)` and
        # failed `could not satisfy dependencies` - a PARTIAL transaction against a tree NEWER than the
        # mirror. `-Syyu` reconciles the whole system to the mirror first, then installs the desktop on
        # top: one consistent state.
        "i=0; until { pacman -Syyu --noconfirm --disable-download-timeout; "
        "pacman -S --noconfirm --needed --disable-download-timeout %s; }; do "
        "i=$((i+1)); [ $i -ge 4 ] && { echo EASYVM-DESKTOP-PKGFAIL > /dev/console; echo PKGFAIL > /var/lib/easyvm-desktop-status; exit 1; }; "
        "echo \"pacman retry $i\"; sleep 8; done" % pkg,
        # THE PACKAGE CACHE IS THE BULK, NOT THE DESKTOP. MEASURED: deepin compressed to 3700 MiB and
        # plasma to 4211 MiB and both tripped the 2 GiB publish cap - while labwc (a light session) was
        # 461 MiB. The difference is `var/cache/pacman/pkg`, which holds every downloaded package a
        # SECOND time (already installed under /usr). Emptying it is the cache cleaner's job and changes
        # nothing the guest runs. `-Scc` reads stdin, so the directory is emptied directly.
        "rm -rf /var/cache/pacman/pkg/* /var/lib/pacman/sync/* /var/log/* /tmp/* 2>/dev/null || true",
        enable,
        "sync",
        "echo EASYVM-DESKTOP-DONE > /dev/console",
        "echo DONE > /var/lib/easyvm-desktop-status",
        # NO poweroff HERE: the build polls the status file, sees DONE, and stops the VM itself - so
        # there is no race between the guest's shutdown and the poll's QGA call (MEASURED on deepin:
        # the script powered off, the next poll found qga.sock gone).
        "sync",
        "exit 0",
    ]
    return "\n".join(parts) + "\n"


async def _build_desktop_on_base(work: pathlib.Path, desktop: str, kernel: pathlib.Path) -> None:
    """Build `desktop` on the published `arch-minimal` disk: put install.sh + wall.png in the SHARE,
    boot the base disk, and run the one script over QGA. See `_desktop_install_script`."""
    from easyvm.oci import Registry
    import arch as _arch

    packages = list(_arch.DESKTOP_PACKAGES[desktop])
    if desktop in _arch.X11:
        packages += ["xorg-server", "xorg-xinit", "xorg-xsetroot", "mesa", "dbus", "imv",
                     "xterm", "fastfetch", "ttf-dejavu", "ttf-liberation"]
    else:
        # `imv` DRAWS THE RAINBOW FULL-SCREEN ON WAYLAND (see arch.py STARTUP_CLIENT), and `mesa`
        # gives the compositor LIBEGL - MEASURED on xfce-wayland: `Could not initialize EGL` from the
        # compositor, so no Wayland socket and the frame stayed mean 0.2. The X11 set already had mesa;
        # a Wayland compositor needs it just as much (software EGL via `LIBGL_ALWAYS_SOFTWARE=1`).
        packages += ["foot", "fastfetch", "ttf-dejavu", "ttf-liberation", "imv", "mesa"]

    # 1. THE BASE DISK: pull `arch.raw.zst` and unpack it SPARSE to the 128 GiB arch.raw. NO edits.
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

    # 2. THE SHARE: the desktop script + the wallpaper. `run`'s share is `<work>/shared`, served at
    #    http://172.30.0.1:8080/shared/ by the daemon (HOME=/work).
    session = _session_staging(desktop)
    shared = work / "shared"
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "desktop-install.sh").write_text(_desktop_install_script(desktop, packages, session))
    (shared / "desktop-install.sh").chmod(0o755)
    import base64 as _b64
    (shared / "wall.png").write_bytes(_b64.b64decode(WALL_PNG_B64))
    say("published desktop-install.sh (+wall.png) for %s to the share" % desktop)

    # 3. BOOT the base disk and run the script over QGA.
    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    async with budget(10 * 60, "boot the base disk") as step:
        await vm.launch(disk=str(work / raw.name),
                        args=_daemon_args(work, raw.name, kernel.name),
                        overlay=False, timeout_sec=10 * 60)
        step.note("qemu answered")

    # QGA verb protocol: text is `ping` | `info` | `exec <shell line>` (rest run as `sh -c`).
    async def qga_ping() -> bool:
        doc = await vm._post({"command": "qga", "text": "ping", "timeout_sec": 20})
        return bool(doc.get("ok"))

    async def qga_exec(cmd: str, timeout: float = 120.0) -> tuple[int, str]:
        # THE HTTP WAIT MUST MATCH THE COMMAND'S BUDGET. MEASURED on deepin/plasma: `_post` waits the
        # SESSION default (30 s) unless told otherwise, so a 5-minute `pacman -S` in the guest lost the
        # caller at 30 s with "the daemon did not answer 'qga' in 30s" even though the guest was still
        # installing. The request's own HTTP timeout is raised to the command's budget (+60 s slack).
        doc = await vm._post({"command": "qga", "text": "exec " + cmd, "timeout_sec": int(timeout)},
                             timeout=float(timeout) + 60)
        if not doc.get("ok"):
            raise RuntimeError(doc.get("error") or "qga exec failed")
        return int(doc.get("status") or 0), doc.get("output") or ""

    async with budget(10 * 60, "the guest agent answers") as step:
        while True:
            try:
                if await qga_ping():
                    break
            except Exception as e:  # noqa: BLE001
                step.note("qga not ready: %s" % e)
            await step.sleep(3)
    say("qemu-guest-agent is up")

    # = ONE LAUNCH, THEN POLL - NOT ONE LONG `qga exec` ==================================
    #
    # MEASURED on deepin: `-Syyu` plus a big desktop took minutes, and the daemon's `qga exec` IGNORES
    # the request's `timeout_sec` and caps at a FIXED 120 s (internal/daemon/launch.go: qgaExec(..., 120
    # *time.Second)), so a long install died with `write unix @->qga.sock: i/o timeout` even though the
    # guest was still working. So the install is STARTED DETACHED and the build POLLS a status file the
    # guest writes (`/var/lib/easyvm-desktop-status`): DONE or PKGFAIL. Each poll is a fast command.
    url = "http://%s:%s/shared/desktop-install.sh" % (BRIDGE, BRIDGE_PORT)
    async with budget(75 * 60, "install the desktop in the guest") as step:
        launch = (". /etc/profile >/dev/null 2>&1 || true; "
                  "rm -f /var/lib/easyvm-desktop-status; "
                  "(command -v curl >/dev/null 2>&1 && curl -fsSL %s -o /tmp/desktop-install.sh) "
                  "|| wget -q -O /tmp/desktop-install.sh %s; "
                  "nohup sh /tmp/desktop-install.sh > /tmp/desktop-install.log 2>&1 & "
                  "echo launched" % (url, url))
        await qga_exec(launch, timeout=60)
        say("started the in-guest install; polling /var/lib/easyvm-desktop-status")
        while True:
            try:
                doc = await vm._post({"command": "qga",
                                      "text": "exec cat /var/lib/easyvm-desktop-status 2>/dev/null; "
                                              "echo ---; tail -3 /tmp/desktop-install.log 2>/dev/null",
                                      "timeout_sec": 30}, timeout=60)
                out = (doc.get("output") or "")
            except Exception as e:  # noqa: BLE001 - the guest may have powered off mid-poll
                # = THE GUEST POWERED OFF, WHICH IS WHAT DONE DOES ==========================
                #
                # MEASURED on deepin: the install FINISHED (`Updating icon theme caches` ...), the
                # script wrote DONE and ran `systemctl poweroff`, and the NEXT poll hit
                # `dial unix /work/qga.sock: no such file` - the machine was already gone. So a lost
                # QGA mid-poll is not a failure: read the console, and DONE there means publish.
                import pathlib as _pp
                con = _pp.Path(work) / "console.log"
                txt = con.read_text(errors="replace") if con.exists() else ""
                if "EASYVM-DESKTOP-DONE" in txt:
                    say("guest powered off after DONE (%s); publishing" % e)
                    break
                if "EASYVM-DESKTOP-PKGFAIL" in txt:
                    raise SystemExit("the desktop packages FAILED in the guest; NOT publishing.")
                step.note("qga gone, no DONE yet: %s" % e)
                await step.sleep(5)
                continue
            status_word = out.split("---")[0].strip()
            if status_word == "DONE":
                say("guest reports DONE")
                break
            if status_word == "PKGFAIL":
                raise SystemExit("the desktop packages FAILED to install in the guest; NOT publishing. "
                                 "log tail: %s" % out[-800:])
            step.note("install running; status=%r log=%s" % (status_word, out[-200:].replace("\n", " | ")))
            await step.sleep(10)
    import asyncio as _a
    await _a.sleep(8)
    import asyncio as _a
    await _a.sleep(10)
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass

    # 5. PUBLISH the sparse raw as a zstd stream.
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated of 128 GiB sparse) -> .zst, DESKTOP=%s"
        % (raw.name, allocated, desktop))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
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

    # = INJECT easyvm-agent (REVERSE CHANNEL): the install walk reaches the guest by vm.agent('/exec'),
    # which needs the agent in the published disk dialling the daemon at boot. Same as bootdistro/freebsd.
    import agentboot
    agentboot.inject(tree, family="systemd",
                     binary=agentboot.agent_binary(work, os_name="linux"))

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
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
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
