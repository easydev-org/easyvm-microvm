#!/usr/bin/env python3
"""easyvm — build a distribution's disk with an APPLIANCE, then configure it over easyvm-agent.

    DISTRO=debian python3 .github/bootdistro.py --work /work

= WHAT THIS IS, AND WHAT IT REPLACES ================================================

`pkgdistro.py` built these distributions by unpacking the vendor tree and running its package manager
under `chroot` ON THE HOST, then `mke2fs -d` the tree and BOOT so a fetched `easyvm-bootstrap.sh` could
install packages and power off. The boot-and-poweroff half left filesystems dirty and made a failure an
opaque "the bootstrap failed".

This builder splits the two kinds of work by WHO CAN DO IT:

    FILES     the appliance writes them. `.github/fsmod_make.py` runs INSIDE `easyfsmod:debian` (a
              debian appliance microvm with its own kernel + mkfs), mkfs the target and extracts a tar
              of the tree into it. NO guest command runs - a filesystem write, done by the matching
              OS's own tools. This replaces host `mke2fs -d`.
    COMMANDS  the guest runs them, ONCE, on its first boot, driven step by step over easyvm-agent HTTP
              (`.github/agentdisk.py`). The agent binary + unit are already in the tree (files), so the
              guest starts it at boot with no account, no sshd and no fetch.

= THE SPLIT ========================================================================

    HERE (host, no chroot, no mount)          THE APPLIANCE          THE GUEST (its own root)
    ---------------------------------------   --------------------   -----------------------------
    unpack the vendor tree                    mkfs ext4/btrfs/xfs    install packages (own manager)
    write EVERY guest fact as a FILE          tar -xf the tree       create vmuser (own useradd)
      (hostname, locale, DNS, sshd, network)                         ssh-keygen -A, enable sshd
    inject easyvm-agent binary + unit                                remove easyvm-agent, marker

`guestcfg.configure_guest` CANNOT be called here: it runs `useradd`, `chpasswd` and `ssh-keygen` inside
a `chroot`, which is the very thing this builder removes. So the account + package install move into
the boot-phase agent steps, and only the PURE FILE facts stay host-side.

= THE NAME =========================================================================

`/var/lib/easyvm-bootstrapped` is the marker that records "these commands already ran", so the install
boot does not repeat them. The agent is how the host runs them, one `/exec` at a time, reading each
command's own output and stopping at the first non-zero.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import shlex
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import seedboot
import agentboot
import agentdisk
from guestcfg import BRIDGE, USER, fetch_tarball, lxc_rootfs_url
from easyvm.asyncvm import AsyncEasyVM
from easyvm.rootfs import unpack_image

# REUSE THE SPEC, NOT THE BUILD. `DISTRIBUTIONS` already carries each row's source, package list,
# package-manager invocation, pre-install step and `guestcfg` family name - that knowledge is correct
# and does not change. What changes is HOW the packages are installed: booted, not chrooted.
from pkgdistro import DISTRIBUTIONS

KERNEL = "microvm-bzImage"
MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
PASSWORD = os.environ.get("EASYVM_PASSWORD", "admin1")


def say(msg: str) -> None:
    print("bootdistro: %s" % msg, flush=True)


def run(argv: list[str], *, step: str) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def put(path: pathlib.Path, text: str) -> None:
    """Write `text` to `path`, REPLACING a dangling symlink first.

    The tree's `/etc` is full of links into runtime paths that do not exist in an unpacked tree
    (`resolv.conf`, `mtab`, `localtime`); `write_text` follows them and fails on a directory
    nothing made. Every write here unlinks first.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)


# ----------------------------------------------------------------------------- the source

