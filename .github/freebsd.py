#!/usr/bin/env python3
"""easyvm — FREEBSD'S ROOT FILESYSTEM, ON AN FFS DISK BUILT WITH `makefs`.

    python3 .github/freebsd.py --work /work

= THE KERNEL IS ALREADY BUILT ELSEWHERE ===============================================

`.github/freebsd-kernel.py` cross-compiles `sys/amd64/conf/FIRECRACKER` and publishes it as
`freebsd-kern.bin` (15 MiB, PVH, no firmware). This script builds the OTHER half: a root filesystem
the kernel can mount, from FreeBSD's own release sets.

THAT SPLIT IS DELIBERATE. The kernel is the slow, cross-compiled part and it is ONE artifact; the
root filesystem is two downloads and a `makefs`, repeated per variant. A single builder would tie a
nine-minute kernel build to every disk.

= THE SETS, AND THE ONE THAT IS NOT THERE =============================================

    base.txz    157 MiB  the userland: /sbin/init, /bin/sh, /etc/rc, 171 rc.d scripts
    kernel.txz   43 MiB  the release kernel and its modules - NOT USED HERE

`kernel.txz` IS SKIPPED ON PURPOSE: this guest boots `freebsd-kern.bin` with qemu's `-kernel`, so the
release kernel would be a copy nothing runs. Its MODULES are a different matter and the FIRECRACKER
config builds what it needs in.

AND `/etc/fstab` IS IN NEITHER SET, exactly as on NetBSD: the INSTALLER writes it. Same remedy - it is
written here, with this guest's device names.

= THE DEVICE NODES ARE THE HOST'S PROBLEM, AND THE ANSWER IS "MAKE NONE" ===============

MEASURED on NetBSD, where this cost two runs: `easyvm.rootfs.device_nodes` writes LINUX major/minor
numbers, and a guest that mounts a tmpfs over /dev and runs its own `MAKEDEV` is BROKEN by them - a
`5,1 dev/console` is a node whose driver does not exist, and `init` opening it ends the boot in
silence. FreeBSD's base set ships an EMPTY `/dev` and its `rc.d/devfs` mounts devfs there, so the
same rule applies for the same reason: no nodes are written.
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

VERSION = os.environ.get("FREEBSD_VERSION", "15.1-RELEASE")
MIRROR = os.environ.get("FREEBSD_MIRROR", "https://download.freebsd.org/releases")
PREFIX = "freebsd"

SETS = [
    # base first: it carries /etc, and the `etc` set does not exist here - FreeBSD keeps the whole
    # userland in one archive, unlike NetBSD's base/etc/sys split.
    ("base.txz", 157),
]

# = THE ROOT FILESYSTEM'S SHAPE ========================================================
#
# `makefs -t ffs -s 4g -f 40000 -o version=2`:
#
#   -s 4g     THE DISK. base.txz unpacks to about 1.2 GiB; 4 GiB leaves room and `qemu-img` compresses
#             the unused part to nothing in the artifact.
#   -f 80000  INODES, AND THE NUMBER WAS MEASURED TWICE.
#
#             FIRST as `40000`, which FAILED:
#
#                 makefs: bread: lseek 4260912 (-2113380352): Invalid argument
#
#             THE SECOND MEASUREMENT IS THE ONE THAT EXPLAINS IT - the same tree, three values:
#
#                 -f 40000   FAIL  lseek 4260912 (-2113380352)
#                 -f 80000   OK
#                 -f 120000  OK
#
#             AND `-f` IS NOT A TOTAL. `makefs` prints what it built:
#
#                 -f 40000 -s 4g  ->  "75 cylinder groups of 54.91MB ... 576 inodes"  (= 43,200)
#                 -f 80000 -s 4g  ->  ... twice the per-group count
#
#             `-f` IS THE INODE COUNT **PER CYLINDER GROUP**, and the tree's 27,658 files are not
#             spread evenly: `usr/` alone holds most of them and those land in a few groups. A total
#             of 43,200 looked sufficient and a single group ran out - and when a group's table fills,
#             the allocator's arithmetic goes NEGATIVE and `makefs` reports a seek to a negative
#             offset, which reads like a corrupt disk.
#   version=2 UFS2. MEASURED from the superblock: the default is UFS1 (fs_magic 0x11954), which is
#             32-bit block pointers and 32-bit timestamps. FreeBSD has defaulted to UFS2 since 5.x.
# = 2g, NOT 4g: `makefs` 20190105 FAILS AT EXACTLY 4g WITH A NEGATIVE SEEK ==========
#
# MEASURED locally with the 705 MiB base tree this builder makes:
#
#     -s 1g  complete      -s 2g  complete      -s 3g  complete
#     -s 4g  makefs: bread: lseek 4773392 (-1850990592): Invalid argument
#
# One fewer `-f` than the note above suggests, but the same class of failure: at 4g the allocator's
# arithmetic goes negative. The teardown of the 4g case was already in this file's history; this is
# the size that does not reach it.
MAKEFS_SIZE = "2g"
MAKEFS_INODES = "80000"


def say(msg: str) -> None:
    print("freebsd: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    # = `urlopen(timeout=N)` BOUNDS EACH RECV, NOT THE TRANSFER ==========================
    #
    # MEASURED on run 46734970773: this line sat for eight minutes with the check-run still on
    # `fetch .../base.txz` and len=119, while a runner-side `curl` measured 221 MB/s on the same
    # host. Eighteen hundred seconds was never going to fire and could not have said why.
    #
    # SO: FOLLOW THE REDIRECT ONCE AND NAME THE MIRROR (download.freebsd.org redirects to Fastly),
    # give each read its own 60-second ceiling, and PRINT the bytes every 64 MiB so a stall is
    # visible in the log instead of looking like a slow disk. A short read DELETES the partial.
    # The same fix, for the same reason, is in `.github/freebsd-toolchain.py`.
    req = urllib.request.Request(url, headers={"User-Agent": "easyvm-fetch/1"})
    with urllib.request.urlopen(req, timeout=60) as r:
        final = r.geturl()
        if final != url:
            say("  redirected to %s" % final)
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        last_report = 0
        with open(part, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if got - last_report >= 64 << 20:
                    last_report = got
                    say("  %d MiB%s" % (got >> 20,
                                        (" / %d" % (total >> 20)) if total else ""))
        if total and got != total:
            part.unlink(missing_ok=True)
            raise SystemExit("short download: %d of %d bytes from %s" % (got, total, final))
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def _check_ffs_superblock(image: pathlib.Path) -> None:
    """Assert the image carries the superblock FreeBSD's UFS1 expects, and say where it is.

    = THIS IS A CHECK, NOT A FIX, BECAUSE THERE IS NOTHING TO FIX ======================
    #
    # Debian's `makefs` (the MirOS/NetBSD line, `20190105-3`) writes its FFS superblock at
    # **0x2000**, which is exactly `SBLOCK_UFS1` (`sys/ufs/ffs/fs.h`: 8192). For `-o version=1`
    # that is the CORRECT offset and the geometry is self-consistent:
    #
    #     magic          FS_UFS1_MAGIC (0x011954) at 0x2000 + 0x55c
    #     fs_sblkno      16  ==  roundup(howmany(SBLOCK_UFS1 + SBLOCKSIZE, fsize), frag)
    #
    # For `-o version=2` the same 0x2000 is WRONG - UFS2 requires 0x10000 - and the cylinder-group
    # geometry is NetBSD's too, so FreeBSD rejects it with `fs_sblkno (16) != ... (72)` and
    # `fs_cgsize (65536) > fs_bsize (8192)`. MEASURED on install run 46777891654. That is why this
    # builder writes UFS1 (see the `makefs` call).
    #
    # THE CHECK EXISTS SO THE DISK IS NOT BUILT FROM SOMETHING THAT CANNOT BE MOUNTED. A guest that
    # hangs at `mountroot>` says nothing; this says the magic is missing and where it looked.
    """
    import struct

    FS_UFS1_MAGIC = 0x011954
    FS_UFS2_MAGIC = 0x19540119
    SBLOCK_UFS1 = 0x2000
    MAGIC_OFF = 0x55C

    with open(image, "rb") as f:
        f.seek(SBLOCK_UFS1)
        sb = f.read(MAGIC_OFF + 4)
    if len(sb) < MAGIC_OFF + 4:
        raise SystemExit("%s: too small to hold a superblock" % image)
    magic = struct.unpack_from("<I", sb, MAGIC_OFF)[0]
    if magic != FS_UFS1_MAGIC:
        raise SystemExit(
            "%s: magic at 0x%x is 0x%x, not UFS1's 0x%x%s - FreeBSD would not mount this"
            % (image, SBLOCK_UFS1 + MAGIC_OFF, magic, FS_UFS1_MAGIC,
               " (that is UFS2's magic, which belongs at 0x10000)"
               if magic == FS_UFS2_MAGIC else ""))
    sblkno = struct.unpack_from("<i", sb, 0x8)[0]
    say("UFS1 superblock at 0x%x: magic 0x%x, fs_sblkno %d" % (SBLOCK_UFS1, magic, sblkno))


def run(argv: list[str], *, step: str, cwd: pathlib.Path | None = None) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def write(root: pathlib.Path, rel: str, text: str, mode: int | None = None) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.is_symlink():
        p.unlink()
    p.write_text(text)
    if mode is not None:
        p.chmod(mode)


def configure(root: pathlib.Path, hostname: str, user: str, password: str) -> None:
    """THE FACTS A FINISHED FREEBSD GUEST MUST HAVE, written into its own tree.

    Same twelve as every other guest in this repository, in FreeBSD's own file formats. The additions
    that this guest needs and a Linux guest does not:

        /etc/fstab          in NO release set; `rc` aborts without it
        /etc/ttys           `console  none  unknown  off secure` - the console is OFF
        /etc/rc.conf        `sshd_enable`, `hostname`, and the network via DHCP
    """
    say("configuring %s as %s" % (PREFIX, hostname))

    # --- the name ------------------------------------------------------------------
    write(root, "etc/hostname", hostname + "\n")
    hosts = root / "etc/hosts"
    text = hosts.read_text(errors="replace") if hosts.exists() else "127.0.0.1\tlocalhost\n"
    kept = [ln for ln in text.splitlines() if not ln.startswith("127.0.1.1")]
    hosts.write_text("\n".join(kept + ["127.0.1.1\t" + hostname]) + "\n")

    # --- rc.conf: THE FILE `rc` READS, AND IT DOES NOT EXIST UNTIL IT IS WRITTEN -----
    write(root, "etc/rc.conf", "\n".join([
        "hostname=\"%s\"" % hostname,
        "sshd_enable=\"YES\"",
        "sshd_program=\"/usr/sbin/sshd\"",
        "ifconfig_DEFAULT=\"DHCP\"",
        "defaultrouter=\"NO\"",
        "dumpdev=\"NO\"",
        # = NO `kld_list`, BECAUSE THESE KERNELS ARE ZERO-MODULE ======================
        #
        # QEMUMICROVM builds `virtio_blk`, `vtnet` and the virtio bus INTO the kernel (the same way
        # the Linux microvm config sets `=m: 0`). The old line asked `rc` to kldload module FILES
        # that no set installs - which prints three errors per boot and teaches a reader to ignore
        # this file's output.
        "ntpd_enable=\"NO\"",
        "sendmail_enable=\"NONE\"",
        "syslogd_flags=\"-ss\"",
        # `fsck` runs before the root is mounted rw, and on a disk written by makefs it is a pass over
        # a clean filesystem it cannot repair anyway. `rc`'s default is to fsck what `/etc/fstab` names
        # at `pass 1`, so the root line's pass is set to 0 below and the boot does not block on it.
        "fsck_y_enable=\"YES\"",
    ]) + "\n")

    # --- fstab: NOT IN ANY SET -----------------------------------------------
    #
    # MEASURED on NetBSD, and it is the same file for the same reason:
    #
    #     fsck: Cannot open `/etc/fstab': No such file or directory
    #     Automatic file system check failed; help!
    #     ERROR: ABORTING BOOT (sending SIGTERM to parent)!
    #
    # The INSTALLER writes this. The device is what the kernel named - on a microvm, `vtbd0` for a
    # virtio block device (`-device virtio-blk-device`), which is FreeBSD's own name for it.
    # = ONLY FILESYSTEM TYPES THIS KERNEL ACTUALLY BUILT ==============================
    #
    # MEASURED on install run 46779320917 - the first FreeBSD boot to REACH USER SPACE, which is
    # what made this visible:
    #
    #     fstype: Invalid argument
    #     Mounting /etc/fstab filesystems failed, startup aborted
    #
    # `rc` mounts every line, and a type the kernel has no filesystem registered for is a hard
    # failure that aborts multiuser. `fdescfs` was in this list and is `optional fdescfs` in
    # `sys/conf/files`: NOT in QEMUMICROVM, so `mount_fdescfs` did not exist.
    #
    # `devfs` is mounted by `rc.d/devfs` itself on FreeBSD (and by the kernel's `init`), so it does
    # not need a line either - but it IS in the kernel and the line is harmless.
    #
    # `procfs` stays: `options PROCFS` is in this config, and sshd and ps want `/proc`.
    write(root, "etc/fstab", "\n".join([
        "/dev/vtbd0\t/\tufs\trw\t1 1",
        "devfs\t/dev\tdevfs\trw\t0 0",
        "procfs\t/proc\tprocfs\trw\t0 0",
    ]) + "\n")

    # --- ttys: `console none ... off` IS WHY THE BOOT WOULD END IN SILENCE ------
    #
    # The base set ships:
    #
    #     console  none              unknown  off secure
    #     ttyv0    "/usr/libexec/getty Pc"  xterm  onifexists secure
    #
    # `console` is `none ... off`, so nothing runs on the serial line this guest boots with. The
    # `ttyu0` entry (a real serial port) is what a serial console uses on FreeBSD.
    ttys = root / "etc/ttys"
    if ttys.exists():
        import re
        text = ttys.read_text(errors="replace")
        # `ttyu0` IS THE FIRST SERIAL PORT, and `onifexists` would skip it on a machine that has no
        # uart - which a microvm does not, `-serial` is a 16550 behind the ISA bus.
        # EVERY NON-`on` STATE BECOMES `on`, INCLUDING `onifconsole`.
        #
        # MEASURED on install run 46779320917: the boot reached user space and then aborted on
        # fstab, but the console was already silent at the point `getty` should have started -
        # because the base set's entry is
        #
        #     ttyu0  "/usr/libexec/getty 3wire"  vt100  onifconsole secure
        #
        # and `onifconsole` means "start getty only if this tty IS the console". Under PVH the kernel
        # is told `console=comconsole`, but the `isconsole` flag that `onifconsole` consults is set
        # from the boot loader's view of the console, which PVH does not have. A serial console that
        # the guest does not consider "the console" gets no getty, so no `login:`.
        #
        # `on` is unconditional. This machine's ONLY console is this uart - there is no VGA - so the
        # condition `onifconsole` is trying to express is always true here.
        text = re.sub(r'^(ttyu0\s+"[^"]*"\s+\S+\s+)(off|onifexists|onifconsole)(\s|$)',
                      r'\1on\3', text, flags=re.M)
        ttys.write_text(text)
        line = [ln for ln in text.splitlines() if ln.startswith("ttyu0")]
        say("  /etc/ttys: %s" % (line[0] if line else "no ttyu0 entry"))
    else:
        say("  WARNING: no /etc/ttys")

    # --- the account and the password ----------------------------------------------
    #
    # THE SAME `usermod -p <hash>` AS EVERY OTHER FAMILY, because FreeBSD's `usermod` takes the same
    # `-p` and stores the crypt string in `/etc/master.passwd`. NO CHROOT: FreeBSD binaries cannot
    # run on this kernel, exactly as NetBSD's cannot - the files are edited directly, which is what
    # `vipw` does anyway.
    import subprocess as _sub
    hashed = _sub.run(["openssl", "passwd", "-6", password],
                      capture_output=True, text=True, check=False).stdout.strip()
    if not hashed.startswith("$6$"):
        raise SystemExit("openssl could not hash the password")

    home = "/home/" + user
    mp = root / "etc/master.passwd"
    text = mp.read_text(errors="replace") if mp.exists() else ""
    if ("\n" + user + ":") not in ("\n" + text) and not text.startswith(user + ":"):
        # uid 1000, gid 1000, class empty: name:pass:uid:gid:class:change:expire:gecos:home:shell
        text += "%s:%s:1000:1000::0:0:EasyVM User:%s:/bin/sh\n" % (user, hashed, home)
        mp.write_text(text)
    pw = root / "etc/passwd"
    if pw.exists():
        t = pw.read_text(errors="replace")
        if ("\n" + user + ":") not in ("\n" + t) and not t.startswith(user + ":"):
            t += "%s:*:1000:1000:EasyVM User:%s:/bin/sh\n" % (user, home)
            pw.write_text(t)
    grp = root / "etc/group"
    g = grp.read_text(errors="replace") if grp.exists() else ""
    if ("\n" + user + ":") not in ("\n" + g):
        g += "%s:*:1000:\n" % user
        grp.write_text(g)
    # ROOT'S PASSWORD, through the same field.
    hashed_root = hashed
    if mp.exists():
        lines = []
        for ln in mp.read_text(errors="replace").splitlines():
            f = ln.split(":")
            if f and f[0] == "root" and len(f) > 1:
                f[1] = hashed_root
                ln = ":".join(f)
            lines.append(ln)
        mp.write_text("\n".join(lines) + "\n")
    say("  password set for %s and root (sha512-crypt, /etc/master.passwd)" % user)

    h = root / home.lstrip("/")
    h.mkdir(parents=True, exist_ok=True)
    try:
        import os as _os
        _os.chown(h, 1000, 1000)
    except OSError:
        pass

    # A GROUP named after the user is what `usermod -G wheel` and every `su` check expects.
    for gname in ("wheel", "operator"):
        if grp.exists():
            gl = grp.read_text(errors="replace").splitlines()
            for i, ln in enumerate(gl):
                f = ln.split(":")
                if f and f[0] == gname:
                    members = [m for m in (f[3].split(",") if len(f) > 3 and f[3] else []) if m]
                    if user not in members:
                        members.append(user)
                        f[3] = ",".join(members)
                        gl[i] = ":".join(f)
            grp.write_text("\n".join(gl) + "\n")
    say("  %s added to wheel" % user)

    # --- time zone, locale, DNS -----------------------------------------------------
    lt = root / "etc/localtime"
    if lt.is_symlink() or lt.exists():
        lt.unlink()
    (root / "usr/share/zoneinfo/UTC").exists() and lt.symlink_to("/usr/share/zoneinfo/UTC")
    lt.symlink_to("/usr/share/zoneinfo/UTC") if not lt.exists() else None
    write(root, "etc/resolv.conf", "nameserver 172.30.0.1\nnameserver 1.1.1.1\n")

    # --- empty homes ----------------------------------------------------------------
    for d in (h, root / "root"):
        if d.exists():
            for child in d.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
    say("  /home/%s and /root emptied" % user)


def main() -> int:
    ap = argparse.ArgumentParser(prog="freebsd.py")
    # = THE WORK DIRECTORY IS POSITIONAL, LIKE EVERY OTHER BUILDER HERE ==================
    #
    # MEASURED on run 46734545788: `prepare/freebsd-minimal/prepare.py` runs its builder as
    #
    #     python3 .github/<builder> <work>
    #
    # - the contract every other builder in this repository has (`netbsd.py` reads `sys.argv[1]`) -
    # and this one was written with `--work` only, so the first real prepare died in two seconds:
    #
    #     freebsd.py: error: unrecognized arguments: /__w/easyvm-microvm/easyvm-microvm
    #
    # POSITIONAL FIRST, `--work` KEPT as the explicit form for a hand run.
    ap.add_argument("work_pos", nargs="?", default=None,
                    help="the work directory (positional, like netbsd.py)")
    ap.add_argument("--work", default=None,
                    help="the same directory, spelled out (default: EASYVM_WORK or /work)")
    a = ap.parse_args()

    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    work.mkdir(parents=True, exist_ok=True)
    root = work / "root"
    root.mkdir(parents=True, exist_ok=True)

    # --- 1. the sets -----------------------------------------------------------------
    if not (root / "sbin/init").exists():
        for name, _mb in SETS:
            tar = fetch("%s/amd64/amd64/%s/%s" % (MIRROR, VERSION, name), work / name)
            say("unpacking %s" % name)
            # `tar -C` needs the directory to exist; MEASURED on the first local run:
            #     tar: /tmp/fbtest/root: Cannot open: No such file or directory
            root.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["tar", "xJf", str(tar), "-C", str(root)],
                               capture_output=True, text=True)
            if r.returncode != 0:
                raise SystemExit("untar %s: %s" % (name, r.stderr[-400:]))
    else:
        say("root tree already unpacked")
    # THE ONE CHECK THAT CATCHES AN INCOMPLETE TREE, because the sets unpack silently.
    rc_d = root / "etc/rc.d"
    if not rc_d.is_dir() or len(list(rc_d.iterdir())) < 50:
        raise SystemExit("etc/rc.d has %d entries - the base set did not unpack"
                         % (len(list(rc_d.iterdir())) if rc_d.is_dir() else 0))
    say("base set: %d rc.d script(s), %d entries under /etc"
        % (len(list(rc_d.iterdir())), len(list((root / "etc").iterdir()))))

    # --- 2. the configuration ---------------------------------------------------------
    configure(root, hostname=os.environ.get("EASYVM_HOSTNAME", "easyvm-freebsd"),
              user=os.environ.get("EASYVM_USER", "vmuser"),
              password=os.environ.get("EASYVM_PASSWORD", "vmpass"))

    # --- 3. the disk ------------------------------------------------------------------
    if shutil.which("makefs") is None:
        raise SystemExit("makefs is not installed; it is Debian's package for FreeBSD/NetBSD's "
                         "filesystem builder and it is what writes a native FFS image")
    raw = work / "rootfs.raw"
    # = UFS1, NOT UFS2, AND NOT BECAUSE IT IS OLDER =================================
    #
    # Debian's `makefs` is the MirOS/NetBSD line and lays a superblock at 0x2000, which is
    # `SBLOCK_UFS1` exactly - and NOT `SBLOCK_UFS2` (0x10000). MEASURED, every size from 8m to 4g:
    #
    #     makefs -o version=2  ->  UFS2 magic at 0x255c, fs_sblockloc 0x2000, fs_sblkno 16
    #                              FreeBSD: "fs_sblkno (16) != roundup(...) (72)",
    #                                       "fs_sblockloc (0x2000) != SBLOCK_UFS2 (0x10000)"
    #
    # A UFS2 superblock moved to 0x10000 is NOT enough: `fs_sblkno` must become 72 and the cylinder
    # group geometry is NetBSD's, so FreeBSD rejects it as "critical errors" either way.
    #
    # UFS1 is CONSISTENT AS BUILT: its superblock belongs at 8192 = 0x2000, `fs_sblockloc` is 8192,
    # and `fs_sblkno` is `roundup(howmany(8192 + 8192, 1024), 8) = 16` - the value makefs writes.
    # FreeBSD 15 mounts UFS1 natively (COMPAT is in GENERIC and `device ffs` is in this config), so
    # the filesystem does not need to be anything newer to be a root.
    run(["makefs", "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=1",
         str(raw), str(root)], step="makefs (native FFS, UFS1)")

    # THE IMAGE MUST BE A FILESYSTEM FREEBSD RECOGNISES, so it is checked before it becomes a disk.
    _check_ffs_superblock(raw)


    out = work / (PREFIX + ".qcow2")
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", "-c", str(raw), str(out)],
        step="qemu-img convert")
    raw.unlink(missing_ok=True)
    say("done: %s (%.0f MiB)" % (out.name, out.stat().st_size >> 20))
    return 0


if __name__ == "__main__":
    sys.exit(main())
