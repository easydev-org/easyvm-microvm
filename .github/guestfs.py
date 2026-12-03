#!/usr/bin/env python3
"""easyvm-guestfs — a libguestfs-style offline image editor that runs INSIDE a QEMU guest.

    # The library (used by the action and by tests):
    from guestfs import Editor, Plan
    ed = Editor(work, appliance="linux")
    ed.open(source="in.qcow2", format="qcow2")          # the disk to edit (becomes /dev/vdb)
    ed.run("mount /dev/vdb /mnt")                        # ops run INSIDE the appliance guest
    ed.run("echo hello > /mnt/etc/motd")
    ed.run("umount /mnt")
    ed.close(output="out.raw", fs="ext4", format="raw", size_gib=128)

= WHAT THIS IS, AND WHY IT IS A GUEST ==================================================

libguestfs edits an image by booting a small appliance VM and mounting the target disk as a SECOND
disk, so every filesystem operation (mount, mkfs, rsync, chroot) is done by a real kernel with the
real fs drivers - not by host-side tools that must reimplement ext4/btrfs/UFS/ZFS. THIS IS THAT, using
the engine this repository already has: the daemon boots a VERBATIM qemu argv (so the second disk is
just another `-drive`), and `qga exec` runs `sh -c <line>` inside the guest.

WHICH APPLIANCE, BY TARGET FILESYSTEM:

    linux     ext4, btrfs, xfs        the shared `microvm-bzImage` + a Linux appliance disk
    bsd       ufs (UFS2), zfs         a FreeBSD kernel + a FreeBSD appliance disk

THE APPLIANCE OS IS THE ONE THAT ACTUALLY KNOWS THE FILESYSTEM. Linux writes ext4/btrfs/xfs best;
FreeBSD writes UFS2 and ZFS natively. Asking a Linux appliance to write UFS2 (limited, experimental)
or ZFS (needs OpenZFS modules) is exactly the fragility this split avoids - the same reason the BSD
disks in this repo are built by the FreeBSD toolchain, never a Linux `makefs`.

= THE TWO DISKS ==========================================================================

    /dev/vda   the APPLIANCE's own boot disk (pulled from ghcr: rootfs-<appliance>-minimal-disk)
    /dev/vdb   the TARGET disk being edited (the caller's qcow2/raw)

The target is a plain extra `-drive ... -device virtio-blk-device` in the SAME verbatim argv, so the
appliance sees it as its second virtio-blk device. No qga file transfer is needed: the guest mounts
the block device directly. `qga exec` only DRIVES the guest (mount/mkfs/cp/chroot/whatever).

= THE OVERLAY QUESTION ==================================================================

The daemon's own overlay is `qemu-img create -F qcow2 -b base`, which requires a QCOW2 base and would
also copy a RAW target at boot. For an editor we do NOT want either: the appliance boots from its own
disk, and the TARGET is attached with `overlay=False`-style direct access (a second `-drive` that
qemu opens rw). So editing is direct; a caller that wants to preserve the original passes a COPY
(`qemu-img create -f qcow2 -b` or a plain copy) as the source and edits that. See `Plan.preserve`.

= OUTPUT ================================================================================

After the ops and a clean `umount`+poweroff, the target disk (now edited) is CONVERTED with
`qemu-img convert` to the requested format - RAW (sparse) or QCOW2 - and optionally zstd'd. The fs is
whatever the guest made it; this library does not re-type the filesystem, it runs the guest's mkfs.
"""
from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

from easyvm.asyncvm import AsyncEasyVM  # noqa: E402

KERNEL = "microvm-bzImage"
MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"

# HOW LONG THE APPLIANCE MAY TAKE TO REACH ITS CONSOLE, and how long one op may run.
BOOT_BUDGET = 10 * 60
OP_TIMEOUT = 30 * 60

# THE MARKER EACH APPLIANCE PRINTS WHEN IT IS READY TO BE DRIVEN.
#   Linux  every appliance disk here runs systemd and prints a login prompt; we also send a qga ping.
#   BSD    the FreeBSD disk boots to its rc and the console shows `login:`.
APPLIANCE_MARKER = {"linux": "login:", "bsd": "login:"}