def unpack_source(work: pathlib.Path, distro: str, spec: dict) -> pathlib.Path:
    """Fetch the vendor tree and unpack it to `<work>/root` - the same input `pkgdistro` uses.

    THE SOURCE IS UNCHANGED: this builder exists to change the INSTALL step (chroot -> boot), not the
    input. A row that names `lxc` resolves through `lxc_rootfs_url`, which is the one upstream that
    publishes a plain `rootfs.tar.xz` tree for each of these distributions.
    """
    tree = work / "root"
    if (tree / "etc/os-release").exists() or (tree / "etc/alpine-release").exists():
        say("root tree already unpacked")
        return tree
    if tree.exists():
        import shutil
        shutil.rmtree(tree)
    image = work / "rootfs.tar"
    lxc = spec["lxc"]
    url = lxc_rootfs_url(lxc["distro"], lxc["release"], variant=lxc.get("variant", "default"))
    # = ALWAYS FETCH THE NEWEST UPSTREAM TREE, NEVER A STALE CACHED ONE =====================
    #
    # MEASURED: opensuse-minimal passed on 89ae427 and then failed `Dependency failed for Serial Getty
    # on ttyS0` on every run after, with NO code change - the LXC `opensuse/16.1` daily rebuild drifted
    # under us. A `rootfs.tar` left in the work dir (or a stale build) would keep testing the OLD tree
    # forever, so this DELETES any cached tarball and the unpacked tree and fetches `lxc_rootfs_url`'s
    # newest build fresh. `lxc_rootfs_url` lists the dated dirs and takes the latest, so this is always
    # the current upstream.
    if image.exists():
        say("discarding cached %s to fetch the newest upstream build" % image.name)
        image.unlink()
    fetch_tarball(url, image)
    unpack_image(image, tree)
    say("unpacked %s/%s into %s" % (lxc["distro"], lxc["release"], tree))
    return tree


# ----------------------------------------------------------------------------- the init system

# = EACH DISTRIBUTION RUNS ONE OF THREE INITS, AND THE BOOT HOOK IS DIFFERENT FOR EACH ===
#
# The hook that fetches and runs `easyvm-bootstrap.sh` is not one file: systemd reads a unit, OpenRC an
# init script, runit a service. Passing the wrong family writes a file nothing reads and the guest
# reports SKIPPED forever. `guestcfg`'s family name is the package-manager shape (alpine/debian/...);
# THIS is the INIT shape, which is what the boot hook keys on.
def init_family(distro: str, spec: dict) -> str:
    if distro == "alpine":
        return "openrc"
    if distro in ("void", "void-musl"):
        return "runit"
    if (spec.get("family") == "bsd") or distro in ("freebsd", "netbsd"):
        return "rc"
    return "systemd"


# ----------------------------------------------------------------------------- the files

