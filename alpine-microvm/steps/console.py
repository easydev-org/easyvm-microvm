#!/usr/bin/env python3
"""alpine-microvm — the shortest walkthrough in the tree, and the first to go green.

WHY MICROVM FIRST

    A microvm boots a kernel with an initramfs and a disk THAT IS ALREADY A SYSTEM. Nothing installs
    anything, no firmware reads a boot sector, and there is no desktop: the guest reaches a shell in
    seconds, and the only place to read it is the serial console. That is the fewest moving parts
    this engine has, so it is the thing to make green before a stage that spends forty minutes in an
    Ubuntu installer.

WHAT IT REPLACES

    `alpine-microvm/steps/console.walk` did this in YAML:

        needs [alpine-vmlinuz, alpine-initramfs, alpine.qcow2]
        disk alpine.qcow2
        boot ... -kernel ... -initrd ... -append "console=ttyS0 root=/dev/vda ..."
        until vda from console
        until localhost:~$ from console
        settle 20
        stop kill

    The same six things are here, and the two waits are a `for` loop with a deadline that reports
    what the console last said when it runs out - because a `until:` that silently stops is a test
    that silently passes.

THE CONSOLE IS THE ONLY SENSOR, AND IT IS READ FROM THE SHARED DIRECTORY

    A microvm has no display, so there is no screenshot to compare. The daemon writes the guest's
    serial output to `<work>/console.log`, and in this job `<work>` is a directory BOTH containers
    see (`/work` for the daemon, the workspace for this process). So the wait reads a FILE, not the
    API - which is exactly why it is fast: no round trip, no QMP.

    THE `-serial` ARGUMENT IS IN THIS FILE AND NOT ADDED BY THE DAEMON. `launch` takes a VERBATIM
    argv, so the engine contributes only `-qmp` and `-vnc`; everything else, including where the
    console log goes, is the caller's. A script that forgot `-serial` would wait forever on a file
    nobody writes.
"""

from __future__ import annotations

import os
import pathlib
import time

from easyvm import EasyVMError


def microvm_args(work_daemon: str) -> list[str]:
    """The qemu argv for a headless alpine microvm, with the console file named.

    `work_daemon` is the directory AS THE DAEMON SEES IT (`/work`), because this string goes into
    the argv the daemon hands to qemu.
    """
    return [
        "-machine", "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off",
        "-cpu", "Skylake-Client-v4",
        "-smp", "4",
        "-m", "768",
        "-display", "none",
        # THE ONE SENSOR. A microvm has no adapter, so this file is the machine's whole output.
        "-serial", "file:" + work_daemon + "/console.log",
        "-chardev", "socket,id=qga0,path=" + work_daemon + "/qga.sock,server=on,wait=off",
        "-device", "isa-serial,chardev=qga0",
        "-drive", "file=" + work_daemon + "/alpine.qcow2,if=none,format=qcow2,discard=unmap,id=target",
        "-device", "virtio-blk-device,drive=target",
        "-netdev", "tap,id=net0,ifname=qemutap0,script=no,downscript=no",
        "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
        "-kernel", work_daemon + "/alpine-vmlinuz",
        "-initrd", work_daemon + "/alpine-initramfs",
        "-append", "console=ttyS0 root=/dev/vda rw rootfstype=ext4",
    ]


def wait_console(console: pathlib.Path, wanted: str, timeout: float, poll: float = 1.0) -> None:
    """Block until `wanted` appears in the console log, or raise with the tail of what it had.

    THE TAIL IS THE MESSAGE. A microvm that does not reach a prompt leaves either a kernel panic, a
    `mount: /dev/vda: No such device`, or an emergency shell - and every one of those is a sentence
    in this file. A timeout that said only "timed out" would send the next reader to qemu's argv.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            text = console.read_text(errors="replace")
        except FileNotFoundError:
            text = ""
        if wanted in text:
            return
        time.sleep(poll)
    try:
        tail = console.read_text(errors="replace")[-2000:]
    except FileNotFoundError:
        tail = "(the console log was never created - does the argv name -serial?)"
    raise EasyVMError("the console never said %r within %.0fs. Last output:\n%s"
                      % (wanted, timeout, tail))


def run(vm, work: pathlib.Path) -> None:
    # THE TWO NAMES, from the runner: `work` is this side's path, `/work` is the daemon's. The
    # client translates request payloads; the console is read HERE, so it uses the local name.
    daemon_work = os.environ.get("EASYVM_DAEMON_WORK", "/work")
    console = work / "console.log"

    for name in ("alpine.qcow2", "alpine-vmlinuz", "alpine-initramfs"):
        if not (work / name).exists():
            raise SystemExit("no %s in %s - the rootfs pull step must run first" % (name, work))

    # A CONSOLE FROM A PREVIOUS RUN WOULD MAKE THE FIRST WAIT PASS INSTANTLY ON A MACHINE THAT HAS
    # NOT BOOTED. The daemon truncates it when qemu opens `-serial file:`, but a stale file is still
    # here between the pull and the boot, so it is removed first.
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    print("booting a microvm: kernel + initramfs + a disk that is already a system")
    vm.launch(disk=str(work / "alpine.qcow2"),
              args=microvm_args(daemon_work),
              overlay=False,
              timeout_sec=180)

    try:
        # THE FIRST FACT: THE KERNEL CLAIMED THE DISK. An MMIO disk that is not found leaves the
        # guest in `Begin: Running /scripts/local-block ...` until it gives up, so `vda` is the
        # difference between a boot and a wait.
        wait_console(console, "vda", timeout=180)
        print("the kernel claimed /dev/vda")

        # AND THE SECOND: USERSPACE FINISHED AND A SHELL IS WAITING. The root filesystem autologs
        # vmuser from inittab, so there is never a `login:` prompt - the prompt is the user's own.
        wait_console(console, "localhost:~$", timeout=180)
        print("the guest reached a shell as vmuser")

        # TWENTY SECONDS AT A PROMPT, so the recording is a machine that stayed up rather than a
        # boot log that scrolled past. A microvm at a prompt changes nothing, so this is a sleep
        # and not a wait for a screen to settle.
        time.sleep(20)

        text = console.read_text(errors="replace")
        assert "localhost:~$" in text, "the prompt vanished"
        print("console: %d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))
    finally:
        # `stop` on a `launch` machine closes the slot and waits for the teardown, so /dev/kvm is
        # free for the next leg. A microvm that outlived its script would hold it.
        vm.stop()

    print("alpine microvm: booted, logged in, and stopped")