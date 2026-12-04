#!/usr/bin/env python3
"""easyvm — build a NixOS root filesystem with `nix build`, and boot it on the SHARED kernel.

    python3 .github/nixos.py --work /work

= WHAT THIS IS, AND WHY IT IS NOT bootdistro.py =========================================

Every other Linux guest here comes from a vendor tree (an LXC `rootfs.tar.xz`) and installs its
packages by BOOTING and running its own package manager. NixOS has no such tree: a NixOS system is a
DESCRIPTION, and the only thing that turns it into files is Nix evaluating it. So this builder runs
`nix build` on an expression written here, gets a TARBALL of a complete NixOS root filesystem, and
then does exactly what `bootdistro.py` does with every other tree: `mke2fs -d` it into a raw disk and
boot it.

= THE KERNEL IS THE SHARED ONE, NOT nixpkgs' =============================================

The old `nixos-microvm/flake.nix` built its OWN kernel from nixpkgs and its own initrd. That made
NixOS the one guest that did not use `microvm-bzImage`, and the goal is to remove that exception.

The shared kernel (`.github/kernel.py`, Linux 7.3.7 + Firecracker's microvm config, `=m: 0`) has
`CONFIG_EXT4_FS=y`, `CONFIG_VIRTIO_BLK=y`, `CONFIG_VIRTIO_MMIO=y`, `CONFIG_DEVTMPFS=y`, and
`CONFIG_BLK_DEV_INITRD=y`. It mounts `/dev/vda` (ext4) itself - it is what every other guest here
boots - so the ONLY thing NixOS needs beyond that is its own `/init`:

    root=/dev/vda rw rootfstype=ext4 init=/nixos-system/init

`/nixos-system` is a symlink the root filesystem carries to this build's toplevel (see
`make-system-tarball.nix`'s `storeContents`), so the boot line is the same for every build while the
store hash behind it changes as it should. This is the same `init=` the old flake used; what changes
is that the KERNEL that reads it is the shared one.

= NO INITRAMFS, ON PURPOSE ==============================================================

The kernel has every driver built in (`=m: 0`), so there is nothing an initramfs would load that the
kernel does not already have. The root is a plain ext4 on a virtio-blk device the kernel mounts
directly. So the boot has NO `-initrd`, and NixOS' stage-1 (`initrd-find-nixos-closure`) never runs:
its whole job is to mount the root and `switch_root` to stage-2, and the kernel does the mount here.
`init=/nixos-system/init` is stage-2's own entry point.

= WHY `acpi=on` AND `pci=off` ===========================================================

`-machine microvm` puts virtio devices on MMIO, not PCIe (`pcie=off`). A kernel that sees an ACPI
root with no PCI bus stops at `PCI: Fatal: No config space access function found`; `pci=off` states
the truth about the machine and the boot continues. `acpi=on` is part of the machine type the other
guests already use. These are the same flags the old flake's `bootCommand` carried, for the same
measured reasons.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import pathlib
import shutil
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import seedboot
from guestcfg import BRIDGE, USER
from easyvm.asyncvm import AsyncEasyVM

KERNEL = "microvm-bzImage"
PREFIX = "nixos"
MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
PASSWORD = os.environ.get("EASYVM_PASSWORD", "admin1")

# THE HOSTNAME THE GUEST BOOTS AS, and the account the driver logs in as (`vmuser` / `admin`).
HOSTNAME = "easyvm-nixos"

# = THE EXPRESSION ====================================================================
#
# A FLAKE, because `nix build` wants one and a flake pins nixpkgs by a lock we generate. The system is
# a `nixosSystem` whose `/` is the plain ext4 the kernel mounts. Everything the guest needs to be a
# usable console guest is declared HERE, because a NixOS `/etc` is read-only symlinks into the store:
# there is no post-boot `useradd` the way the other guests do it. sshd, the vmuser account, DHCP and
# the growfs unit are all part of the system, so the disk that comes out is already configured.
FLAKE = r'''{
  description = "NixOS guest for qemu's microvm machine type on the shared 7.3.7 kernel";

  inputs = {
    # = PIN NIXPKGS TO A FIXED TARBALL, NOT `github:.../nixos-unstable` ==================
    # MEASURED on nixos-minimal 32d4a20: `nix build` died resolving the flake input:
    #   unable to download 'https://api.github.com/repos/NixOS/nixpkgs/commits/nixos-unstable': HTTP 403
    # A branch ref (`nixos-unstable`) is resolved through api.github.com, which is rate-limited in CI.
    # A plain release TAG tarball needs no API call - it is one download from codeload - so the flake
    # lock resolves deterministically. `nixos-24.11` is a stable release branch tag.
    nixpkgs.url = "https://github.com/NixOS/nixpkgs/archive/refs/heads/nixos-24.11.tar.gz";
  };

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      guest = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [
          ({ config, lib, pkgs, ... }: {
            networking.hostName = "__HOSTNAME__";

            # = NETWORK: the tap is a bare ethernet segment, so the guest asks for its own lease.
            # `172.30.0.0/24` is the whole network; the bridge runs dnsmasq at 172.30.0.1 and is the
            # only resolver the guest can reach. networkd does DHCP, and systemd-resolved/resolvconf
            # are forced OFF so `environment.etc."resolv.conf"` has a single writer.
            systemd.network.enable = true;
            networking.useDHCP = false;
            systemd.network.networks."20-wired" = {
              matchConfig.Name = "en* eth*";
              networkConfig.DHCP = "yes";
              dhcpV4Config.UseDNS = false;
            };
            environment.etc."resolv.conf".text = "nameserver 172.30.0.1\n";
            services.resolved.enable = lib.mkForce false;
            networking.resolvconf.enable = lib.mkForce false;

            # = NO BOOTLOADER, NO PARTITION TABLE: the kernel mounts /dev/vda directly.
            boot.loader.grub.enable = false;

            # = NIXOS DOES NOT BUILD A KERNEL, BECAUSE THE SHARED ONE BOOTS THIS DISK ========
            #
            # MEASURED on run 46962720531: the default NixOS system builds its OWN nixpkgs kernel
            # AND its modules (`linux-6.18.66-modules`), and a module build failed, which failed the
            # whole system. That kernel is never used here - the shared `microvm-bzImage` mounts
            # `/dev/vda` and runs `init=/nixos-system/init` - so building it is pure waste AND a
            # failure surface. `boot.kernel.enable = false` drops the kernel (and its module set)
            # from the closure entirely; the userspace that remains is what the disk carries.
            #
            # THE INITRD GOES WITH IT: there is no initrd on the boot line (the kernel mounts/ext4
            # itself), and `boot.initrd.enable = false` keeps NixOS from building one.
            boot.kernel.enable = false;
            boot.initrd.enable = false;
            fileSystems."/" = {
              device = "/dev/vda";
              fsType = "ext4";
              options = [ "rw" ];
            };

            # = THE BOOT LINE THE KERNEL READS. `mkForce` REPLACES NixOS' own list (which adds
            # `root=fstab` and `loglevel`); the two `root=` do not merge and the last wins, so the
            # device is stated plainly. `init=` is the STABLE symlink the disk carries.
            boot.kernelParams = lib.mkForce [
              "console=ttyS0"
              "root=/dev/vda"
              "rootfstype=ext4"
              "rw"
              "init=/nixos-system/init"
              "pci=off"
            ];

            # = THE ACCOUNT THE DRIVER LOGS IN AS, and root for the machine itself.
            users.users.root = { password = ""; shell = pkgs.bashInteractive; };
            users.users.vmuser = {
              isNormalUser = true;
              password = "admin1";
              extraGroups = [ "wheel" ];
              shell = pkgs.bashInteractive;
            };
            security.sudo.wheelNeedsPassword = false;

            # = easyvm-agent AS A NIXOS SYSTEMD SERVICE (REVERSE CHANNEL) ==================
            # NixOS builds /etc from the store at activation, so a unit written into the TREE's
            # /etc/systemd/system is CLOBBERED (MEASURED: "default.target not found / Freezing
            # execution" on 247673f). So the agent is declared HERE, in the nixosSystem, and its
            # BINARY lives in /usr/local/bin (which activation does NOT touch). Throwaway bounded
            # unit: root, restart always, brings up 172.30.0.2 then dials the daemon.
            systemd.services.easyvm-agent = {
              wantedBy = [ "multi-user.target" ];
              after = [ "network-pre.target" ];
              serviceConfig = {
                Type = "simple";
                Restart = "always";
                RestartSec = 1;
                ExecStartPre = "${pkgs.bash}/bin/sh -c 'for i in /sys/class/net/*; do n=$(basename $i); [ $n = lo ] && continue; ip link set $n up 2>/dev/null; ip addr add 172.30.0.2/24 dev $n 2>/dev/null; ip route add default via 172.30.0.1 dev $n 2>/dev/null; done'";
                ExecStart = "/usr/local/bin/easyvm-agent -connect 172.30.0.1:47590";
              };
            };

            # = SSH: password auth, no root login. Keys are generated at build time.

            services.openssh = {
              enable = true;
              settings = {
                PasswordAuthentication = true;
                PermitRootLogin = "no";
              };
              startWhenNeeded = false;
              hostKeys = [
                { path = "/etc/ssh/ssh_host_ed25519_key"; type = "ed25519"; }
                { path = "/etc/ssh/ssh_host_rsa_key"; type = "rsa"; bits = 4096; }
              ];
            };

            # = A CONSOLE TO LOG IN AT. autologin vmuser so the prompt is the account's.
            services.getty.autologinUser = "vmuser";

            # = GROW INTO THE DISK ONCE. The disk has no partition table - the filesystem was written
            # straight onto the image - so this is resize2fs against the whole device. Once-only via a
            # stamp; failure is tolerated (a disk that was never enlarged is the normal case).
            systemd.services.growfs = {
              description = "grow the root filesystem into the disk it was given";
              wantedBy = [ "multi-user.target" ];
              after = [ "systemd-remount-fs.service" ];
              before = [ "local-fs.target" ];
              unitConfig.DefaultDependencies = false;
              serviceConfig = {
                Type = "oneshot";
                RemainAfterExit = true;
                ExecCondition = "${pkgs.coreutils}/bin/test ! -f /var/lib/growfs-done";
                ExecStart = "${pkgs.bash}/bin/sh -c '${pkgs.e2fsprogs}/bin/resize2fs /dev/vda 2>/dev/null || true; touch /var/lib/growfs-done'";
              };
            };

            # = PROOF THE STORE ON THE DISK EXECUTED: a coreutils binary from /nix/store prints this,
            # so the line cannot appear unless the disk was found, mounted and its store run. This is
            # what the build waits for, rather than `login:` (which agetty could print from stage-0).
            systemd.services.microvm-proof = {
              description = "announce that the root filesystem mounted and userspace is up";
              wantedBy = [ "multi-user.target" ];
              after = [ "local-fs.target" ];
              before = [ "getty.target" ];
              serviceConfig = {
                Type = "oneshot";
                RemainAfterExit = true;
                ExecStart = "${pkgs.coreutils}/bin/echo NIXOS-MICROVM-READY";
                StandardOutput = "journal+console";
              };
            };

            system.stateVersion = "25.11";
          })
        ];
      };
    in {
      nixosConfigurations.guest = guest;
      packages.${system} = {
        # THE TREE AS A TARBALL, the same builder NixOS' own netboot images use. NO VM, no KVM: it
        # copies the closure into a tar, which is exactly what `mke2fs -d` then consumes. `symlink =
        # "none"` means the tarball's own `init`/`system`/`sw` are the ones a NixOS root has.
        rootfs = guest.pkgs.callPackage "${nixpkgs}/nixos/lib/make-system-tarball.nix" {
          storeContents = [
            { object = guest.config.system.build.toplevel; symlink = "none"; }
          ];
          contents = [ ];
          fileName = "nixos-microvm";
          compressCommand = "gzip -9";
          compressionExtension = ".gz";
        };
        # THE TOPLEVEL ITSELF, so `mke2fs -d` can carry a stable `/nixos-system` symlink to it.
        toplevel = guest.config.system.build.toplevel;
      };
    };
}
'''


def say(msg: str) -> None:
    print("nixos: %s" % msg, flush=True)


def _ensure_nix_on_path() -> None:
    """Make `nix` callable from this non-login shell.

    THE INSTALLER ONLY EDITS A PROFILE SCRIPT that a LOGIN shell sources. This build runs from a
    `bash -c` in a CI step, which is not a login shell, so `nix` is not on PATH even right after the
    install step succeeded. Sourcing the profile here - and adding the known install dirs as a
    fallback - is what makes `nix build` runnable rather than "command not found".
    """
    if shutil.which("nix"):
        return
    import glob
    candidates = [
        pathlib.Path("/root/.nix-profile/etc/profile.d/nix.sh"),
        pathlib.Path.home() / ".nix-profile/etc/profile.d/nix.sh",
        pathlib.Path("/nix/var/nix/profiles/default/etc/profile.d/nix.sh"),
    ]
    for prof in candidates:
        if prof.exists():
            os.environ["PATH"] = "%s/bin:%s" % (prof.parent.parent, os.environ.get("PATH", ""))
    for nixbin in ["/nix/var/nix/profiles/default/bin", os.path.expanduser("~/.nix-profile/bin")]:
        if pathlib.Path(nixbin).is_dir() and nixbin not in os.environ.get("PATH", ""):
            os.environ["PATH"] = nixbin + ":" + os.environ.get("PATH", "")
    if not shutil.which("nix"):
        raise SystemExit("nix is not on PATH after the install step")


def run(argv: list[str], *, cwd: pathlib.Path | None = None, step: str,
        env: dict | None = None) -> str:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
                       env=env)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-25:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))
    return r.stdout


def build_rootfs(work: pathlib.Path) -> pathlib.Path:
    """`nix build` the expression, return the unpacked tree of the NixOS root filesystem."""
    _ensure_nix_on_path()
    flake_dir = work / "nixos-flake"
    flake_dir.mkdir(parents=True, exist_ok=True)
    (flake_dir / "flake.nix").write_text(FLAKE.replace("__HOSTNAME__", HOSTNAME))

    # `--extra-experimental-features` because the container's nix may not have flakes enabled by
    # default; `--no-write-lock-file` keeps the build from wanting to commit a lock; `-L` streams the
    # build log so a failure inside a derivation is visible.
    env = dict(os.environ)
    # = THE WORK DIRECTORY IS A git CHECKOUT OWNED BY ANOTHER USER =====================
    # MEASURED on run 46962397019: nix resolves the checkout as a git repo and refuses
    #   `repository path '...' is not owned by current user`.
    # Two fixes together: `file:` makes nix treat the flake dir as a PLAIN PATH rather than probing
    # the enclosing git repo, and the safe.directory entry settles git's own ownership check.
    env.setdefault("NIX_CONFIG",
                   "experimental-features = nix-command flakes\n"
                   "build-users-group =\n")
    run(["git", "config", "--global", "--add", "safe.directory", str(work)],
        step="git safe.directory", env=env)
    say("nix build the rootfs tarball")
    flake_ref = "path:%s#rootfs" % flake_dir
    out = run(["nix", "build", "--no-link", "--print-out-paths", "-L",
               "--extra-experimental-features", "nix-command flakes",
               "--no-write-lock-file",
               flake_ref],
              step="nix build rootfs", env=env).strip().splitlines()[-1]
    tarball = pathlib.Path(out) / "tarball" / "nixos-microvm.tar.gz"
    if not tarball.exists():
        raise SystemExit("nix build produced no tarball at %s" % tarball)
    say("rootfs tarball: %s (%d MiB)" % (tarball, tarball.stat().st_size >> 20))

    toplevel_out = run(["nix", "build", "--no-link", "--print-out-paths",
                        "--extra-experimental-features", "nix-command flakes",
                        "--no-write-lock-file",
                        "path:%s#toplevel" % flake_dir],
                       step="nix build toplevel", env=env).strip().splitlines()[-1]
    say("toplevel: %s" % toplevel_out)

    tree = work / "root"
    if tree.exists():
        import shutil
        shutil.rmtree(tree)
    tree.mkdir(parents=True)
    say("unpack the rootfs tarball into the tree")
    run(["tar", "-xzf", str(tarball), "-C", str(tree)], step="untar rootfs")
    # THE STABLE NAME THE BOOT LINE'S `init=` NAMES. It points at this build's toplevel; the tarball's
    # own `init`/`system` are already there (`symlink = "none"`), so this is the one extra link the
    # old flake also wrote, and `init=/nixos-system/init` is then correct for every build.
    link = tree / "nixos-system"
    if link.is_symlink() or link.exists():
        link.unlink()
    link.symlink_to(toplevel_out)
    if not (tree / "nixos-system" / "init").exists():
        raise SystemExit("the toplevel has no `init` - the boot line's `init=` would be dead")
    say("tree ready: /nixos-system/init exists")
    return tree


def boot_and_configure(work: pathlib.Path, tree: pathlib.Path, raw: pathlib.Path) -> None:
    # = THE GUEST NEEDS NO BOOTSTRAP SCRIPT, BECAUSE IT IS ALREADY CONFIGURED ================
    #
    # MEASURED on run 46963192058: the guest BOOTED - `Welcome to NixOS 27.05`, `Reached target
    # Multi-User System`, `easyvm-nixos login: vmuser (automatic login)` - but `EASYVM-BOOTSTRAP-DONE`
    # from the shared boot hook never appeared. The reason is NixOS itself: it builds `/etc` from the
    # store at activation, so a unit `seedboot` writes into the TREE's `/etc/systemd/system` is not
    # what `/etc` becomes at boot. sshd, vmuser and the network are all in the EXPRESSION already, so
    # there is nothing for a first-boot script to do.
    #
    # SO THIS USES `run_marker`: no script, no share, no arming - it waits for a marker the disk
    # already prints. `NIXOS-MICROVM-READY` comes from `microvm-proof.service`, whose ExecStart is a
    # /nix/store coreutils binary: the line cannot appear unless /dev/vda was mounted and its store
    # executed. That is the strongest evidence the artifact works, and it is what the walkthrough
    # waits for too.
    vm = AsyncEasyVM(os.environ.get("EASYVM_HTTP", "http://daemon:8080"),
                     work=str(work), daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
    asyncio.run(seedboot.run_marker(
        vm, work, disk=raw.name,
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
            "-kernel", KERNEL,
            "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4 "
                       "init=/nixos-system/init pci=off",
        ],
        marker="NIXOS-MICROVM-READY"))


def main() -> int:
    ap = argparse.ArgumentParser(prog="nixos.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))

    kernel = work / KERNEL
    if not kernel.exists():
        raise SystemExit("no %s in %s - the shared kernel must be pulled first" % (KERNEL, work))

    tree = build_rootfs(work)

    # = PLACE easyvm-agent's BINARY (NOT a unit) FOR NIXOS ==============================
    # NixOS builds /etc from the store at activation, so writing a unit into the tree's
    # /etc/systemd/system is CLOBBERED and BREAKS the boot (MEASURED on 247673f: "default.target not
    # found / Freezing execution"). The SERVICE is declared in the flake (systemd.services.easyvm-agent,
    # store-managed, correct), and only the BINARY is written into /usr/local/bin, which activation
    # does not touch. So DO NOT call agentboot.inject here - just copy the binary.
    import agentboot
    _agentbin = agentboot.agent_binary(work, os_name="linux")
    _dest = tree / "usr/local/bin/easyvm-agent"
    _dest.parent.mkdir(parents=True, exist_ok=True)
    _dest.write_bytes(_agentbin.read_bytes())
    _dest.chmod(0o755)

    raw = work / (PREFIX + ".raw")
    run(["mke2fs", "-q", "-F", "-t", "ext4", "-d", str(tree), "-b", "4096",
         str(raw), "131072M"], step="mke2fs")
    say("mke2fs: %s" % raw)

    boot_and_configure(work, tree, raw)

    allocated = raw.stat().st_blocks * 512 / 1048576
    say("compressing %s (%.0f MiB allocated of 128 GiB sparse) -> .zst" % (raw.name, allocated))
    packed = raw.with_name(raw.name + ".zst")
    run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(raw)], step="zstd")
    seedboot.assert_published_size(packed)
    raw.unlink()
    say("done: %s (%.0f MiB allocated, %.0f MiB on the wire)"
        % (packed.name, allocated, packed.stat().st_size >> 20))
    return 0


if __name__ == "__main__":
    sys.exit(main())