def say(msg: str) -> None:
    print("guestfs: %s" % msg, flush=True)


def run(argv: list[str], *, step: str) -> str:
    say("$ %s" % " ".join(argv[:6]))
    r = subprocess.run(argv, capture_output=True, text=True)
    if r.returncode != 0:
        tail = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()[-20:]
        raise SystemExit("%s failed (exit %d):\n%s" % (step, r.returncode, "\n".join(tail)))
    return r.stdout


class Editor:
    """One appliance boot, a target disk attached as /dev/vdb, ops run in the guest."""

    def __init__(self, work: pathlib.Path | str, *, appliance: str = "linux",
                 daemon: str | None = None, mem_mib: int = 2048, smp: int = 4):
        if appliance not in ("linux", "bsd"):
            raise SystemExit("appliance must be 'linux' or 'bsd', got %r" % appliance)
        self.work = pathlib.Path(work)
        self.appliance = appliance
        self.daemon = daemon or os.environ.get("EASYVM_HTTP", "http://daemon:8080")
        self.mem_mib = mem_mib
        self.smp = smp
        self.target: pathlib.Path | None = None
        self.target_fmt = "qcow2"
        self.vm: AsyncEasyVM | None = None
        self.booted = False

    # ------------------------------------------------------------------ inputs

    def _appliance_disk(self, work: pathlib.Path) -> pathlib.Path:
        """The appliance's OWN boot disk, pulled from ghcr if not already on disk.

        A DIRECTORY of a published disk is `rootfs-<appliance>-minimal-disk`; the kernel is the shared
        `microvm-bzImage` for linux, and the FreeBSD release's own kernel for bsd - but the FreeBSD
        appliance disk here is the one this repo builds (`rootfs-freebsd-minimal-disk`), which carries
        everything its console needs. The disk arrives as `.raw.zst`; unpack it sparse.
        """
        tag = {"linux": "rootfs-alpine-minimal-disk", "bsd": "rootfs-freebsd-minimal-disk"}[self.appliance]
        raw = work / (tag + ".raw")
        if raw.exists():
            return raw
        packed = work / (tag + ".raw.zst")
        if not packed.exists():
            from easyvm.oci import Registry
            repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
            reg = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))
            say("pulling appliance disk %s" % tag)
            reg.pull(tag, packed)
        run(["zstd", "-d", "-q", "-f", "--sparse", str(packed), "-o", str(raw)], step="unpack appliance")
        return raw

    def open(self, source: pathlib.Path | str, *, format: str = "qcow2") -> "Editor":
        """Attach the disk to EDIT as the appliance's second disk (/dev/vdb)."""
        if format not in ("qcow2", "raw", "vmdk", "vdi"):
            raise SystemExit("unsupported source format %r" % format)
        self.target = pathlib.Path(source)
        self.target_fmt = format
        if not self.target.exists():
            raise SystemExit("no source disk at %s" % self.target)
        return self

    # ------------------------------------------------------------------ execution

    def _argv(self, work: pathlib.Path, appliance_disk: pathlib.Path) -> list[str]:
        """The verbatim qemu argv: appliance on /dev/vda, the TARGET on /dev/vdb.

        THE SECOND DISK IS THE WHOLE POINT. It is an ordinary extra `-drive`/`-device`; the daemon
        treats the argv as VERBATIM and adds only its own QMP/VNC/console, so the appliance guest sees
        a second virtio-blk device it can mount. `format=<target_fmt>` makes qemu open the caller's
        disk with the format they named, not a guess.
        """
        argv = [
            "-machine", MACHINE, "-cpu", "Skylake-Client-v4", "-smp", str(self.smp),
            "-m", str(self.mem_mib),
            "-chardev", "socket,id=qga0,path=qga.sock,server=on,wait=off",
            "-device", "virtio-serial-device",
            "-device", "virtserialport,chardev=qga0,name=org.qemu.guest_agent.0",
            "-serial", "file:console.log",
            # /dev/vda - the appliance
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % appliance_disk.name,
            "-device", "virtio-blk-device,drive=appl",
            # /dev/vdb - the TARGET
            "-drive", "file=%s,if=none,format=%s,discard=unmap,id=target"
                      % (self.target.name, self.target_fmt),
            "-device", "virtio-blk-device,drive=target",
            "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
            "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
        ]
        if self.appliance == "linux":
            argv += ["-kernel", KERNEL,
                     "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4"]
        else:
            # THE FreeBSD APPLIANCE BOOTS ITS OWN MICROVM KERNEL over the disk; `-kernel` names the
            # FreeBSD kernel binary the freebsd builder publishes, and `/dev/vda` is its root.
            argv += ["-kernel", "freebsd-kern.bin",
                     "-append", "console=ttyS0 root=/dev/vda rw"]
        return argv

    async def _boot(self) -> None:
        work = self.work
        appliance_disk = self._appliance_disk(work)
        kernel = work / (KERNEL if self.appliance == "linux" else "freebsd-kern.bin")
        if not kernel.exists():
            raise SystemExit("no kernel %s in %s - pull it first" % (kernel.name, work))
        # THE TARGET MUST SIT IN THE DAEMON'S WORK DIR, because the argv names files RELATIVELY and
        # qemu runs there. Copy it in if it is elsewhere; keep the caller's file for the output step.
        target_in_work = work / self.target.name
        if self.target.resolve() != target_in_work.resolve():
            run(["cp", "--sparse=always", "-f", str(self.target), str(target_in_work)],
                step="stage target disk")
            self.target = target_in_work

        self.vm = AsyncEasyVM(self.daemon,
                              work=str(work),
                              daemon_work=os.environ.get("EASYVM_DAEMON_WORK", "/work"))
        say("booting %s appliance with the target on /dev/vdb" % self.appliance)
        await self.vm.launch(disk=str(appliance_disk),
                             args=self._argv(work, appliance_disk),
                             overlay=False, timeout_sec=BOOT_BUDGET)

        # WAIT FOR THE CONSOLE, then for qga to answer - that pair means "userspace is up and the agent
        # is listening", which is what an op needs.
        console = work / "console.log"
        marker = APPLIANCE_MARKER[self.appliance]
        await self._wait_console(console, marker, BOOT_BUDGET)
        await self._wait_qga()
        self.booted = True
        say("appliance is up; qga answers")

    async def _wait_console(self, console: pathlib.Path, marker: str, budget: int) -> None:
        import time
        deadline = time.time() + budget
        while time.time() < deadline:
            try:
                text = console.read_text(errors="replace")
            except FileNotFoundError:
                text = ""
            if marker in text:
                say("console said %r" % marker)
                return
            await asyncio.sleep(2)
        tail = console.read_text(errors="replace")[-800:] if console.exists() else "(none)"
        raise SystemExit("appliance never printed %r; console tail:\n%s" % (marker, tail))

    async def _wait_qga(self) -> None:
        import time
        deadline = time.time() + 180
        while time.time() < deadline:
            try:
                await self.vm.qga("ping", timeout=10)
                return
            except Exception:
                await asyncio.sleep(3)
        raise SystemExit("the guest agent never answered `ping`")

    def run(self, line: str, *, timeout: int = OP_TIMEOUT) -> "tuple[int, str]":
        """Run ONE shell line inside the appliance (`sh -c <line>`), as root.

        This is where the libguestfs work happens: `mount /dev/vdb /mnt`, `mkfs.ext4 /dev/vdb`,
        `rsync -a /mnt/ /out/`, `chroot /mnt ...`. The line is passed through qga `exec`, which the
        daemon runs with the guest's own shell. Returns (status, output).
        """
        if not self.booted:
            raise SystemExit("call boot() (or use `with`) before run()")
        res = _run_qga(self.vm, line, timeout)
        status = getattr(res, "status", 0)
        out = getattr(res, "output", "") or ""
        say("op status=%s: %s" % (status, line[:80]))
        return status, out

    # ------------------------------------------------------------------ output

    def close(self, output: pathlib.Path | str, *, fs: str | None = None, format: str = "raw",
              size_gib: int | None = None, zstd: bool = False) -> pathlib.Path:
        """Power off, then CONVERT the edited target to the requested format.

        `fs` IS DOCUMENTATION, NOT ACTION: the filesystem on the disk is whatever the guest's `mkfs`
        made it. `format` is the CONTAINER (raw/qcow2); `size_gib` truncates a sparse raw to that
        apparent size; `zstd` compresses the result the way the published disks are shipped.
        """
        if self.booted:
            _poweroff(self.vm)
        out = pathlib.Path(output)
        src = str(self.target)
        if format not in ("raw", "qcow2"):
            raise SystemExit("output format must be raw or qcow2, got %r" % format)
        if format == "raw":
            # `-S 0` and a sparse-aware copy: only written clusters go to the file.
            tmp = out.with_suffix(out.suffix + ".tmp")
            run(["qemu-img", "convert", "-f", self.target_fmt, "-O", "raw", "-S", "0",
                 src, str(tmp)], step="convert to raw")
            tmp.rename(out)
            if size_gib:
                run(["truncate", "-s", "%dG" % size_gib, str(out)], step="size raw")
        else:
            run(["qemu-img", "convert", "-f", self.target_fmt, "-O", "qcow2", "-c",
                 src, str(out)], step="convert to qcow2")
        say("wrote %s (%s, %s MiB apparent, %s MiB on disk)"
            % (out, format, out.stat().st_size >> 20, out.stat().st_blocks * 512 >> 20))
        if zstd:
            packed = out.with_name(out.name + ".zst")
            run(["zstd", "-T0", "-12", "-q", "-f", "-o", str(packed), str(out)], step="zstd")
            out.unlink()
            say("compressed %s (%d MiB)" % (packed.name, packed.stat().st_size >> 20))
            return packed
        return out

    # ------------------------------------------------------------------ context manager

    def __enter__(self) -> "Editor":
        _run_async(self._boot())
        return self

    def __exit__(self, *exc) -> None:
        if self.booted:
            try:
                _poweroff(self.vm)
            except Exception:  # noqa: BLE001
                pass


