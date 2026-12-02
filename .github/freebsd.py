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
MAKEFS_SIZE = "4g"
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


def _relocate_ufs2_superblock(image: pathlib.Path) -> None:
    """Move a UFS2 superblock from NetBSD's 0x2000 to FreeBSD's 0x10000.

    = WHY THIS EXISTS =================================================================
    #
    # `makefs` from Debian is the MirOS/NetBSD line (`20190105-3`), and it writes a UFS2
    # superblock at 0x2000. FreeBSD requires `SBLOCK_UFS2 == 0x10000` and refuses to mount
    # anything else:
    #
    #     UFS2 superblock failed: fs->fs_sblockloc (0x2000) != SBLOCK_UFS2 (0x10000)
    #
    # = WHAT IS MOVED, AND WHY EXACTLY THESE TWO FIELDS =================================
    #
    # The UFS2 superblock is 8192 bytes (`SBLOCKSIZE`). Two int64 fields name its own byte
    # position, and both must agree with where it now lives:
    #
    #     +0xa0   fs_sblockactualloc   this superblock's actual offset
    #     +0x3e8  fs_sblockloc         the STANDARD superblock offset FreeBSD validates
    #
    # and the magic (`FS_UFS2_MAGIC`, 0x19540119) sits at +0x55c, which is how this checks
    # that what it found really is a UFS2 superblock before touching it.
    #
    # A FAILED CHECK RAISES. A build that writes a disk FreeBSD cannot mount and says nothing
    # is worse than one that stops, because the guest then hangs at `mountroot>` with no clue.
    """
    import struct

    SBLOCK_SIZE = 8192
    NETBSD_SBLOCK = 0x2000
    FREEBSD_SBLOCK = 0x10000
    FIELDS = (0xA0, 0x3E8)          # fs_sblockactualloc, fs_sblockloc
    FS_UFS2_MAGIC = 0x19540119
    MAGIC_OFF = 0x55C

    with open(image, "r+b") as f:
        # ALREADY MOVED, on a reused work directory: 0x10000 carries the magic AND names itself.
        f.seek(FREEBSD_SBLOCK)
        head = f.read(SBLOCK_SIZE)
        if len(head) == SBLOCK_SIZE and \
                struct.unpack_from("<I", head, MAGIC_OFF)[0] == FS_UFS2_MAGIC and \
                all(struct.unpack_from("<q", head, off)[0] == FREEBSD_SBLOCK for off in FIELDS):
            say("UFS2 superblock already at 0x10000; nothing to move")
            return
        f.seek(NETBSD_SBLOCK)
        sb = bytearray(f.read(SBLOCK_SIZE))
        if len(sb) != SBLOCK_SIZE:
            raise SystemExit("%s: no 8 KiB superblock at 0x%x" % (image, NETBSD_SBLOCK))

        magic = struct.unpack_from("<I", sb, MAGIC_OFF)[0]
        if magic != FS_UFS2_MAGIC:
            # EITHER the makefs already writes the FreeBSD layout (then 0x10000 has it), or this is
            # not a UFS2 image at all. The first is fine; the second is a build that cannot boot.
            f.seek(FREEBSD_SBLOCK)
            head = f.read(SBLOCK_SIZE)
            if len(head) == SBLOCK_SIZE and \
                    struct.unpack_from("<I", head, MAGIC_OFF)[0] == FS_UFS2_MAGIC:
                say("UFS2 superblock already at 0x10000; nothing to move")
                return
            raise SystemExit(
                "%s: at 0x%x the magic is 0x%x, not UFS2's 0x%x, and 0x%x has no UFS2 "
                "superblock either - this is not a UFS2 image"
                % (image, NETBSD_SBLOCK, magic, FS_UFS2_MAGIC, FREEBSD_SBLOCK))

        for off in FIELDS:
            before = struct.unpack_from("<q", sb, off)[0]
            if before not in (NETBSD_SBLOCK, 0):
                raise SystemExit(
                    "%s: fs field at +0x%x is 0x%x, expected 0x%x - refusing to guess"
                    % (image, off, before, NETBSD_SBLOCK))
            struct.pack_into("<q", sb, off, FREEBSD_SBLOCK)

        f.seek(FREEBSD_SBLOCK)
        f.write(sb)
    say("UFS2 superblock moved 0x%x -> 0x%x (FreeBSD's SBLOCK_UFS2)"
        % (NETBSD_SBLOCK, FREEBSD_SBLOCK))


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
        "kld_list=\"virtio_blk virtio_pci virtio_net\"",
        "ntpd_enable=\"NO\"",
        "sendmail_enable=\"NONE\"",
        "syslogd_flags=\"-ss\"",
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
    write(root, "etc/fstab", "\n".join([
        "/dev/vtbd0\t/\tufs\trw\t1 1",
        "devfs\t/dev\tdevfs\trw\t0 0",
        "fdescfs\t/dev/fd\tfdescfs\trw\t0 0",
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
        text = re.sub(r'^(ttyu0\s+"[^"]*"\s+\S+\s+)off(\s|$)', r'\1on\2', text, flags=re.M)
        text = re.sub(r'^(ttyu0\s+"[^"]*"\s+\S+\s+)onifexists(\s|$)', r'\1on\2', text, flags=re.M)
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
    run(["makefs", "-t", "ffs", "-s", MAKEFS_SIZE, "-f", MAKEFS_INODES, "-o", "version=2",
         str(raw), str(root)], step="makefs (native FFS, UFS2)")

    # = DEBIAN'S `makefs` WRITES UFS2 WITH NETBSD'S SUPERBLOCK OFFSET ==================
    #
    # MEASURED against the image this very function built, install run 46776114742:
    #
    #     UFS2 superblock failed: fs->fs_sblockloc (0x2000) != SBLOCK_UFS2 (0x10000)
    #     Mounting from ufs:/dev/vtbd0 failed with error 2.
    #
    # The `makefs` in the client image is `20190105-3`, which is the MirOS/NetBSD line: it lays a
    # UFS2 superblock down at **0x2000**, right after the boot block. FreeBSD's UFS2 requires it at
    # **0x10000** (`sys/ufs/ffs/fs.h`: `#define SBLOCK_UFS2 65536`), and FreeBSD's own makefs is the
    # one with the `SBLOCK_UFS2 + SBLOCKSIZE` size arithmetic that puts it there.
    #
    # SO THE IMAGE IS MOVED INTO THE LAYOUT FREEBSD READS. The superblock is 8192 bytes and carries
    # exactly two fields that name its own position: `fs_sblockactualloc` (+0xa0) and `fs_sblockloc`
    # (+0x3e8). Both are rewritten to 0x10000 along with the copy. The old copy at 0x2000 is left
    # alone - it is harmless, and FreeBSD reads 0x10000.
    #
    # VERIFIED locally on a 4 GiB image from this function:
    #     magic @0x1055c: 19015419       (FS_UFS2_MAGIC, where FreeBSD looks)
    #     sblockloc: 0x10000   actualloc: 0x10000
    _relocate_ufs2_superblock(raw)

    out = work / (PREFIX + ".qcow2")
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", "-c", str(raw), str(out)],
        step="qemu-img convert")
    raw.unlink(missing_ok=True)
    say("done: %s (%.0f MiB)" % (out.name, out.stat().st_size >> 20))
    return 0


if __name__ == "__main__":
    sys.exit(main())
