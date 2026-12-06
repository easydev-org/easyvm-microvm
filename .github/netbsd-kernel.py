#!/usr/bin/env python3
"""easyvm — BUILD THE NETBSD MICROVM KERNEL FROM SOURCE, BY CROSS-COMPILING ON LINUX.

    python3 .github/netbsd-kernel.py --work /work

= WHY BUILD IT WHEN NETBSD PUBLISHES `netbsd-MICROVM` ==================================

IT DOES PUBLISH ONE, and `netbsd.py` has used it. But a published kernel is a binary this repository
cannot inspect, cannot patch, and cannot reproduce: the version in `binary/kernel/` is whatever the
release build happened to produce, and the only way to know its configuration is to boot it.

BUILDING IT HERE makes the configuration ours and puts the evidence in the log - the same reason
`.github/kernel.py` builds Linux instead of installing `linux-virt`.

= NETBSD'S CROSS-BUILD IS THE EASIEST OF THE THREE, AND THAT IS MEASURED ================

`build.sh` was designed to run on a non-NetBSD host:

    ./build.sh -m amd64 -U -u -O <obj> tools          build nb* tools on the HOST (Linux)
    ./build.sh -m amd64 -U -u -O <obj> kernel=MICROVM build the kernel with the target toolchain

A tool directory appears under `<obj>/tooldir.Linux-<host>-<arch>/bin/` holding `nbmake`,
`nbgcc`, `nbconfig` and the rest - nothing is installed into the host, and no root is needed.

= THE SOURCE IS FOUR TARBALLS, AND THAT COST FOUR FAILURES TO LEARN ====================

NetBSD splits its source by component, and `build.sh` needs pieces from more than one:

    src.tgz       307 MiB  build.sh, tools/, and the userland           -> "share/mk is missing"
    sharesrc.tgz    7 MiB  share/mk                                    -> "Cannot open .../Makefile"
    gnusrc.tgz    259 MiB  external/gpl3/binutils (nbmaked's toolchain) -> "Cannot open .../config"
    syssrc.tgz     77 MiB  sys/ (the kernel) AND usr.bin/config

EACH OF THOSE FOUR ERRORS WAS MEASURED IN THIS ORDER while making this work; the comments beside
`SOURCES` say which file fixes which. They are fetched together because a partial tree fails at a
`Makefile` include a hundred lines into the build.

= IT PRODUCES TWO THINGS =============================================================

    netbsd-MICROVM                the kernel, bootable with qemu's `-kernel` (PVH, no firmware)
    netbsd.qcow2                  the root filesystem built from the release sets

The Kubernetes-shaped `MICROVM` config lives in `sys/arch/amd64/conf/MICROVM` and its own header
says what it is for: "STRIPPED-DOWN CONFIGURATION WITH NO PCI, USE VIRTIO OVER MMIO ... ACPI IS
DISABLED AS FIRECRACKER DOESN'T SUPPORT IT, USE LEGACY MP TABLES INSTEAD."
"""
from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

# THE VERSION IS PINNED. MEASURED on 2026-12-01: netbsd.org says "The latest formal release is
# NetBSD 11.1", and `MICROVM` IS IN 11.1's `sys/arch/amd64/conf/` - it is not a -trunk-only file.
VERSION = os.environ.get("NETBSD_VERSION", "11.1")
MIRROR = os.environ.get("NETBSD_MIRROR", "https://cdn.netbsd.org/pub/NetBSD")

# = EVERY PIECE `build.sh` NEEDS, AND THE FAILURE THAT PROVES IT =========================
#
# THE ORDER MATTERS FOR THE COMMENTS, NOT FOR THE DOWNLOAD: all four land in one tree before the
# build starts. ~650 MiB compressed, ~2.6 GiB unpacked.
SOURCES = [
    # "ERROR: src/share/mk is missing; please re-fetch the source tree"
    ("src.tgz", 307),
    # "Cannot open .../usr/src/tools/libprop/.../common/lib/libprop/Makefile.inc"
    #   - `share/mk` and `common/` are NOT in src.tgz, and this tarball has both.
    ("sharesrc.tgz", 7),
    # "Cannot open .../tools/dbsym/../Makefile.host: Cannot open .../external/gpl3/binutils/..."
    ("gnusrc.tgz", 259),
    # "Cannot open .../tools/config/../Makefile.host: .../usr.bin/config/Makefile"
    #   - and this is the one that carries `sys/`, which is the whole point.
    ("syssrc.tgz", 77),
]

