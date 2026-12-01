#!/usr/bin/env python3
"""THE IMAGE CATALOGUE: every distribution this repository can build a microvm from, ONE ROW EACH.

= WHERE THE DATA COMES FROM ===========================================================

`https://images.linuxcontainers.org/` publishes its whole catalogue as a table, and the columns that
matter here are:

    Distribution  Release  Architecture  Variant  Build date  LXC(priv) LXC(unpriv) Incus(container) Incus(VM)

= THE COLUMN THIS FILE EXISTS FOR IS THE LAST ONE =====================================

`Incus (VM) = YES` MEANS THE IMAGE SHIPS A BOOTABLE KERNEL. That is not a detail - it is the whole
question a microvm asks. A container image is a root filesystem that borrows the HOST's kernel; a VM
image has its own. For a microvm, both are usable, but for different reasons:

    VM=YES   the image can boot by itself; the kernel is either inside it or published beside it
    VM=NO    CONTAINER ONLY. There is no kernel in it at all, so a microvm built from it MUST be
             given one - which is exactly what `.github/kernel.py` builds and what
             `microvm-bzImage` is for.

SO VM=NO IS NOT A DISQUALIFICATION HERE. It is a statement about what the build has to supply.
`easyvm` supplies one microvm kernel for all of them.

= THE VERSION IS THE NEWEST RELEASE, NOT THE NEWEST BRANCH ============================

A rolling branch (`archlinux/current`, `gentoo/current`, `nixos/unstable`, `opensuse/tumbleweed`,
`slackware/current`, `alt/Sisyphus`) has no version NUMBER to compare, so it is kept as `current`.
Where a distribution publishes both a stable release and a newer testing one (`debian/trixie` vs
`forky`, `devuan/daedalus` vs `excalibur`), THE STABLE ONE IS KEPT: a microvm that must pass three
times cannot be built on a testing tree's package set.

MEASURED on 2026-12-01. The table is a snapshot: `build date` moves daily for a rolling branch and
`Release` changes when a distribution cuts a version. What does NOT change is the shape - one row per
distribution, newest amd64, with whether it can boot.
"""
from __future__ import annotations