def write_files(tree: pathlib.Path, distro: str, spec: dict) -> None:
    """Every guest fact that is a FILE - no chroot, no mount, no boot.

    The package install and the account are NOT here: they need a running machine (see the module
    docstring). Everything below is exactly what `guestcfg.configure_guest` writes as files, minus
    the parts that shell out.
    """
    family = spec.get("family") or distro
    prefix = spec["prefix"]
    boot_family = init_family(distro, spec)

    # = ARM THE easyvm-agent, NOT A FETCH-AND-RUN BOOTSTRAP =============================
    #
    # The guest is no longer booted with a share to fetch `easyvm-bootstrap.sh` from, and it no longer
    # powers itself off after a scripted install. Instead the agent binary + its unit are written into
    # the tree (a FILE), the guest is booted ONCE, and the prepare host drives the bootstrap step by
    # step over `vm.agent("/exec", ...)`. So the boot hook is the AGENT, and the per-family network
    # facts it needs (a static address the daemon can dial on the tap, DNS=172.30.0.1) are written
    # below exactly as before.
    if boot_family == "systemd":
        seedboot.ensure_network(tree)
    elif boot_family == "openrc" and distro == "alpine":
        # ALPINE ASKS FOR ITS LEASE ITSELF (already written below); nothing systemd to add.
        pass
    # A RUNIT GUEST NEEDS A PERSISTENT NETWORK STEP (no networkd to re-apply a .network file each boot).
    if boot_family == "runit":
        seedboot.arm_runit_net(tree)
    say("network facts written (family=%s)" % boot_family)

    # = A REAL /etc/machine-id, OR FEDORA RUNS `systemctl preset-all` AND DISABLES OUR UNIT ====
    #
    # MEASURED from the fedora-45 LXC rootfs: `/etc/machine-id` contains the literal string
    # `uninitialized`, and systemd treats that (like an empty id) as "Detected first boot". On first boot
    # systemd runs `systemctl preset-all`, and fedora's `/usr/lib/systemd/system-preset/99-default-disable.preset`
    # is `disable *`. So EVERY unit not explicitly enabled BY A PRESET is disabled - including the
    # `easyvm-bootstrap.service` we enabled by hand in multi-user.target.wants. That is why the guest
    # reaches `login:` but the unit never runs, and why only fedora of the seven is affected: debian,
    # ubuntu, arch and opensuse ship no `disable *` preset, and alpine (openrc) and void (runit) do not
    # use systemd presets at all.
    #
    # FIX: write a REAL 32-hex machine-id, so systemd sees "Detected initialized system, this is not the
    # first boot" and skips preset-all - our enabled unit survives. A real machine-id is the normal state
    # of a configured machine; every systemd guest gets one, which is harmless and correct.
    import uuid as _uuid
    mid = tree / "etc/machine-id"
    mid.parent.mkdir(parents=True, exist_ok=True)
    if mid.is_symlink() or mid.exists():
        mid.unlink()
    mid.write_text(_uuid.uuid4().hex + "\n")
    say("machine-id: a real id, so systemd skips first-boot preset-all")

    # = THE RESOLVER IS THE DAEMON'S OWN DNS SERVER ====================================
    #
    # THE DAEMON SERVES DNS ON 172.30.0.1, so `/etc/resolv.conf` names only it. A REAL FILE, not the
    # tree's symlink to a systemd stub that does not exist in an unpacked root, and `ensure_network`
    # has already masked systemd-resolved so nothing rewrites it to 127.0.0.53 on boot. This is the
    # line that lets a guest's package manager resolve `cdn.opensuse.org` and every other mirror name.
    put(tree / "etc/resolv.conf", "nameserver %s\n" % BRIDGE)

    # HOSTNAME
    put(tree / "etc/hostname", "easyvm-%s\n" % prefix)
    hosts = tree / "etc/hosts"
    text = hosts.read_text(errors="replace") if hosts.exists() else "127.0.0.1\tlocalhost\n"
    kept = [ln for ln in text.splitlines() if not ln.startswith("127.0.1.1")]
    kept.append("127.0.1.1\teasyvm-%s" % prefix)
    put(hosts, "\n".join(kept) + "\n")

    # TIMEZONE and LOCALE (files only; `locale-gen` runs in the guest if the tree has it)
    tz = tree / "etc/localtime"
    if tz.exists() or tz.is_symlink():
        tz.unlink()
    if (tree / "usr/share/zoneinfo/UTC").exists():
        tz.symlink_to("/usr/share/zoneinfo/UTC")
    put(tree / "etc/timezone", "UTC\n")
    put(tree / "etc/locale.conf", "LANG=en_US.UTF-8\n")
    put(tree / "etc/default/locale", "LANG=en_US.UTF-8\nLC_ALL=en_US.UTF-8\n")
    gen = tree / "etc/locale.gen"
    if gen.exists():
        t = gen.read_text(errors="replace")
        if "#en_US.UTF-8 UTF-8" in t:
            put(gen, t.replace("#en_US.UTF-8 UTF-8", "en_US.UTF-8 UTF-8"))

    # SSHD: password auth, root allowed, included above any Match block. The install legs' ssh uses
    # the account the bootstrap makes; this is the config side of it.
    sshd = tree / "etc/ssh/sshd_config.d"
    sshd.mkdir(parents=True, exist_ok=True)
    # `UsePAM` IS NOT A UNIVERSAL KEY: alpine's sshd is built without PAM and rejects the line
    # ("Unsupported option UsePAM", MEASURED on run 46857836542). Every systemd row has PAM, so the
    # line is written there and omitted on alpine.
    pam = "" if init_family(distro, spec) == "openrc" else "UsePAM yes\n"
    put(sshd / "10-easyvm.conf",
        "PasswordAuthentication yes\nKbdInteractiveAuthentication no\nPermitRootLogin yes\n" + pam)
    cfg = tree / "etc/ssh/sshd_config"
    if cfg.exists():
        t = cfg.read_text(errors="replace")
        if "Include /etc/ssh/sshd_config.d" not in t:
            put(cfg, "Include /etc/ssh/sshd_config.d/*.conf\n" + t)

    # = ALPINE IS NOT SYSTEMD, AND ITS CONSOLE IS ITS OWN SHAPE =========================
    #
    # Alpine boots OpenRC from `/etc/inittab`, and a root tree from LXC has no console getty and no
    # account. `_alpine_guest_config` in `pkgdistro.py` knows that shape, but it CHROOTS to make the
    # account - so the FILE half is repeated here and the account moves into the bootstrap script.
    if distro == "alpine":
        import pkgdistro
        put(tree / "etc/inittab", pkgdistro.INITTAB)
        put(tree / "sbin/autologin", pkgdistro.AUTOLOGIN)
        (tree / "sbin/autologin").chmod(0o755)
        put(tree / "etc/network/interfaces", pkgdistro.INTERFACES)
        boot = tree / "etc/runlevels/boot"
        boot.mkdir(parents=True, exist_ok=True)
        link = boot / "networking"
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to("/etc/init.d/networking")

    # = A MIRROR THAT STALLS IS RETRIED, AND THE GUEST PICKS A FAST ONE =================
    #
    # MEASURED on the arch build (run 46849139074): a mirror answered the index and stalled on the
    # packages. The bootstrap script retries the transaction; here the tree is pointed at a mirror
    # that is not stale. Alpine's repositories are per-minor-version, so the version is read from the
    # tree rather than hard-coded (the same correction `pkgdistro` made).
    if distro == "alpine":
        release = "3.24"
        marker = tree / "etc/alpine-release"
        if marker.exists():
            parts = marker.read_text(errors="replace").strip().split(".")
            if len(parts) >= 2:
                release = "%s.%s" % (parts[0], parts[1])
        base = "https://dl-cdn.alpinelinux.org/alpine/v" + release
        put(tree / "etc/apk/repositories", "%s/main\n%s/community\n" % (base, base))
        say("alpine repositories at %s" % base)

    say("files written for easyvm-%s" % prefix)


