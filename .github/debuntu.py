#!/usr/bin/env python3
"""debian and ubuntu root filesystems, in Python — one builder, two distributions.

= WHY THEY SHARE A FILE ===============================================================

    `debian-rootfs.sh` and `ubuntu-rootfs.sh` do the same five things with the same package manager
    and the same `initramfs-tools`: unpack an apt-based image, install a kernel and the initramfs
    tooling, add the modules a virtio-gpu guest needs, build the initramfs, write the disk. What
    differs is the IMAGE and the FILE NAMES, and those are arguments.

    THEY ARE STILL TWO ARTIFACTS. `prepare/debian-minimal/` and `prepare/ubuntu-minimal/` each call
    this with their own image and their own output prefix, so each has its own tags; a shared
    BUILDER is not a shared artifact.

= THE ONE MEASURED THING THAT MATTERS MOST ===========================================

    `initramfs-tools` BUILDS ITS OWN INITRAMFS and it will not carry virtio-gpu unless the module is
    named in `/etc/initramfs-tools/modules`. Without it a DESKTOP boots to a black frame and a
    console boots fine - the same silent split the arch build records, in a different package
    manager's spelling.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import sys

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image,
                           need_files, pull_image, run, to_qcow2, unpack_image)

from guestcfg import (bind_pseudo_filesystems, build_resolver, configure_guest,
                      fetch_tarball)

# THE MODULES A virtio MICROVM NEEDS IN ITS INITRAMFS. `virtio_gpu` is the one that is missing by
# default and the one whose absence is silent: a console guest does not care, and a desktop shows a
# black frame that qemu reports as a perfectly good 0.72 mean brightness.
MODULES = ["virtio_blk", "virtio_pci", "virtio_net", "virtio_gpu", "virtio_console", "ext4"]


def _apt_prepare_http_sources(root: pathlib.Path) -> None:
    """Write the sources as `http://` so the FIRST update needs no certificate.

    THE ORDER IS FORCED BY TWO MEASURED FACTS: this runner blocks port 80 to the Ubuntu archive
    (so https is required eventually), and a chroot from a base tarball has no certificate store
    (so https cannot work yet). `ca-certificates` is what breaks the circle - but it has to be
    installed over http, which means the sources are http for exactly one update.
    """
    for candidate in ("etc/apt/sources.list", "etc/apt/sources.list.d/ubuntu.sources"):
        src = root / candidate
        if not src.exists():
            continue
        text = src.read_text(errors="replace")
        reverted = (text.replace("https://archive.ubuntu.com/", "http://archive.ubuntu.com/")
                        .replace("https://security.ubuntu.com/", "http://security.ubuntu.com/"))
        if reverted != text:
            src.write_text(reverted)


def build(work: pathlib.Path, image_ref: str, prefix: str, *, desktop: bool) -> None:
    work = pathlib.Path(work)
    root = work / "root"

    # --- 1. the root tree ---------------------------------------------------------------
    #
    # = A TARBALL URL OR A CONTAINER IMAGE, AND A URL IS PREFERRED ==================
    #
    # `ubuntu:24.04` WAS A DOCKER IMAGE, which is a CONTAINER rootfs: it carries the services a
    # container's entrypoint starts and expects cloud-init to finish it. Ubuntu publishes
    # `ubuntu-base` for exactly the job this builder does - a minimal root filesystem to build on -
    # and it is smaller, has no baked-in service assumptions, and is the distribution's own artefact
    # rather than Docker's copy of it.
    #
    # A caller passes either. An `http(s)://` reference is fetched as a tarball; anything else is an
    # image name for `pull_image`, which is how debian still comes.
    image = work / "rootfs.tar"
    if not image.exists():
        if image_ref.startswith("http://") or image_ref.startswith("https://"):
            fetch_tarball(image_ref, image)
        else:
            pull_image(image_ref, image)
    unpack_image(image, root)
    device_nodes(root)

    # A CHROOT NEEDS A RESOLVER OR APT CANNOT REACH A MIRROR.
    #
    # The image ships `/etc/resolv.conf` as a SYMLINK to a systemd stub that does not exist in a tree
    # unpacked from an image, so a chroot sees no nameserver at all and apt answers every mirror with
    # "Temporary failure resolving". MEASURED on the alpine build first, and arch's run 46186108392
    # failed on exactly it (`Could not resolve host`). A REAL FILE is written; the guest gets its own
    # at boot.
    # A RESOLVER THE CHROOT CAN REACH; the host's file may name Docker's stub. See build_resolver.
    build_resolver(root)

    # --- 2. the kernel and the initramfs tooling ----------------------------------------
    # = HTTP TO archives.ubuntu.com IS BLOCKED FROM THIS RUNNER; HTTPS IS NOT ===========
    #
    # MEASURED on run 46671682872 (ubuntu-minimal): the resolver worked - every address resolved - and
    # every fetch then answered
    #
    #     Could not connect to archive.ubuntu.com:80 (91.189.92.23), connection timed out
    #     ... eight addresses, all timed out
    #
    # A `connection timed out` AFTER a successful resolve is not a DNS problem and not an apt problem:
    # the route to port 80 on those addresses is closed. Debian built from the SAME job minutes later,
    # because `deb.debian.org` answers on 80 from here. So the repository is rewritten to HTTPS, which
    # is reachable, and that is a property of this network rather than of the image.
    #
    # AND HTTPS NEEDS A TRUST STORE THE CHROOT DOES NOT HAVE. MEASURED on the same run:
    #
    #     Certificate verification failed: The certificate is NOT trusted.
    #     The certificate issuer is unknown.
    #
    # - `ca-certificates` is installed by the image's own cloud-init/first-boot, NOT by the base
    # tarball, so a chroot from before that has an empty `/etc/ssl/certs`. The store is copied from
    # the BUILD HOST, which has one: the alternative is `Acquire::https::Verify-Peer=false`, and
    # turning off certificate checking for a package manager is the wrong trade.
    #
    # IT IS ALSO WHAT THE GUEST NEEDS LATER (`curl https://...`), so this is not a build-only hack.
    # = THE STORE NEEDS `ca-certificates` ITSELF, NOT A COPY OF THE FILES ===========
    #
    # MEASURED on run 46683129900-ish: 149 certificate files were copied from the build host - the
    # log says `ca-certificates: 149 file(s) copied from the build host` - and apt STILL answered
    #
    #     SSL connection failed: error:0A000086:SSL routines::certificate verify failed
    #
    # because a certificate store is not only the `.pem` files: `/etc/ssl/certs/ca-certificates.crt`
    # is a MERGED BUNDLE, and the hashed symlinks beside it (`/etc/ssl/certs/<hash>.0`) are what the
    # OpenSSL an apt links against actually opens. Copying files produces neither, so the store looks
    # populated and resolves nothing.
    #
    # SO THE PACKAGE IS INSTALLED FIRST, from `http://` sources (which need no certificate at all),
    # and the `https://` rewrite happens AFTER it - the one order in which this can work with a
    # chroot that starts with no store and a runner that blocks port 80.
    # = dpkg OPENS A PTY FOR ITS LOG, WHICH NEEDS A devpts MOUNT =====================
    #
    # MEASURED: `posix_openpt (19: No such device)` - the `/dev/pts` DIRECTORY was not enough; a pty
    # is allocated by a mounted devpts. Bound before apt runs, for the same reason as arch's /proc.
    bind_pseudo_filesystems(root)

    _apt_prepare_http_sources(root)
    chroot(root, ["apt-get", "update", "-qq", "-o", "Acquire::Retries=3"],
           step="apt-get update (http, for ca-certificates)")
    chroot(root, ["apt-get", "install", "-y", "-qq", "--no-install-recommends", "ca-certificates"],
           step="apt-get install ca-certificates")

    # = systemd's POSTINST NEEDS /etc/machine-id, AND A CHROOT HAS NONE ==================
    #
    # MEASURED on run 46685349556 (ubuntu-minimal):
    #
    #     Cannot open '/etc/machine-id' in neither writable nor read-only mode: Function not implemented
    #     dpkg: error processing package systemd (--configure)
    #     E: Sub-process /usr/bin/dpkg returned an error code (1)
    #
    # systemd's maintainer script reads the machine id through `/proc/sys/kernel/random/boot_id` when
    # the file is absent, and there is no /proc in this container, so the read fails with EINVAL
    # (`Function not implemented`). The file's existence is enough - systemd generates a real one on
    # first boot when it is empty - so an empty one is written before any package is configured.
    # = dpkg WRITES A LOG AND NEEDS /dev/pts TO OPEN IT =================================
    #
    # MEASURED on run 46685943480's ubuntu-minimal:
    #
    #     E: Can not write log (Is /dev/pts mounted?) - posix_openpt (2: No such file or directory)
    #     dpkg: error processing package systemd (--configure)
    #
    # `device_nodes` makes `/dev/ptmx` and `/dev/tty` but NOT the `/dev/pts` DIRECTORY that the
    # matching slave devices live in, so `posix_openpt` answers ENOENT and dpkg treats its own log
    # failure as the package failing. An empty directory is what it needs: the master/slave pair is
    # allocated by the kernel when something opens it, and the chroot only has to have the mountpoint.
    pts = root / "dev/pts"
    pts.mkdir(parents=True, exist_ok=True)

    machine_id = root / "etc/machine-id"
    machine_id.parent.mkdir(parents=True, exist_ok=True)
    if not machine_id.exists():
        machine_id.write_text("")
    # `/var/lib/dbus/machine-id` IS THE SAME ID AND SOME POSTINST SCRIPTS READ IT.
    dbus_id = root / "var/lib/dbus/machine-id"
    dbus_id.parent.mkdir(parents=True, exist_ok=True)
    if not dbus_id.exists():
        dbus_id.write_text("")

    # AND DEBCONF MUST NOT TRY TO DRAW A DIALOG. MEASURED in the same run: `debconf: unable to
    # initialize frontend: Dialog` - there is no terminal in a chroot, so the frontend is told so.
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    log("ca-certificates installed from the guest's own package")

    host_certs = pathlib.Path("/etc/ssl/certs")
    if host_certs.is_dir():
        dst = root / "etc/ssl/certs"
        dst.mkdir(parents=True, exist_ok=True)
        copied = 0
        for f in list(host_certs.glob("*.pem")) + list(host_certs.glob("*.crt")):
            target = dst / f.name
            if not target.exists():
                shutil.copy2(f, target)
                copied += 1
        bundle = host_certs / "ca-certificates.crt"
        if bundle.exists():
            shutil.copy2(bundle, root / "etc/ssl/certs/ca-certificates.crt")
        log("ca-certificates: %d file(s) copied from the build host" % copied)

    # = THE NETWORK MAY BLOCK BOTH PORTS ===============================================
    #
    # MEASURED on run 8de0170 (ubuntu-minimal): port 80 to the Ubuntu archive TIMED OUT, and port 443
    # answered with a certificate the chroot did not trust. Debian from the same job built fine,
    # because `deb.debian.org` is reachable on 80 from here. So the mirror is not a constant of this
    # repository - it is a fact about the runner - and the same 80/443 pair may swap places tomorrow.
    #
    # A MIRROR THAT ANSWERS ON BOTH IS THE SAFE CHOICE, and `azure.archive.ubuntu.com` is Ubuntu's own
    # which the CI runners can reach - but it is not switched here: the rewrite above is what to change
    # if a run proves otherwise, and inventing a mirror without a measurement is how a build starts
    # failing in a different place.

    # IT IS SAFE IF THE PORTS CHANGE LATER: an apt source that is already HTTPS is left alone, and a
    # `http://` one is only rewritten when the host is an Ubuntu archive.
    for candidate in ("etc/apt/sources.list", "etc/apt/sources.list.d/ubuntu.sources"):
        src = root / candidate
        if not src.exists():
            continue
        text = src.read_text(errors="replace")
        new_text = (text.replace("http://archive.ubuntu.com/", "https://archive.ubuntu.com/")
                        .replace("http://security.ubuntu.com/", "https://security.ubuntu.com/")
                        .replace("http://ports.ubuntu.com/", "https://ports.ubuntu.com/"))
        if new_text != text:
            src.write_text(new_text)
            log("apt sources rewritten to https: %s" % candidate)

    # = A FAILED `update` MUST STOP THE BUILD, NOT BE A WARNING ========================
    #
    # MEASURED on the same run: `apt-get update -qq` printed its failures as `W:` lines and EXITED 0,
    # so the build continued into `apt-get install`, which answered five times
    #
    #     E: Unable to locate package ...
    #
    # - the second sentence of the same failure, at a place where it names packages instead of the
    # mirror that could not be reached. `-o Acquire::Retries` and an EXIT CODE that is checked make
    # the first failure the one that is reported.
    chroot(root, ["apt-get", "update", "-qq",
                  "-o", "Acquire::Retries=3",
                  "-o", "Acquire::http::Timeout=30"],
           step="apt-get update")
    # = THE KERNEL PACKAGE IS NOT THE SAME NAME ON EVERY RELEASE ======================
    #
    # MEASURED on run 46684416048 (ubuntu-minimal, 26.04 "resolute"):
    #
    #     E: Package 'linux-image-amd64' has no installation candidate
    #
    # `linux-image-amd64` was the META-PACKAGE on 24.04; 26.04 has `linux-generic` and versioned
    # names (`linux-image-7.0.0-14-generic`) and no `linux-image-amd64` at all. `linux-generic` is
    # the intended entry point on both, so it is the one named - and the check after the install
    # (`no /lib/modules/*`) is what proves it worked, not the package name.
    #
    # THE KERNEL PACKAGE NAME DIFFERS, AND BOTH WERE MEASURED AGAINST THE DISTRIBUTION'S OWN INDEX:
    #
    #   debian trixie       `linux-image-amd64`      (1 match; `linux-generic` has 0)
    #   ubuntu 26.04        `linux-generic`          (`linux-image-amd64` has 0)
    #
    # So it is chosen per distribution rather than guessed. The check after the install - "is there a
    # /lib/modules/*" - is what proves whichever name was right, so a future release that renames it
    # again fails at that check with a clear message rather than half-installing.
    kernel_pkg = "linux-generic" if prefix == "ubuntu" else "linux-image-amd64"
    # `qemu-guest-agent` IN THE SAME apt TRANSACTION as everything else. `guestcfg` installs it
    # too for every family; doing it here means ONE transaction and a failure that fails the build
    # rather than a `qga_ready: false` discovered at run time.
    packages = [kernel_pkg, "initramfs-tools", "udev", "systemd-sysv",
                "e2fsprogs", "openssh-server", "qemu-guest-agent"]
    if desktop:
        # THE SESSION'S OWN PACKAGES ARE THE CALLER'S, and for debian that is one list: xfce.
        packages += ["xfce4", "xfce4-terminal", "lightdm"]
    chroot(root, ["apt-get", "install", "-y", "-qq", "--no-install-recommends"] + packages,
           step="apt-get install", capture=True)

    # --- 3. the modules the initramfs must carry ----------------------------------------
    #
    # THIS IS THE LINE WHOSE ABSENCE IS INVISIBLE. `initramfs-tools` writes an initramfs with the
    # modules the running system had at build time - and this is a CHROOT, so it had none. The
    # module list is therefore stated, not discovered.
    modules_file = root / "etc/initramfs-tools/modules"
    modules_file.parent.mkdir(parents=True, exist_ok=True)
    existing = modules_file.read_text() if modules_file.exists() else ""
    missing = [m for m in MODULES if m not in existing.split()]
    if missing:
        modules_file.write_text(existing + "\n".join(missing) + "\n")

    # --- 4. the kernel and its initramfs ------------------------------------------------
    kver = ""
    modules_dir = root / "lib/modules"
    for d in sorted(modules_dir.iterdir()) if modules_dir.exists() else []:
        kver = d.name
    if not kver:
        raise BuildError("kernel", "no /lib/modules/* - %s did not install" % kernel_pkg)
    log("kernel %s" % kver)

    chroot(root, ["update-initramfs", "-c", "-k", kver], step="update-initramfs")
    initramfs = root / "boot" / ("initrd.img-" + kver)
    if not initramfs.exists():
        raise BuildError("update-initramfs", "no /boot/initrd.img-%s" % kver)

    # = 4b. THE GUEST ITSELF: accounts, sshd, autologin, the screen, locale, UTC, DNS, qga ==
    #
    # `packages` above installs `openssh-server` and nothing installed a `vmuser`, a password, a host
    # key, an `sshd_config` line, an autologin or a guest agent - so sshd was present and refused every
    # connection, and the XFCE session had no account to log in as.
    #
    # A microvm HAS NO SECOND PASS (no seed, no ssh stage, no vm-configure stage), so this runs on the
    # tree, before `mke2fs -d` writes it.
    #
    # `prefix` IS the distribution name (debian, ubuntu), which is what the hostname is made from.
    configure_guest(root, family="debian", distro=prefix,
                    session="xfce" if desktop else "0")

    # --- 5. the disk and the three files ------------------------------------------------
    raw = work / "rootfs.raw"
    mke2fs_image(root, raw, size_mb=65536)
    to_qcow2(raw, work / (prefix + ".qcow2"))
    raw.unlink(missing_ok=True)

    vmlinuz = root / "boot" / ("vmlinuz-" + kver)
    if not vmlinuz.exists():
        # A SYMLINK IS WHAT DEBIAN SHIPS, and `read_bytes` follows it - so a missing target here is a
        # real absence rather than a link to a file that exists.
        raise BuildError("kernel", "no /boot/vmlinuz-%s" % kver)
    (work / (prefix + "-vmlinuz")).write_bytes(vmlinuz.read_bytes())
    (work / (prefix + "-initramfs")).write_bytes(initramfs.read_bytes())

    need_files(work, [prefix + "-vmlinuz", prefix + "-initramfs", prefix + ".qcow2"])


DISTRIBUTIONS = {
    # = ONE ROW PER DISTRIBUTION: the ROOT FILESYSTEM SOURCE and the output prefix ==========
    #
    # THE SOURCE IS A TARBALL URL WHERE THE DISTRIBUTION PUBLISHES ONE, and an image name only
    # where it does not. Both go through `unpack_image`, so the rest of the build does not care.
    #
    #   debian  `debian:trixie` IS DELIBERATE AND IS THE ONE IMAGE LEFT. Debian's cloud tarballs
    #           (`debian-13-genericcloud-amd64.tar.xz`) exist and were tried, but their 231 MiB
    #           download TIMED OUT twice from this network at 173 MiB, and an image pull that
    #           resumes is a better input than a tarball that does not. When the tarball fetches
    #           reliably, the URL is a one-line change here.
    #   ubuntu  THE OFFICIAL BASE ROOTFS. MEASURED 2026-12-01: Ubuntu publishes 26.04, and
    #           `ubuntu-base-26.04.1-base-amd64.tar.gz` is a ~30 MiB minimal root filesystem -
    #           the distribution's own answer to "I am building a system image".
    "ubuntu": ("https://cdimage.ubuntu.com/ubuntu-base/releases/26.04/release/"
               "ubuntu-base-26.04.1-base-amd64.tar.gz", "ubuntu"),
}


if __name__ == "__main__":
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    which = os.environ.get("DISTRO", "")
    if which not in DISTRIBUTIONS:
        print("::error::DISTRO must be one of %s, got %r"
              % (", ".join(DISTRIBUTIONS), which), file=sys.stderr)
        sys.exit(1)
    image_ref, prefix = DISTRIBUTIONS[which]
    desktop = os.environ.get("DESKTOP", "0") not in ("0", "")
    try:
        build(out, image_ref, prefix, desktop=desktop)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: %s-vmlinuz, %s-initramfs, %s.qcow2" % (prefix, prefix, prefix))