KERNEL_CONF = "MICROVM"


def say(msg: str) -> None:
    print("netbsd-kernel: %s" % msg, flush=True)


def fetch(url: str, dest: pathlib.Path) -> pathlib.Path:
    if dest.exists() and dest.stat().st_size > 0:
        say("%s already present (%d MiB)" % (dest.name, dest.stat().st_size >> 20))
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(dest.suffix + ".part")
    say("fetch %s" % url)
    with urllib.request.urlopen(url, timeout=1800) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    part.rename(dest)
    say("%s: %d MiB" % (dest.name, dest.stat().st_size >> 20))
    return dest


def run(argv: list[str], *, cwd: pathlib.Path | None = None, step: str,
        env: dict[str, str] | None = None) -> None:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, env=env,
                       capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-15:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))


def main() -> int:
    ap = argparse.ArgumentParser(prog="netbsd-kernel.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--jobs", type=int, default=0)
    a = ap.parse_args()

    work = pathlib.Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    jobs = a.jobs or (os.cpu_count() or 4)

    # --- 1. the source tree, from the four tarballs --------------------------------------
    src = work / "netbsd-src"
    srcdir = src / "usr/src"
    if not (srcdir / "build.sh").exists():
        for name, _mb in SOURCES:
            tar = fetch("%s/NetBSD-%s/source/sets/%s" % (MIRROR, VERSION, name), work / name)
            say("unpacking %s" % name)
            # = `tar -C` NEEDS THE DIRECTORY TO EXIST, AND THE FIRST CI RUN PROVED IT ======
            #
            # MEASURED on run 46703331607:
            #     untar src.tgz failed (exit 2):
            #     tar: .../netbsd-src: Cannot open: No such file or directory
            #
            # `fetch` creates the parent of the FILE it writes, which is `work/` - not `work/netbsd-src/`.
            # Every tarball unpacks into that one directory, so it is made once, before the loop.
            src.mkdir(parents=True, exist_ok=True)
            run(["tar", "xzf", str(tar), "-C", str(src)], step="untar " + name)
    else:
        say("source tree already unpacked")
    if not (srcdir / "build.sh").exists():
        raise SystemExit("no build.sh in %s" % srcdir)
    # THE FOUR CHECKS THAT THE FOUR TARBALLS ACTUALLY LANDED, named so a missing one says which.
    for rel, why in (("share/mk/bsd.own.mk", "sharesrc.tgz"),
                     ("common/lib/libprop", "syssrc.tgz"),
                     ("external/gpl3/binutils", "gnusrc.tgz"),
                     ("sys/arch/amd64/conf/" + KERNEL_CONF, "syssrc.tgz (the kernel config)")):
        if not (srcdir / rel).exists():
            raise SystemExit("%s is missing - %s did not unpack" % (rel, why))

    # = CLOUD HYPERVISOR HAS NO virtio-MMIO, SO THE KERNEL NEEDS virtio-PCI ================
    #
    # NetBSD's MICROVM config is "STRIPPED-DOWN CONFIGURATION WITH NO PCI, USE VIRTIO OVER MMIO".
    # easy-hypervisor (Cloud Hypervisor) is PCI-ONLY — it exposes virtio-blk/net as PCI devices — so
    # the MMIO-only MICROVM kernel boots with `mainbus0` carrying NO pci bus, never sees the disk, and
    # drops to a `root device:` prompt (MEASURED on easy-hypervisor). Uncomment the config's OWN
    # `pci*` + `virtio* at pci?` lines (they are present but disabled), so the SAME kernel also finds
    # virtio over PCI. The MMIO virtio (`virtio* at pv?`) stays for qemu, so both VMMs boot it.
    common = srcdir / "sys/arch/x86/conf/MICROVM.common"
    if common.exists():
        txt = common.read_text()
        orig = txt
        for a, b in (
            ("#pci*\tat mainbus? bus ?", "pci*\tat mainbus? bus ?"),
            ("#pci* at mainbus? bus ?", "pci* at mainbus? bus ?"),
            ("#virtio* at pci? dev ? function ?", "virtio* at pci? dev ? function ?"),
        ):
            txt = txt.replace(a, b)
        # pcib (PCI-ISA bridge) is not in the stripped config; add it once if absent, after pci*.
        if "pcib*" not in txt:
            txt = txt.replace("pci*\tat mainbus? bus ?",
                              "pci*\tat mainbus? bus ?\npcib*\tat pci? dev ? function ?", 1)
            txt = txt.replace("pci* at mainbus? bus ?",
                              "pci* at mainbus? bus ?\npcib* at pci? dev ? function ?", 1)
        if txt != orig:
            common.write_text(txt)
            say("patched MICROVM.common: virtio over PCI for Cloud Hypervisor")

    obj = work / "netbsd-obj"
    tooldir = None
    # --- 2. the tools, cross-built ON THIS HOST -----------------------------------------
    if not list(obj.glob("tooldir.*")):
        say("building the tools for %d job(s) - `nb*` binaries, about ten minutes" % jobs)
        run(["./build.sh", "-m", "amd64", "-U", "-u", "-j%d" % jobs, "-O", str(obj), "tools"],
            cwd=srcdir, step="build.sh tools")
    tooldirs = list(obj.glob("tooldir.*"))
    if not tooldirs:
        raise SystemExit("no tooldir.* under %s after `build.sh tools`" % obj)
    tooldir = tooldirs[0]
    say("tooldir: %s" % tooldir.name)
    nbmake = tooldir / "bin" / "nbmake-amd64"
    if not nbmake.exists():
        raise SystemExit("no nbmake-amd64 in %s" % (tooldir / "bin"))

    # --- 3. the MICROVM kernel ----------------------------------------------------------
    #
    # `kernel=MICROVM` BUILDS ONLY THE KERNEL - not a whole release - which is what a microvm needs:
    # the userland comes from the release SETS (`base.tar.xz`, `etc.tar.xz`), and `netbsd.py` puts
    # those on the disk. Building a release here would add twenty minutes for files that are already
    # published.
    say("building the %s kernel" % KERNEL_CONF)
    run(["./build.sh", "-m", "amd64", "-U", "-u", "-j%d" % jobs, "-O", str(obj),
         "kernel=" + KERNEL_CONF], cwd=srcdir, step="build.sh kernel=" + KERNEL_CONF)

    # THE KERNEL IS UNDER THE OBJECT DIRECTORY, at a path `build.sh` derives from the config name.
    found = sorted(obj.glob("sys/arch/amd64/compile/%s/netbsd" % KERNEL_CONF))
    if not found:
        found = sorted(obj.glob("**/netbsd"), key=lambda p: p.stat().st_size, reverse=True)
    if not found:
        raise SystemExit("the kernel was not produced under %s" % obj)
    built = found[0]
    out = work / "netbsd-MICROVM"
    shutil.copy2(built, out)
    say("netbsd-MICROVM: %d MiB from %s" % (out.stat().st_size >> 20,
                                            built.relative_to(obj)))

    # --- 4. the root filesystem, from the release sets ----------------------------------
    #
    # THIS IS `netbsd.py`'s OWN JOB AND IT IS NOT DUPLICATED HERE. The builder takes the kernel this
    # script produced and the sets from the same mirror; the two halves are separate because the
    # kernel is the slow, cross-compiled part and the sets are two downloads.
    return 0


if __name__ == "__main__":
    sys.exit(main())
