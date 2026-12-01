#!/usr/bin/env python3
"""netbsd's root filesystem, in Python — the one distribution that is NOT a container image.

= WHY IT IS NOT IN `pkgdistro.py` =====================================================

    Every other microvm unpacks a registry image's filesystem. NetBSD publishes RELEASE SETS -
    `base.tar.xz`, `etc.tar.xz` - and a kernel named `netbsd-MICROVM` beside them. So the first step
    is three downloads from ftp.netbsd.org rather than one image pull, and the "packages" step is
    "unpack the sets".

    THAT ALSO MAKES IT THE ONLY ONE WITH NO PACKAGE MANAGER AT ALL. Nothing is installed: the sets
    ARE a complete userland, and the guest's own `/etc/rc` starts sshd from the etc set. A build that
    tried to `chroot ... pkgin` here would be installing a second copy of what it already has.

= THE FILE NAMES ARE NOT THE PATTERN OF THE OTHERS ====================================

    `netbsd-MICROVM` is the kernel and there is NO INITRAMFS - the kernel mounts the disk directly
    and asks the console for a root device. That is why `console.walk`'s boot step has `-kernel` and
    no `-initrd`, and why this build produces two files rather than three.
"""

from __future__ import annotations

import lzma
import os
import pathlib
import subprocess
import sys
import tarfile
import urllib.request

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image, need_files,
                           to_qcow2)

from guestcfg import configure_guest

VERSION = os.environ.get("NETBSD_VERSION", "11.1")
MIRROR = os.environ.get("NETBSD_MIRROR", "https://ftp.netbsd.org/pub/NetBSD")
PREFIX = "netbsd"


def fetch(url: str, dest: pathlib.Path, *, attempts: int = 3) -> pathlib.Path:
    """Download one file, retrying, and never leave a truncated file under the final name."""
    if dest.exists() and dest.stat().st_size > 0:
        return dest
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
            return dest
        except Exception as e:
            part.unlink(missing_ok=True)
            if attempt == attempts:
                raise BuildError("fetch %s" % dest.name, str(e)) from e
            log("attempt %d/%d failed (%s)" % (attempt, attempts, e))
    raise BuildError("fetch %s" % dest.name, "unreachable")