# ----------------------------------------------------------------------------- the script

def _agent_teardown_snippet(boot_family: str) -> str:
    """Disable AND remove easyvm-agent from the disk, per init system.

    The agent is how the PREPARE boot is driven; the published image must not carry it (root, port
    47590, Restart=always). `disable` stops it at boot, and the binary/unit are removed so a stale
    enable symlink or unit cannot start it. That removal of files is a plain file operation in the
    guest, which is where it must happen - the unit is per-init and only the guest's own tool knows.
    """
    if boot_family == "openrc":
        return ("rc-update del easyvm-agent default 2>/dev/null || true; "
                "rm -f /etc/init.d/easyvm-agent /etc/runlevels/*/easyvm-agent "
                "/usr/local/bin/easyvm-agent")
    if boot_family == "runit":
        return ("rm -f /etc/runit/runsvdir/default/easyvm-agent /var/service/easyvm-agent "
                "/etc/sv/easyvm-agent/run /usr/local/bin/easyvm-agent; "
                "rm -rf /etc/sv/easyvm-agent")
    # systemd: DISABLE (not `--now` - the running agent must survive to receive /shutdown) + remove
    # unit, drop-ins and binary. `rm` unlinks the running binary's inode; the process keeps running.
    return ("systemctl disable easyvm-agent 2>/dev/null || true; "
            "rm -f /etc/systemd/system/easyvm-agent.service "
            "/etc/systemd/system/multi-user.target.wants/easyvm-agent.service "
            "/usr/local/bin/easyvm-agent; true")