# = the small sync-over-async helpers, so the public surface is ordinary Python =========

def _run_async(coro):
    try:
        loop = asyncio.get_event_loop()
        if loop.is_running():
            raise RuntimeError("guestfs cannot be used inside a running event loop")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


def _run_qga(vm, line: str, timeout: int):
    return _run_async(vm.qga(line, timeout=timeout))


def _poweroff(vm) -> None:
    try:
        _run_async(vm.qga("exec systemctl poweroff || poweroff", timeout=15))
    except Exception:  # noqa: BLE001
        pass
    try:
        _run_async(vm.stop())
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(prog="guestfs.py", description="libguestfs-style editor over a QEMU guest")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--appliance", default="linux", choices=["linux", "bsd"])
    ap.add_argument("--source", required=True, help="the disk to edit (qcow2/raw)")
    ap.add_argument("--source-format", default="qcow2")
    ap.add_argument("--op", action="append", default=[], help="a shell line to run in the guest (repeatable)")
    ap.add_argument("--op-file", default=None, help="a file of shell lines, run in order")
    ap.add_argument("--output", required=True)
    ap.add_argument("--output-format", default="raw", choices=["raw", "qcow2"])
    ap.add_argument("--size-gib", type=int, default=None)
    ap.add_argument("--zstd", action="store_true")
    a = ap.parse_args()

    ops = list(a.op)
    if a.op_file:
        ops += [ln for ln in pathlib.Path(a.op_file).read_text().splitlines() if ln.strip()]

    with Editor(a.work, appliance=a.appliance) as ed:
        ed.open(a.source, format=a.source_format)
        for line in ops:
            status, out = ed.run(line)
            if status != 0:
                raise SystemExit("op failed (%d): %s\n%s" % (status, line, out[-2000:]))
        ed.close(a.output, format=a.output_format, size_gib=a.size_gib, zstd=a.zstd)
    say("done")