def build(work: pathlib.Path) -> None:
    work = pathlib.Path(work)
    root = work / "root"
    base = "%s/NetBSD-%s/amd64/binary" % (MIRROR, VERSION)

    # = 1. THE KERNEL, WHICH `.github/netbsd-kernel.py` CROSS-COMPILES ==================
    #
    # THIS USED TO DOWNLOAD `binary/kernel/netbsd-MICROVM.gz` FROM THE RELEASE. It is a real,
    # working kernel and the mirror still carries it - but it is a BINARY this repository cannot
    # reproduce from a pin, and its configuration is only discoverable by booting it.
    #
    # `.github/netbsd-kernel.py` builds the same configuration from SOURCE with `build.sh` and
    # publishes it as `netbsd-MICROVM`; MEASURED in CI run 46706573065:
    #
    #     netbsd-kernel: netbsd-MICROVM: 8 MiB from sys/arch/amd64/compile/MICROVM/netbsd
    #                   netbsd-MICROVM -> sha256:7ff0576be8ed548c...
    #
    # So a kernel that is already here is used and nothing is downloaded; the mirror's copy is the
    # fallback for a checkout that has not built one yet, and the log says which happened.
    _ = None  # (the branch below keeps its own comment)
    kernel = work / "netbsd-MICROVM"
    if not kernel.exists():
        gz = fetch(base + "/kernel/netbsd-MICROVM.gz", work / "netbsd-MICROVM.gz")
        kernel.write_bytes(lzma.decompress(gz.read_bytes()) if gz.suffix == ".xz"
                           else _gunzip(gz))
        gz.unlink(missing_ok=True)

    # 2. THE SETS. base + etc is a complete userland: /sbin/init, /bin/sh, /etc/rc, sshd.
    root.mkdir(parents=True, exist_ok=True)
    for name in ("base", "etc"):
        tar_xz = fetch("%s/sets/%s.tar.xz" % (base, name), work / (name + ".tar.xz"))
        log("unpacking %s" % tar_xz.name)
        with lzma.open(tar_xz) as xz, tarfile.open(fileobj=xz) as tf:
            # `filter="fully_trusted"` BECAUSE THIS IS A RELEASE SET, not a caller's archive: it
            # carries the owners and modes that ARE the system (`/sbin/init` is root:wheel).
            tf.extractall(root, filter="fully_trusted")

    # = 2b. THE GUEST ITSELF: account, password, sudo, sshd, hostname, UTC, DNS =========
    #
    # NETBSD HAD ALL TWELVE FACTS UNDONE. Its `etc` set carries a `sshd` binary and an `rc.conf` that
    # does not start it, a `root` with no password, and no `vmuser` at all - so the guest booted to a
    # login prompt nobody could pass and an sshd that nothing started.
    #
    # A microvm HAS NO SECOND PASS, so this runs on the tree before `mke2fs -d` writes it.
    #
    # `device_nodes` IS REQUIRED FIRST: a chroot needs `/dev/null` and `/dev/zero` before `/bin/sh` can
    # open them, and netbsd's sets do not carry a populated `/dev`.
    device_nodes(root)
    configure_guest(root, family="bsd", distro="netbsd", session="0")

    # 3. THE DISK. NO INITRAMFS - the kernel mounts the disk directly, which is why this artifact
    #    has two files rather than three.
    # = NETBSD'S ext2fs TAKES FOUR INCOMPAT FEATURES, AND `mke2fs -t ext4` SETS MORE ===
    #
    # MEASURED on the first NetBSD guest booted from these sets:
    #
    #     ext2fs: unsupported incompat features: 0x2000<INCOMPAT_CSUM_SEED>
    #     no file system for ld0 (dev 0x1300)
    #     cannot mount root, error = 79
    #
    # NetBSD's ext2fs does not list `metadata_csum_seed` in `EXT2F_INCOMPAT_SUPP`, which is exactly
    # four bits:
    #
    #     EXT2F_INCOMPAT_SUPP = FTYPE | EXTENTS | FLEX_BG | 64BIT
    #
    # so a `mke2fs -t ext4` image - valid everywhere on Linux - is refused WHOLE over one optional
    # checksum seed. The feature set is named instead, and `^` before a name DISABLES a default.
    #
    # = `mke2fs` IS CALLED DIRECTLY, NOT THROUGH `mke2fs_image` ======================
    #
    # `easyvm.rootfs.mke2fs_image` gained a `features` parameter for this, and THE PUBLISHED CLIENT
    # IMAGE DOES NOT HAVE IT YET - MEASURED on run 46711900910:
    #
    #     TypeError: mke2fs_image() got an unexpected keyword argument 'features'
    #
    # The image is rebuilt on its own schedule, and a builder that needs a newer client is a builder
    # that cannot run until it is. The command is one line, so it is written here; the library
    # parameter stays for the next image and for any caller that has it.
    raw = work / "rootfs.raw"
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", str(root), "-b", "4096",
         "-O", "extent,flex_bg,64bit,filetype,^metadata_csum,^metadata_csum_seed,"
               "^has_journal,^huge_file,^dir_nlink,^extra_isize",
         str(raw), "32768M"], step="mke2fs (ext2fs-compatible features)")
    to_qcow2(raw, work / (PREFIX + ".qcow2"))
    raw.unlink(missing_ok=True)

    (work / kernel.name).write_bytes(kernel.read_bytes())
    need_files(work, ["netbsd-MICROVM", "netbsd.qcow2"])


def _gunzip(path: pathlib.Path) -> bytes:
    """`gzip -dc` without a shell: the module is in the standard library."""
    import gzip
    return gzip.decompress(path.read_bytes())


if __name__ == "__main__":
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    try:
        build(out)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: netbsd-MICROVM, netbsd.qcow2")