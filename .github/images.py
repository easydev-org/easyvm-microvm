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
    # ---- almalinux: cloud + default, 8/9/10 -----------------------------------------
    "almalinux/8/cloud":      ("8",   "cloud",   True, "20261130_23:08", "RHEL 8 clone"),
    "almalinux/8/default":    ("8",   "default", True, "20261130_23:08", ""),
    "almalinux/9/cloud":      ("9",   "cloud",   True, "20261130_23:08", "RHEL 9 clone"),
    "almalinux/9/default":    ("9",   "default", True, "20261130_23:08", ""),
    "almalinux/10/cloud":     ("10",  "cloud",   True, "20261130_23:08", ""),
    "almalinux/10/default":   ("10",  "default", True, "20261130_23:08", ""),
    # ---- alpine: cloud / default / tinycloud ---------------------------------------
    "alpine/3.24/cloud":      ("3.24", "cloud",     True, "20261201_13:00", ""),
    "alpine/3.24/default":    ("3.24", "default",   True, "20261201_13:00", "BUILT"),
    "alpine/3.24/tinycloud":  ("3.24", "tinycloud", True, "20261201_13:00", "minimal"),
    # ---- alt: Sisyphus=rolling, p11=stable -----------------------------------------
    "alt/Sisyphus/default":   ("Sisyphus", "default", True, "20261201_01:17", "rolling"),
    "alt/p11/default":        ("p11",      "default", True, "20261201_01:39", ""),
    # ---- archlinux: cloud + default ------------------------------------------------
    "archlinux/current/cloud":   ("current", "cloud",   True, "20261118_04:18", ""),
    "archlinux/current/default": ("current", "default", True, "20261118_04:18", "BUILT"),
    # ---- cachyos: cloud + default --------------------------------------------------
    "cachyos/current/cloud":   ("current", "cloud",   True, "20261126_22:56", "Arch-based"),
    "cachyos/current/default": ("current", "default", True, "20261126_22:56", ""),
    # ---- centos: 9/10-Stream -------------------------------------------------------
    "centos/9-Stream/cloud":   ("9-Stream",  "cloud",   True, "20261117_07:36", ""),
    "centos/9-Stream/default": ("9-Stream",  "default", True, "20261117_07:36", ""),
    "centos/10-Stream/cloud":  ("10-Stream", "cloud",   True, "20261117_07:36", ""),
    "centos/10-Stream/default":("10-Stream", "default", True, "20261117_07:36", ""),
    # ---- debian: bookworm / forky / trixie, cloud + default ------------------------
    "debian/bookworm/cloud":   ("bookworm", "cloud",   True, "20261201_05:24", "stable-1"),
    "debian/bookworm/default": ("bookworm", "default", True, "20261201_05:24", ""),
    "debian/trixie/cloud":     ("trixie",   "cloud",   True, "20261201_05:24", "stable"),
    "debian/trixie/default":   ("trixie",   "default", True, "20261201_05:24", ""),
    "debian/forky/cloud":      ("forky",    "cloud",   True, "20261201_05:24", "testing"),
    "debian/forky/default":    ("forky",    "default", True, "20261201_05:24", ""),
    # ---- fedora: 43/44/45, cloud + default -----------------------------------------
    "fedora/43/cloud":   ("43", "cloud",   True, "20261130_20:33", ""),
    "fedora/43/default": ("43", "default", True, "20261130_20:33", ""),
    "fedora/44/cloud":   ("44", "cloud",   True, "20261130_20:33", ""),
    "fedora/44/default": ("44", "default", True, "20261130_20:33", ""),
    "fedora/45/cloud":   ("45", "cloud",   True, "20261130_20:33", ""),
    "fedora/45/default": ("45", "default", True, "20261130_20:33", ""),
    # ---- freebsd: 14.5/15.0/15.1, cloud+ufs / cloud+zfs / default+ufs / default+zfs
    "freebsd/14.5/cloud+ufs":   ("14.5", "cloud+ufs",   True, "20261201_10:35", "PVH"),
    "freebsd/14.5/cloud+zfs":   ("14.5", "cloud+zfs",   True, "20261201_10:35", "PVH"),
    "freebsd/14.5/default+ufs": ("14.5", "default+ufs", True, "20261201_10:38", "PVH"),
    "freebsd/14.5/default+zfs": ("14.5", "default+zfs", True, "20261201_10:35", "PVH"),
    "freebsd/15.0/cloud+ufs":   ("15.0", "cloud+ufs",   True, "20261109_10:35", ""),
    "freebsd/15.0/cloud+zfs":   ("15.0", "cloud+zfs",   True, "20261109_10:35", ""),
    "freebsd/15.0/default+ufs": ("15.0", "default+ufs", True, "20261109_10:35", ""),
    "freebsd/15.0/default+zfs": ("15.0", "default+zfs", True, "20261109_10:35", ""),
    "freebsd/15.1/cloud+ufs":   ("15.1", "cloud+ufs",   True, "20261201_10:35", ""),
    "freebsd/15.1/cloud+zfs":   ("15.1", "cloud+zfs",   True, "20261201_10:35", ""),
    "freebsd/15.1/default+ufs": ("15.1", "default+ufs", True, "20261201_10:35", "BUILT"),
    "freebsd/15.1/default+zfs": ("15.1", "default+zfs", True, "20261201_10:35", ""),
    # ---- gentoo: openrc / systemd --------------------------------------------------
    "gentoo/current/openrc":  ("current", "openrc",  True, "20261201_16:07", "rolling"),
    "gentoo/current/systemd": ("current", "systemd", True, "20261201_16:07", ""),
    # ---- netbsd --------------------------------------------------------------------
    "netbsd/11.0/default": ("11.0", "default", True, "20261109_04:27", "MICROVM kernel"),
    "netbsd/11.1/default": ("11.1", "default", True, "20261201_04:27", "BUILT"),
    # ---- nixos ---------------------------------------------------------------------
    "nixos/26.05/default":    ("26.05",    "default", True, "20261201_01:08", ""),
    "nixos/26.11/default":    ("26.11",    "default", True, "20261201_01:09", "BUILT"),
    "nixos/unstable/default": ("unstable", "default", True, "20261201_01:09", "rolling"),
    # ---- openeuler -----------------------------------------------------------------
    "openeuler/24.03/cloud":   ("24.03", "cloud",   True, "20261201_15:48", ""),
    "openeuler/24.03/default": ("24.03", "default", True, "20261201_15:48", ""),
    # ---- opensuse ------------------------------------------------------------------
    "opensuse/16.0/cloud":           ("16.0",       "cloud",       True, "20261201_04:20", ""),
    "opensuse/16.0/default":         ("16.0",       "default",     True, "20261201_04:20", ""),
    "opensuse/16.1/cloud":           ("16.1",       "cloud",       True, "20261201_04:20", ""),
    "opensuse/16.1/default":         ("16.1",       "default",     True, "20261201_04:20", ""),
    "opensuse/tumbleweed/cloud":     ("tumbleweed", "cloud",       True, "20261201_04:20", "rolling"),
    "opensuse/tumbleweed/default":   ("tumbleweed", "default",     True, "20261201_04:20", ""),
    "opensuse/tumbleweed/desktop-kde":("tumbleweed","desktop-kde", True, "20261201_04:20", "VM only, no container"),
    # ---- openwrt -------------------------------------------------------------------
    "openwrt/25.12/default":    ("25.12",    "default", True, "20261201_11:57", "router"),
    "openwrt/snapshot/default": ("snapshot", "default", True, "20261201_11:57", "rolling"),
    # ---- oracle --------------------------------------------------------------------
    "oracle/8/cloud":    ("8",  "cloud",   False, "20261201_09:32", "container only"),
    "oracle/8/default":  ("8",  "default", False, "20261201_08:40", "container only"),
    "oracle/9/cloud":    ("9",  "cloud",   False, "20261201_07:49", "container only"),
    "oracle/9/default":  ("9",  "default", False, "20261201_07:49", "container only"),
    "oracle/10/cloud":   ("10", "cloud",   False, "20261201_07:48", "container only"),
    "oracle/10/default": ("10", "default", False, "20261201_07:46", "container only"),
    # ---- rockylinux ----------------------------------------------------------------
    "rockylinux/8/cloud":    ("8",  "cloud",   True, "20261201_02:06", ""),
    "rockylinux/8/default":  ("8",  "default", True, "20261201_02:06", ""),
    "rockylinux/9/cloud":    ("9",  "cloud",   True, "20261201_02:06", ""),
    "rockylinux/9/default":  ("9",  "default", True, "20261201_02:06", ""),
    "rockylinux/10/cloud":   ("10", "cloud",   True, "20261201_02:06", ""),
    "rockylinux/10/default": ("10", "default", True, "20261201_02:06", ""),
    # ---- ubuntu: jammy / noble / resolute / stonking, cloud + default + desktop ----
    "ubuntu/jammy/cloud":     ("jammy",    "cloud",   True, "20261201_07:42", "22.04"),
    "ubuntu/jammy/default":   ("jammy",    "default", True, "20261201_07:42", ""),
    "ubuntu/jammy/desktop":   ("jammy",    "desktop", True, "20261201_07:42", "VM only"),
    "ubuntu/noble/cloud":     ("noble",    "cloud",   True, "20261201_07:42", "24.04"),
    "ubuntu/noble/default":   ("noble",    "default", True, "20261201_07:42", ""),
    "ubuntu/noble/desktop":   ("noble",    "desktop", True, "20261201_07:42", "VM only"),
    "ubuntu/resolute/cloud":  ("resolute", "cloud",   True, "20261201_07:42", "26.04"),
    "ubuntu/resolute/default":("resolute", "default", True, "20261201_07:42", ""),
    "ubuntu/resolute/desktop":("resolute", "desktop", True, "20261201_07:42", "VM only"),
    "ubuntu/stonking/cloud":  ("stonking", "cloud",   True, "20261201_07:42", "26.10"),
    "ubuntu/stonking/default":("stonking", "default", True, "20261201_07:42", "BUILT"),
    "ubuntu/stonking/desktop":("stonking", "desktop", True, "20261201_07:42", "VM only"),
    # ---- container-only distributions ----------------------------------------------
    "amazonlinux/2023/default": ("2023",    "default", False, "20261201_05:09", "container only"),
    "busybox/1.38.0/default":   ("1.38.0",  "default", False, "20261201_06:00", "container only"),
    "devuan/daedalus/cloud":    ("daedalus", "cloud",  False, "20261201_11:50", "container only"),
    "devuan/daedalus/default":  ("daedalus", "default",False, "20261201_11:50", "container only"),
    "devuan/excalibur/default": ("excalibur","default",False, "20261201_11:50", "testing"),
    "kali/current/cloud":       ("current", "cloud",   False, "20261201_17:14", "container only"),
    "kali/current/default":     ("current", "default", False, "20261201_17:14", "container only"),
    "mint/zena/cloud":          ("zena",    "cloud",   False, "20261201_08:51", "container only"),
    "mint/zena/default":        ("zena",    "default", False, "20261201_08:51", "container only"),
    "plamo/8.x/default":        ("8.x",     "default", False, "20261201_01:33", "container only"),
    "plamo/9.x/default":        ("9.x",     "default", False, "20261201_01:33", "container only"),
    "slackware/15.0/default":   ("15.0",    "default", False, "20261130_23:08", "container only"),
    "slackware/current/default":("current", "default", False, "20261130_23:08", "rolling"),
    "voidlinux/current/default":("current", "default", False, "20261201_17:10", "container only"),
    "voidlinux/current/musl":   ("current", "musl",    False, "20261201_17:10", "musl libc"),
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