# = THE TABLE ========================================================================
#
# `distro`: (release, variant, incus_vm, build_date, note)
#
# `variant` is the Incus variant name: `default` is the plain root filesystem, `cloud` is the same
# plus cloud-init, `tinycloud` the minimal one. `default` is what a microvm wants - cloud-init is a
# first-boot agent for a cloud platform, and this repository configures its own guests.
CATALOGUE: dict[str, tuple[str, str, bool, str, str]] = {
    # = TWO PER DISTRIBUTION: THE NEWEST STABLE AND THE ROLLING ONE ======================
    #
    # A CATALOGUE IS NOT A MUSEUM. Every older release an image site keeps is a row nobody builds,
    # and the cost is not disk - it is that "which version" stops having an answer. So each
    # distribution keeps THE NEWEST STABLE and, where it publishes one, THE ROLLING BRANCH. Older
    # releases are one line away if a leg ever needs to pin one.
    #
    # EVERY VARIANT IS KEPT, because a variant is a DIFFERENT IMAGE, not a different version:
    # `cloud` carries cloud-init, `tinycloud` is minimal, `desktop` has a session, and freebsd's
    # `+ufs`/`+zfs` are different filesystems - each is a build this repository could make.
    #
    # ---- almalinux: 10 is newest; no rolling branch -------------------------------
    "almalinux/10/cloud":     ("10", "cloud",   True, "20261130_23:08", ""),
    "almalinux/10/default":   ("10", "default", True, "20261130_23:08", ""),
    # ---- alpine: 3.24 stable, edge rolling ----------------------------------------
    "alpine/3.24/cloud":      ("3.24", "cloud",     True, "20261201_13:00", "stable"),
    "alpine/3.24/default":    ("3.24", "default",   True, "20261201_13:00", "BUILT"),
    "alpine/3.24/tinycloud":  ("3.24", "tinycloud", True, "20261201_13:00", "minimal"),
    "alpine/edge/cloud":      ("edge", "cloud",     True, "20261201_13:00", "rolling"),
    "alpine/edge/default":    ("edge", "default",   True, "20261201_13:00", ""),
    "alpine/edge/tinycloud":  ("edge", "tinycloud", True, "20261201_13:00", ""),
    # ---- alt: p11 stable, Sisyphus rolling ----------------------------------------
    "alt/p11/default":        ("p11",      "default", True, "20261201_01:39", "stable"),
    "alt/Sisyphus/default":   ("Sisyphus", "default", True, "20261201_01:17", "rolling"),
    # ---- archlinux: rolling only, so one branch -----------------------------------
    "archlinux/current/cloud":   ("current", "cloud",   True, "20261118_04:18", "rolling"),
    "archlinux/current/default": ("current", "default", True, "20261118_04:18", "BUILT"),
    # ---- cachyos: rolling only ----------------------------------------------------
    "cachyos/current/cloud":   ("current", "cloud",   True, "20261126_22:56", "Arch-based"),
    "cachyos/current/default": ("current", "default", True, "20261126_22:56", ""),
    # ---- centos: 10-Stream is both the newest and the rolling form -----------------
    "centos/10-Stream/cloud":   ("10-Stream", "cloud",   True, "20261117_07:36", ""),
    "centos/10-Stream/default": ("10-Stream", "default", True, "20261117_07:36", ""),
    # ---- debian: trixie stable, forky testing -------------------------------------
    "debian/trixie/cloud":     ("trixie", "cloud",   True, "20261201_05:24", "stable"),
    "debian/trixie/default":   ("trixie", "default", True, "20261201_05:24", ""),
    "debian/forky/cloud":      ("forky",  "cloud",   True, "20261201_05:24", "testing"),
    "debian/forky/default":    ("forky",  "default", True, "20261201_05:24", ""),
    # ---- devuan: daedalus stable, excalibur testing -------------------------------
    "devuan/daedalus/cloud":    ("daedalus",  "cloud",   False, "20261201_11:50", "container only"),
    "devuan/daedalus/default":  ("daedalus",  "default", False, "20261201_11:50", ""),
    "devuan/excalibur/default": ("excalibur", "default", False, "20261201_11:50", "testing"),
    # ---- fedora: 45 is newest; rawhide is not published here ----------------------
    "fedora/45/cloud":   ("45", "cloud",   True, "20261130_20:33", ""),
    "fedora/45/default": ("45", "default", True, "20261130_20:33", ""),
    # ---- freebsd: 15.1 stable; +ufs and +zfs are different filesystems ------------
    "freebsd/15.1/cloud+ufs":   ("15.1", "cloud+ufs",   True, "20261201_10:35", "PVH"),
    "freebsd/15.1/cloud+zfs":   ("15.1", "cloud+zfs",   True, "20261201_10:35", "PVH"),
    "freebsd/15.1/default+ufs": ("15.1", "default+ufs", True, "20261201_10:35", "BUILT"),
    "freebsd/15.1/default+zfs": ("15.1", "default+zfs", True, "20261201_10:35", ""),
    # ---- gentoo: rolling, two init systems ---------------------------------------
    "gentoo/current/openrc":  ("current", "openrc",  True, "20261201_16:07", "rolling"),
    "gentoo/current/systemd": ("current", "systemd", True, "20261201_16:07", ""),
    # ---- netbsd: 11.1 ------------------------------------------------------------
    "netbsd/11.1/default": ("11.1", "default", True, "20261201_04:27", "MICROVM kernel, BUILT"),
    # ---- nixos: 26.11 stable, unstable rolling -----------------------------------
    "nixos/26.11/default":    ("26.11",    "default", True, "20261201_01:09", "stable, BUILT"),
    "nixos/unstable/default": ("unstable", "default", True, "20261201_01:09", "rolling"),
    # ---- openeuler ---------------------------------------------------------------
    "openeuler/24.03/cloud":   ("24.03", "cloud",   True, "20261201_15:48", ""),
    "openeuler/24.03/default": ("24.03", "default", True, "20261201_15:48", ""),
    # ---- opensuse: 16.1 stable, tumbleweed rolling --------------------------------
    "opensuse/16.1/cloud":            ("16.1",       "cloud",       True, "20261201_04:20", "stable"),
    "opensuse/16.1/default":          ("16.1",       "default",     True, "20261201_04:20", ""),
    "opensuse/tumbleweed/cloud":      ("tumbleweed", "cloud",       True, "20261201_04:20", "rolling"),
    "opensuse/tumbleweed/default":    ("tumbleweed", "default",     True, "20261201_04:20", ""),
    "opensuse/tumbleweed/desktop-kde":("tumbleweed", "desktop-kde", True, "20261201_04:20", "VM only"),
    # ---- openwrt: 25.12 stable, snapshot rolling ----------------------------------
    "openwrt/25.12/default":    ("25.12",    "default", True, "20261201_11:57", "stable, router"),
    "openwrt/snapshot/default": ("snapshot", "default", True, "20261201_11:57", "rolling"),
    # ---- oracle: 10 is newest; container only ------------------------------------
    "oracle/10/cloud":   ("10", "cloud",   False, "20261201_07:48", "container only"),
    "oracle/10/default": ("10", "default", False, "20261201_07:46", ""),
    # ---- plamo -------------------------------------------------------------------
    "plamo/9.x/default": ("9.x", "default", False, "20261201_01:33", "container only"),
    # ---- rockylinux: 10 is newest ------------------------------------------------
    "rockylinux/10/cloud":   ("10", "cloud",   True, "20261201_02:06", ""),
    "rockylinux/10/default": ("10", "default", True, "20261201_02:06", ""),
    # ---- slackware: 15.0 stable, current rolling ---------------------------------
    "slackware/15.0/default":    ("15.0",    "default", False, "20261130_23:08", "container only"),
    "slackware/current/default": ("current", "default", False, "20261130_23:08", "rolling"),
    # ---- ubuntu: 26.10 newest stable, resolute 26.04 is the LTS -------------------
    "ubuntu/stonking/cloud":   ("stonking", "cloud",   True, "20261201_07:42", "26.10 stable"),
    "ubuntu/stonking/default": ("stonking", "default", True, "20261201_07:42", "BUILT"),
    "ubuntu/stonking/desktop": ("stonking", "desktop", True, "20261201_07:42", "VM only"),
    "ubuntu/resolute/cloud":   ("resolute", "cloud",   True, "20261201_07:42", "26.04 LTS"),
    "ubuntu/resolute/default": ("resolute", "default", True, "20261201_07:42", ""),
    "ubuntu/resolute/desktop": ("resolute", "desktop", True, "20261201_07:42", "VM only"),
    # ---- voidlinux: rolling, glibc and musl --------------------------------------
    "voidlinux/current/default": ("current", "default", False, "20261201_17:10", "container only"),
    "voidlinux/current/musl":    ("current", "musl",    False, "20261201_17:10", "musl libc"),
    # ---- container-only, one image each -----------------------------------------
    "amazonlinux/2023/default": ("2023",   "default", False, "20261201_05:09", "container only"),
    "busybox/1.38.0/default":   ("1.38.0", "default", False, "20261201_06:00", "container only"),
    "kali/current/cloud":       ("current", "cloud",  False, "20261201_17:14", "rolling, container only"),
    "kali/current/default":     ("current", "default",False, "20261201_17:14", ""),
    "mint/zena/cloud":          ("zena",    "cloud",  False, "20261201_08:51", "container only"),
    "mint/zena/default":        ("zena",    "default",False, "20261201_08:51", ""),
}

