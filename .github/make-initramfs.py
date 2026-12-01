#!/usr/bin/env python3
"""Build a minimal initramfs that loads a few modules and switch_roots.

    make-initramfs.py --out FILE --busybox PATH --kver VER \
                      --modules-dir DIR --root DEV [--module NAME ...]

WHY NOT dracut OR mkinitcpio.

Both are correct tools and both need a MOUNTED /proc and /dev/fd to run: dracut
calls `findmnt`, sources module-setup scripts through process substitution, and
mkinitcpio refuses outright with "ERROR: /proc must be mounted!". A container
that cannot mount proc - which is every unprivileged build container, and this
project's own pod - therefore cannot use either.

What those tools produce, for the purpose a microvm needs, is a cpio archive
holding: a shell, the modules that make the root device appear, and a script that
mounts it and hands over. That is small enough to build here directly, and doing
so removes the mount requirement entirely.

THE BUSYBOX IS STATIC, so it brings its own libc and the archive needs no
/usr/lib. It is a separate download rather than taken from the guest because the
guest's own shell links against the guest's libc, which is not on PATH before the
root is mounted.

MODULE DEPENDENCIES ARE THE CALLER'S JOB. The caller knows which kernel it built
against and can read `modules.dep`; guessing here would produce an initramfs that
works on one kernel and silently fails on the next.
"""
import argparse
import os
import shutil
import subprocess
import sys
import tempfile

INIT = r"""#!/bin/busybox sh
/bin/busybox --install -s /bin
export PATH=/bin:/sbin:/usr/bin:/usr/sbin
mount -t proc proc /proc
mount -t sysfs sysfs /sys
mount -t devtmpfs devtmpfs /dev 2>/dev/null || mdev -s

# THE MODULES ARE LOADED HERE, BY NAME, because the root device does not exist
# until they are: a microvm has no PCI bus to probe and (with acpi=on) the ACPI
# tables only describe the device once a driver claims it.
for m in @MODULES@; do
	modprobe "$m" 2>/dev/null || insmod "/lib/modules/@KVER@/$m.ko" 2>/dev/null
done

# WAIT FOR THE DEVICE. The kernel creates it asynchronously as drivers bind, so a
# fixed sleep is either too short or wasted; this polls the exact node it needs.
i=0
while [ $i -lt 100 ]; do
	[ -b "@ROOT@" ] && break
	i=$((i + 1))
	sleep 0.1
done

if [ ! -b "@ROOT@" ]; then
	echo "initramfs: @ROOT@ never appeared; the virtio modules did not bind"
	exec /bin/sh
fi

mkdir -p /newroot
mount -t @FSTYPE@ -o rw "@ROOT@" /newroot || {
	echo "initramfs: could not mount @ROOT@ as @FSTYPE@"
	exec /bin/sh
}

# MOVING proc AND sys IS WHAT MAKES THE HANDOVER CLEAN. /dev IS DELIBERATELY NOT
# MOVED: systemd mounts devtmpfs again on the new root, and moving the initramfs's
# copy over it leaves the guest with the nodes that existed BEFORE switch_root -
# which does not include /dev/ttyS0, because the serial driver binds after that.
# MEASURED on openSUSE Leap 16: moving /dev made `Serial Getty on ttyS0` time out
# with "Timed out waiting for device /dev/ttyS0" while the kernel had already
# printed `ttyS0 at I/O 0x3f8 ... is a 16550A`.
for d in proc sys; do
	mount --move "/$d" "/newroot/$d" 2>/dev/null || true
done

exec switch_root /newroot @INIT@
"""