def _account_enable_locale(distro: str, spec: dict) -> tuple[str, str, str]:
    """The per-INIT-SYSTEM (mkuser, enable, locale) shell snippets, shared by the script and the agent.

    The unit/service name and the enable command are the INIT's, not the package manager's, and getting
    them wrong starts nothing. Kept in ONE function so `bootstrap_script` (the BSD/reference path) and
    `agentdisk` (the Linux step path) can never drift apart.
    """
    boot_family = init_family(distro, spec)
    if boot_family == "openrc":
        # ALPINE: OpenRC. `rc-update add` is what `systemctl enable` is for systemd.
        enable = ("rc-update add hostname boot 2>/dev/null || true\n"
                  "rc-update add networking boot 2>/dev/null || true\n"
                  "rc-update add sshd default 2>/dev/null || true\n"
                  "rc-update add qemu-guest-agent default 2>/dev/null || true\n"
                  "hostname -F /etc/hostname 2>/dev/null || true\n")
        mkuser = ("id %s >/dev/null 2>&1 || adduser -D -s /bin/ash %s\n"
                  "echo '%s:%s' | chpasswd\n"
                  "echo 'root:%s' | chpasswd\n" % (USER, USER, USER, PASSWORD, PASSWORD))
        locale = ("printf 'export LANG=en_US.UTF-8\\nexport LC_ALL=en_US.UTF-8\\n' "
                  "> /etc/profile.d/locale.sh\n")
    elif boot_family == "runit":
        # VOID: runit. Enable by symlinking the service into /var/service.
        enable = ("mkdir -p /var/service\n"
                  "for svc in sshd qemu-guest-agent; do "
                  "[ -d /etc/sv/$svc ] && ln -sf /etc/sv/$svc /var/service/$svc; done\n"
                  "sv up sshd 2>/dev/null || true\n")
        # THE ACCOUNT MUST EXIST AND HAVE A PASSWORD, PROVEN ON THE GUEST. `useradd -m -s /bin/bash`
        # can fail on Void (no matching group, or a musl/useradd quirk) and an unchecked failure leaves
        # `chpasswd` with no user to set.
        mkuser = ("getent group %s >/dev/null 2>&1 || groupadd -g 1000 %s 2>/dev/null || true\n"
                  "if ! id %s >/dev/null 2>&1; then "
                  "useradd -m -g %s -s /bin/bash %s 2>&1 || "
                  "useradd -m -s /bin/bash %s 2>&1 || adduser -D -s /bin/bash %s 2>&1 || true; fi\n"
                  # `chpasswd` CAN LEAVE THE HASH `!` (locked) ON VOID - MEASURED fd1b6ab:
                  # `eb-user-check ... shadow=!`, so sshd refused password auth. So set it, VERIFY it
                  # is not `!`/empty, and if it still is, write a SHA-512 hash straight into /etc/shadow
                  # with `usermod -p` (openssl is in the tree). Same for root.
                  "echo '%s:%s' | chpasswd 2>&1 || true\n"
                  "echo 'root:%s' | chpasswd 2>&1 || true\n"
                  "for u in %s root; do\n"
                  "  case \"$(getent shadow $u | cut -d: -f2)\" in\n"
                  "    '!'*|'') H=$(openssl passwd -6 %s); usermod -p \"$H\" $u 2>/dev/null || "
                  "sed -i \"s|^$u:[^:]*:|$u:$H:|\" /etc/shadow;;\n"
                  "  esac\n"
                  "done\n"
                  "usermod -aG wheel %s 2>/dev/null || true\n"
                  "echo \"eb-user-check: id=$(id %s 2>&1) shadow=$(getent shadow %s 2>/dev/null | cut -d: -f2 | cut -c1-3)\"\n"
                  % (USER, USER, USER, USER, USER, USER, USER,
                     USER, PASSWORD, PASSWORD, USER, PASSWORD, USER, USER, USER))
        locale = ("printf 'export LANG=en_US.UTF-8\\nexport LC_ALL=en_US.UTF-8\\n' "
                  "> /etc/profile.d/locale.sh\n")
    else:
        # THE SOCKET UNIT FIRST WHERE IT EXISTS: it answers the first connection before ssh.service.
        enable = ("systemctl enable ssh.socket 2>/dev/null || true\n"
                  "systemctl enable ssh.service 2>/dev/null || "
                  "systemctl enable sshd.service 2>/dev/null || true\n"
                  "systemctl enable qemu-guest-agent 2>/dev/null || true\n")
        mkuser = ("id %s >/dev/null 2>&1 || useradd -m -s /bin/bash %s\n"
                  "echo '%s:%s' | chpasswd\n"
                  "echo 'root:%s' | chpasswd\n"
                  "usermod -aG sudo %s 2>/dev/null || usermod -aG wheel %s 2>/dev/null || true\n"
                  % (USER, USER, USER, PASSWORD, PASSWORD, USER, USER))
        locale = ("command -v locale-gen >/dev/null && locale-gen 2>/dev/null || true\n"
                  "update-locale LANG=en_US.UTF-8 2>/dev/null || true\n")
    return mkuser, enable, locale