# = THE FIVE THIS REPOSITORY BUILDS, AND WHY THE OTHER ROWS ARE STILL HERE ==============
#
# THE CATALOGUE IS NOT THE MATRIX. A row says an image EXISTS and whether it can boot; the five below
# are the ones that also have a builder, a workflow and a guest configuration. Adding a sixth is a
# builder and a `MINIMAL_FILES` entry - the image data is already here.
BUILT = ["alpine", "archlinux", "nixos", "ubuntu", "netbsd"]

# AND THESE TWO ARE THE NON-LINUX ONES, WHERE THE ROOT FILESYSTEM IS NOT AN INCUS ROOTFS AT ALL:
# FreeBSD and NetBSD publish DISKS (`disk.qcow2`), so their tree comes from the distribution's own
# release sets and their kernel is cross-compiled here. NetBSD's row is above for the record; FreeBSD
# is a builder away.


def describe(name: str) -> str:
    """One line for one image: what it is, and whether a build must supply a kernel."""
    if name not in CATALOGUE:
        return "%s: not in the catalogue" % name
    release, variant, vm, built, note = CATALOGUE[name]
    kernel = "boots by itself" if vm else "HAS NO KERNEL - the microvm build supplies one"
    return "%s %s (%s, built %s): %s%s" % (
        name, release, variant, built, kernel, ("; " + note) if note else "")


if __name__ == "__main__":
    print("%-32s %-12s %-12s %-4s %s" % ("IMAGE", "RELEASE", "VARIANT", "VM", "NOTE"))
    for name in sorted(CATALOGUE):
        release, variant, vm, _built, note = CATALOGUE[name]
        print("%-32s %-12s %-12s %-4s %s" % (name, release, variant,
                                             "yes" if vm else "NO", note))
    print("\n%d image(s); %d have a kernel of their own; %d container-only"
          % (len(CATALOGUE), sum(1 for v in CATALOGUE.values() if v[2]),
             sum(1 for v in CATALOGUE.values() if not v[2])))