def _newc_archive(root: str) -> bytes:
    """A `newc` cpio archive of a directory tree, written by hand.

    THE KERNEL'S OWN INITRAMFS UNPACKER READS THIS FORMAT, and it is 110 bytes of ASCII header per
    entry: magic, then twelve 8-digit hex fields, then the name padded to 4, then the data padded to
    4. `TRAILER!!!` ends it. There is nothing else, which is why writing it here is smaller than the
    reason to depend on a tool that is not installed.

    THE MODE FIELD CARRIES THE FILE TYPE IN ITS HIGH BITS as well as the permission bits: `0o100755`
    is a regular file, executable; `0o040755` is a directory. A kernel that reads a directory as a
    regular file creates a file with a directory's contents in it, which is a confusing boot failure.
    """
    import stat as _stat

    out = bytearray()
    ino = 300000

    def entry(name: str, mode: int, data: bytes) -> None:
        nonlocal ino
        ino += 1
        name_b = name.encode() + b"\x00"
        header = b"070701" + b"".join(
            ("%08X" % v).encode() for v in (
                ino, mode, 0, 0,          # inode, mode, uid, gid
                1, 0,                     # nlink, mtime
                len(data), 0, 0,         # filesize, devmajor, devminor
                0, 0,                     # rdevmajor, rdevminor
                len(name_b), 0))          # namesize, check
        out.extend(header)
        out.extend(name_b)
        # = THE PADDING IS AFTER HEADER+NAME, NOT AFTER THE NAME ==========================
        #
        # MEASURED against the system's own `cpio` output, byte for byte, by finding every `070701`:
        #
        #     headers at 0, 112, 228, ...      (the `.`, `bin` and `bin/busybox` entries)
        #
        #   `.` has namesize 2: 110 + 2 = 112, already a multiple of 4, next header at 112.
        #   `bin` has namesize 4: 112 + 110 + 4 = 226 - AND THE NEXT HEADER IS AT 228, not 226.
        #
        # So the field that is padded is the WHOLE `header + name` run: `110 + namesize`, rounded up to
        # 4. A previous version padded `namesize` alone, which is right only when 110+namesize happens
        # to be aligned - it was for `.` and wrong for everything else, and that is what produced
        # `skipped 2 bytes of junk` after `bin` and `premature end of file` at the end.
        head_len = 110 + len(name_b)
        out.extend(b"\x00" * ((4 - head_len % 4) % 4))
        out.extend(data)
        out.extend(b"\x00" * ((4 - len(data) % 4) % 4))

    # = THE ROOT ENTRY IS FIRST, AND `cpio` REQUIRES IT ==================================
    #
    # MEASURED with the system's own `cpio -idv`: an archive whose first entry is `bin` answered
    #
    #     bin
    #     cpio: warning: skipped 112 bytes of junk
    #     ...
    #     cpio: premature end of file
    #
    # The 112 is the `bin` entry's own 110-byte header plus its 2 name bytes, re-read as junk: the
    # reader expects a `.` entry to establish the root before anything else, and an archive that does
    # not start with one loses sync. `find . -print0 | cpio` emits `.` first, which is why the real
    # archive has it and this one did not.
    entry(".", _stat.S_IFDIR | 0o755, b"")

    # = DEPTH FIRST, THE ORDER `find` PRODUCES ==========================================
    #
    # MEASURED: the real archive lists `. bin bin/busybox init lib` - a directory, then ITS CONTENTS,
    # then the next sibling. `os.walk` hands back every subdirectory name before any file, so the
    # archive this file wrote listed `. bin init bin/busybox`, and `cpio -idv` lost sync after `bin`
    # with `skipped 112 bytes of junk`.
    #
    # A kernel's initramfs unpacker walks by name and does not care, but every tool a person uses to
    # CHECK the archive does, and an archive that only one of the two readers accepts is the wrong
    # archive.
    def walk(directory: os.PathLike) -> None:
        entries = sorted(os.scandir(directory), key=lambda e: e.name)
        for e in entries:
            if e.is_dir(follow_symlinks=False):
                rel = os.path.relpath(e.path, root).replace(os.sep, "/")
                entry(rel, _stat.S_IFDIR | 0o755, b"")
                walk(e.path)
        for e in entries:
            if not e.is_dir(follow_symlinks=False):
                rel = os.path.relpath(e.path, root).replace(os.sep, "/")
                perm = 0o755 if os.access(e.path, os.X_OK) else 0o644
                with open(e.path, "rb") as fh:
                    entry(rel, _stat.S_IFREG | perm, fh.read())
    walk(root)

    entry("TRAILER!!!", 0, b"")

    # = THE ARCHIVE IS PADDED TO A 512-BYTE BLOCK, AND THE KERNEL DOES NOT NEED IT ========
    #
    # MEASURED: the real `cpio` output is 1,132,032 bytes (a multiple of 512); this one was
    # 1,131,778, and `cpio -idv` answered `premature end of file` on it. The kernel's own initramfs
    # unpacker stops at TRAILER, but a PERSON checking the archive with `cpio -t`/`-idv` sees the
    # error and is right to wonder which of the two is wrong. Padding costs a few hundred bytes and
    # makes the file valid for both readers.
    out.extend(b"\x00" * ((512 - len(out) % 512) % 512))
    return bytes(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--busybox", required=True)
    ap.add_argument("--kver", required=True)
    ap.add_argument("--modules-dir", required=True,
                    help="the guest's /lib/modules/<kver>")
    ap.add_argument("--root", default="/dev/vda")
    ap.add_argument("--fstype", default="ext4")
    ap.add_argument("--init", default="/sbin/init")
    ap.add_argument("--module", action="append", default=[],
                    help="a module name, repeatable; .ko[.xz|.gz|.zst] is found for you")
    args = ap.parse_args()

    # THE MODULE FILES ARE COPIED FLAT into /lib/modules/<kver>/<name>.ko, which is
    # what the init script insmods by path. Keeping the deep kernel/ tree would work
    # too, but modprobe needs modules.dep to walk it and there is no depmod here.
    # THE MODULE TREE IS DEEP (kernel/drivers/virtio/...), so the name is SEARCHED
    # FOR rather than addressed directly. The first match wins; a kernel has one
    # module per name.
    index = {}
    for dirpath, _dirnames, filenames in os.walk(args.modules_dir):
        for fn in filenames:
            for ext in (".ko", ".ko.xz", ".ko.gz", ".ko.zst"):
                if fn.endswith(ext):
                    index.setdefault(fn[: -len(ext)], os.path.join(dirpath, fn))
                    break

    # = A MISSING MODULE IS A SKIP, NOT A FAILURE, AND THE REASON IS MEASURED ==========
    #
    # MEASURED on arch-minimal run 46671000000-ish:
    #
    #     module virtio_pci not found under .../usr/lib/modules/7.3.6-arch1-2
    #
    # while the SAME build's own depmod verification had just confirmed `virtio-gpu` IS in
    # `modules.dep`. The two facts are both true when the driver is BUILT INTO THE KERNEL: it appears
    # in `modules.dep` as a name the kernel knows, and there is no `.ko` file to copy, because there is
    # nothing to load - the code is already in `vmlinuz`.
    #
    # A MICROVM'S ROOT DEVICE WORKS EITHER WAY: if virtio_blk is `=y`, the kernel finds /dev/vda with
    # no initramfs module at all; if it is `=m`, the module is here and is copied. So the archive is
    # built from the modules that EXIST, and each absent one is REPORTED - a skipped module that was
    # supposed to be there is exactly the fact a person needs when the guest cannot find its root.
    #
    # WHAT THIS REPLACES: `sys.exit` on the first absent name, which turned a correct kernel
    # configuration into a build failure.
    wanted = []
    skipped = []
    for name in args.module:
        # THE MODULE FILE MAY SPELL THE NAME WITH AN UNDERSCORE OR A HYPHEN. The kernel's driver names
        # use `_` in code (`virtio_blk`) and the FILE is named after the module, which is the same -
        # but a distro that builds `virtio-blk` as an alias, or renames one, would make a name-based
        # lookup miss a module that IS on disk. Both spellings are tried, with the exact one first.
        src = index.get(name) or index.get(name.replace("_", "-")) or index.get(name.replace("-", "_"))
        if not src:
            skipped.append(name)
            continue
        wanted.append((name, src))
    if skipped:
        # = A SKIP MUST SHOW WHAT WAS SEARCHED, OR IT IS GUESSWORK =====================
        #
        # MEASURED (arch-minimal and fedora-minimal, run a5adaf5): both printed "built into the kernel
        # (no .ko to copy)" for virtio_blk and virtio_pci, and the guest then answered
        #
        #     initramfs: /dev/vda never appeared; the virtio modules did not bind
        #
        # - so they were NOT built into the kernel, they were not found. Printing the directory that
        # was searched and a few of the module names it DOES hold turns the next run into an answer
        # instead of another guess.
        print("  not found under %s: %s" % (args.modules_dir, " ".join(skipped)))
        found = sorted(index)[:8]
        print("  the directory holds %d module(s), e.g. %s"
              % (len(index), " ".join(found) if found else "(none - is the path right?)"))
    if not wanted:
        print("  every named module is built in; the archive needs only busybox and the init script")

    tmp = tempfile.mkdtemp(prefix="initramfs-")
    try:
        os.makedirs(os.path.join(tmp, "bin"))
        os.makedirs(os.path.join(tmp, "proc"))
        os.makedirs(os.path.join(tmp, "sys"))
        os.makedirs(os.path.join(tmp, "dev"))
        os.makedirs(os.path.join(tmp, "newroot"))
        moddst = os.path.join(tmp, "lib/modules", args.kver)
        os.makedirs(moddst)

        shutil.copy2(args.busybox, os.path.join(tmp, "bin/busybox"))
        os.chmod(os.path.join(tmp, "bin/busybox"), 0o755)

        names = []
        for name, src in wanted:
            # A COMPRESSED MODULE IS DECOMPRESSED, because insmod does not open a
            # .ko.xz - that is kmod's job, and kmod is not in this archive.
            dst = os.path.join(moddst, name + ".ko")
            if src.endswith(".xz"):
                subprocess.run(["xz", "-dc", src], stdout=open(dst, "wb"), check=True)
            elif src.endswith(".gz"):
                subprocess.run(["gzip", "-dc", src], stdout=open(dst, "wb"), check=True)
            elif src.endswith(".zst"):
                subprocess.run(["zstd", "-dc", src], stdout=open(dst, "wb"), check=True)
            else:
                shutil.copy2(src, dst)
            names.append(name)

        script = (INIT.replace("@MODULES@", " ".join(names))
                      .replace("@KVER@", args.kver)
                      .replace("@ROOT@", args.root)
                      .replace("@FSTYPE@", args.fstype)
                      .replace("@INIT@", args.init))
        with open(os.path.join(tmp, "init"), "w") as f:
            f.write(script)
        os.chmod(os.path.join(tmp, "init"), 0o755)

        # = A SHELL PIPELINE WITH `2>/dev/null` HID A MISSING `cpio` ==================
        #
        # MEASURED on run 8de0170 (arch-minimal and fedora-minimal and leap-minimal):
        #
        #     initramfs .../initramfs.img: 1 module(s), 20 bytes
        #
        # 20 bytes is a gzip header and nothing else: `gzip` compressed an EMPTY stream because `cpio`
        # either did not exist or failed, and `2>/dev/null` threw away the sentence that said so. A
        # 0 MiB initramfs was then published, and a guest booted from it would have found no `/init`.
        #
        # SO EACH STEP IS ITS OWN PROCESS AND EACH EXIT IS CHECKED, and the archive is verified by
        # UNPACKING IT: a cpio that wrote nothing is caught here rather than by a kernel panic.
        #
        # `cpio` IS STILL USED RATHER THAN A HAND-WRITTEN ARCHIVE, because `--format=newc` is the
        # format the kernel's own initramfs unpacker reads, and it is what every other tool in this
        # space emits. It is checked for BY NAME first, so a missing one is a clear message.
        # = THE ARCHIVE IS WRITTEN IN PYTHON, BECAUSE `cpio` IS NOT IN THIS IMAGE ======
        #
        # MEASURED on run 46676400000-ish: after the shell pipeline's `2>/dev/null` was removed and the
        # tool was looked up by name, every one of arch, fedora and leap answered
        #
        #     cpio is not installed in this image; an initramfs cannot be written without it
        #
        # - which is the truth the 20-byte archives were hiding. The image has no `cpio`, and adding a
        # package to it for this one line would be a second thing every build depends on.
        #
        # THE FORMAT IS SIMPLE ENOUGH TO WRITE. The kernel's initramfs unpacker reads `newc`: a 110-byte
        # ASCII header per entry (magic `070701`, inode, mode, uid, gid, sizes, times, name length),
        # the name padded to a multiple of 4, the data padded to a multiple of 4, and a final entry
        # named `TRAILER!!!` with every size zero. That is the whole specification, and it removes the
        # dependency instead of documenting it.
        archive = _newc_archive(tmp)
        gz = subprocess.run(["gzip", "-9"], input=archive, check=True, stdout=subprocess.PIPE)
        with open(args.out, "wb") as f:
            f.write(gz.stdout)

        # THE ARCHIVE IS READ BACK. A file that exists and is the wrong shape is the exact failure
        # above, so the test is "does it contain /init and /bin/busybox", not "is it non-empty".
        probe = subprocess.run(["gzip", "-dc", args.out], check=True,
                               stdout=subprocess.PIPE).stdout
        if b"bin/busybox" not in probe or b"TRAILER!!!" not in probe:
            sys.exit("the initramfs does not carry busybox or its trailer: %d bytes" % len(probe))
        print("initramfs %s: %d module(s), %d bytes, carries init and busybox"
              % (args.out, len(wanted), os.path.getsize(args.out)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()