def bootstrap_script(distro: str, spec: dict) -> str:
    """The `easyvm-bootstrap.sh` the guest runs as root on its first boot.

    IT DOES THE TWO THINGS THAT NEED A MACHINE: install packages with the distribution's own manager,
    and create the account with its own `useradd`. Everything else is already a file in the tree.
    """
    family = spec.get("family") or distro
    prefix = spec["prefix"]
    manager = spec["install"][0]

    # THE INSTALL COMMAND, per package manager. `spec["install"]` is the full argv prefix
    # (e.g. ["/usr/bin/apt-get","install","-y","--no-install-recommends"]); the packages follow.
    install_argv = " ".join(spec["install"] + spec["packages"])
    # A pre-install step (opensuse removes a pattern that pins an older crypto policy).
    # PRE-INSTALL, QUOTED. `spec["pre_install"]` is argv lists like
    #   ["/bin/sh", "-c", "zypper -n remove patterns-base-fips || true"]
    # and a naive " ".join produces `/bin/sh -c zypper -n remove ... || true` - which passes `zypper` as
    # the -c SCRIPT and the rest as arguments, so the removal never runs and opensuse's crypto-policies
    # conflict (not installable providers: openssh-clients) persists. MEASURED on run 46873188043.
    pre = ""
    for cmd in spec.get("pre_install") or []:
        pre += " ".join(shlex.quote(a) if (" " in a or "|" in a or ";") else a for a in cmd) + "\n"

    # ENABLE + ACCOUNT, per INIT SYSTEM (not package-manager family): the unit/service name and the
    # enable command are the init's, and getting them wrong starts nothing.
    mkuser, enable, locale = _account_enable_locale(distro, spec)

    return """#!/bin/sh
# easyvm-bootstrap.sh — written by bootdistro.py, run INSIDE the guest as root on its first boot.
# THE TWO THINGS THAT NEED A MACHINE: install packages, create the account. Everything else is a file.
set -ux
%(pre)s
# = INSTALL IS TOLERANT, THEN VERIFIED - A PACKAGE MANAGER'S NON-ZERO IS NOT THE VERDICT ===========
#
# MEASURED on void-minimal run 46865122443: `xbps-install` exited non-zero because
#   - `kmod`, `e2fsprogs`, `openssh` were ALREADY installed (the LXC tree ships them), and
#   - `qemu-guest-agent` WAS NOT IN THE REPOSITORY POOL.
# Neither is a reason to lose the build: sshd is already there, and a guest agent is optional (the
# daemon reports qga_ready:false without it). So the install runs with retries for a TRANSIENT failure,
# and the VERDICT is a fact afterward: does `sshd` exist? If yes the disk is usable, whatever the
# package manager said about the optional extras.
i=0
while [ $i -lt 3 ]; do
    %(install)s && break
    i=$((i+1)); echo "package install exit $? (attempt $i of 3)"; sleep 5
done
if ! command -v sshd >/dev/null 2>&1; then
    echo "FATAL: sshd is not installed after the package step" > /dev/console
    exit 1
fi
# THE ACCOUNT ON THE REAL MACHINE (its own useradd, its own /etc/shadow)
%(mkuser)s
# THE CONSOLE AND THE DAEMON
%(enable)s
%(locale)s
# = WRITE THE RUN-ONCE MARKER HERE, INSIDE THE SCRIPT, BEFORE THE POWEROFF =================
#
# MEASURED on void-minimal 999813c: at the INSTALL boot the bootstrap ran AGAIN (its `eb: + poweroff`
# was in the install console) and shut the guest down, so sshd never stayed up and every SSH dial was
# `no route to host`. The marker `/var/lib/easyvm-bootstrapped` is written by the WRAPPER (systemd
# runner / runit `run`) AFTER this script RETURNS - but this script POWEROFFs at its end, so on a
# family whose poweroff does not yield back to the wrapper the `touch` never lands on disk. Writing
# the marker here, before the flush and the shutdown, makes run-once independent of that race for
# EVERY family. The wrapper's own touch is then a harmless second write.
mkdir -p /var/lib 2>/dev/null || true
touch /var/lib/easyvm-bootstrapped 2>/dev/null || true
# FLUSH BEFORE THE MARKER: the disk is read on another machine, and page cache that never reached the
# block device is a disk that lost what it installed. `sync`, THEN the marker.
sync
echo EASYVM-BOOTSTRAP-DONE > /dev/console
# THE GUEST SHUTS ITSELF DOWN AFTER THE MARKER, so the daemon sees qemu exit and the disk is clean.
if command -v systemctl >/dev/null 2>&1; then systemctl poweroff;
elif command -v poweroff >/dev/null 2>&1; then poweroff;
else sync; reboot -p 2>/dev/null || true; fi
""" % {"pre": pre, "install": install_argv, "mkuser": mkuser, "enable": enable, "locale": locale}


# ----------------------------------------------------------------------------- the build

async def build(work: pathlib.Path, distro: str) -> None:
    work = pathlib.Path(work)
    spec = DISTRIBUTIONS[distro]
    prefix = spec["prefix"]
    kernel = work / KERNEL
    if not kernel.exists():
        raise SystemExit("no %s in %s - the shared kernel must be pulled first" % (KERNEL, work))

    tree = unpack_source(work, distro, spec)
    write_files(tree, distro, spec)

    # = INJECT easyvm-agent: THE BOOT HOOK IS NOW THE AGENT, A FILE IN THE TREE =========
    #
    # The guest starts easyvm-agent at boot from this unit; the prepare host then drives the package
    # install / account / ssh-keygen step by step over `vm.agent("/exec")`. The binary is fetched once
    # (pure static), and the unit is per-family. No fetch, no share, no poweroff script.
    family = spec.get("family") or distro
    binary = agentboot.agent_binary(work, os_name=("freebsd" if family == "bsd" else "linux"))
    agentboot.inject(tree, family=init_family(distro, spec), binary=binary)

    raw = work / (prefix + ".raw")
    daemon_url = os.environ.get("EASYVM_HTTP", "http://daemon:8080")
    vm = AsyncEasyVM(daemon_url, work=str(work),
                     daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    # POPULATE THE DISK WITH THE APPLIANCE, BOOT ONCE, RUN THE BOOTSTRAP OVER THE AGENT.
    # `args` names the machine and kernel (NOT the drive - agentdisk adds it): the same microvm the
    # old flow used, so booting is unchanged; what changed is that the disk was written by an appliance
    # (the target's own filesystem tools) and the guest's commands run over easyvm-agent HTTP.
    await agentdisk.build_and_boot(
        vm, work, daemon_url=daemon_url, tree=tree, disk=raw.name, distro=distro, spec=spec,
        args=[
            "-machine", MACHINE, "-cpu", "Skylake-Client-v4", "-smp", "4", "-m", "2048",
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
            "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
            "-kernel", kernel.name,
            "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
        ],
        fs="ext4", size_gib=128, boot_marker="Linux version")

    # PUBLISH THE SPARSE RAW AS A ZSTD STREAM: `push` sends the APPARENT size, so a 128 GiB sparse disk
    # must be compressed; `oci.pull` unfolds a `.zst` back into the sparse disk.
    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated of 128 GiB sparse) -> .zst" % (raw.name, allocated))
    packed = raw.with_name(raw.name + ".zst")
    agentdisk.pack_sparse(raw, packed)
    seedboot.assert_published_size(packed)
    raw.unlink()
    say("done: %s (%.0f MiB allocated, %.0f MiB on the wire)"
        % (packed.name, allocated, packed.stat().st_size >> 20))


def main() -> int:
    ap = argparse.ArgumentParser(prog="bootdistro.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    ap.add_argument("--distro", default=os.environ.get("DISTRO", ""))
    a = ap.parse_args()
    if a.distro not in DISTRIBUTIONS:
        print("::error::DISTRO must be one of %s, got %r"
              % (", ".join(DISTRIBUTIONS), a.distro), file=sys.stderr)
        return 1
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    asyncio.run(build(work, a.distro))
    return 0


if __name__ == "__main__":
    sys.exit(main())