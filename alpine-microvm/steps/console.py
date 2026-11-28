#!/usr/bin/env python3
"""alpine-microvm — the shortest walkthrough in the tree, as coroutines.

PURE ASYNC, AND THE WAITS ARE THE REASON. A microvm has no display, so the sensor is the serial
console on disk; a wait written as `while ...: time.sleep(1)` bounds only the pause, and a
`read_text` on a file that a hung qemu never writes would still be a loop that cannot be stopped from
outside except by its count. `budget(...)` gives each phase one real deadline, and the runner stops
the machine and the recording whatever way the phase ends.

WHAT IT REPLACES

    `alpine-microvm/steps/console.walk`: needs three files, boot them, wait for `vda`, wait for the
    prompt, sit at it, stop.

THE CONSOLE IS READ AS A FILE. In this arrangement `<work>` is mounted in both containers, so the
wait costs no round trip. `-serial file:` is in the argv because `launch` takes a verbatim argv.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget

# A HEADLESS MICROVM'S qemu ARGV. `-serial file:` IS THE ONLY SENSOR - there is no adapter, so a
# guest that fails to boot leaves its reason in this file and nowhere else.
#
# THE PATHS ARE `{work}`-FORMATTED WITH THE DAEMON'S SPELLING, because this vector goes to qemu.
def microvm_args(work_daemon: str) -> list[str]:
    return [
        "-machine", "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off",
        "-cpu", "Skylake-Client-v4",
        "-smp", "4",
        "-m", "768",
        "-display", "none",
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


# EACH PHASE'S BUDGET. A microvm under KVM reaches a shell in seconds; 180 s is the walk's own
# number and is a TCG budget, so a runner without /dev/kvm still passes.
BOOT_BUDGET = 180
CONSOLE_BUDGET = 180
SETTLE_SECONDS = 20


async def wait_console(step, console: pathlib.Path, wanted: str, poll: float = 1.0) -> None:
    """Wait for `wanted` in the console log, INSIDE the step's budget.

    THE TAIL IS THE MESSAGE. A microvm that does not reach a prompt leaves a kernel panic, a
    `mount: /dev/vda: No such device`, or an emergency shell - a sentence in this file. `step.note`
    keeps the tail so a timeout names it instead of sending the next reader to qemu's argv.
    """
    while True:
        try:
            text = console.read_text(errors="replace")
        except FileNotFoundError:
            text = ""
        if wanted in text:
            return
        tail = text[-400:].replace("\n", " | ") if text else "(no console yet)"
        step.note("waiting for %r; console tail: %s" % (wanted, tail))
        await step.sleep(poll)


async def run(vm: AsyncEasyVM, work: pathlib.Path) -> None:
    daemon_work = os.environ.get("EASYVM_DAEMON_WORK", "/work")
    console = work / "console.log"

    for name in ("alpine.qcow2", "alpine-vmlinuz", "alpine-initramfs"):
        if not (work / name).exists():
            raise SystemExit("no %s in %s - the rootfs pull step must run first" % (name, work))

    # A CONSOLE FROM A PREVIOUS RUN WOULD MAKE THE FIRST WAIT PASS INSTANTLY on a machine that has
    # not booted. The daemon truncates it when qemu opens `-serial file:`, but the stale file is
    # here between the pull and the boot.
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    print("booting a microvm: kernel + initramfs + a disk that is already a system")
    async with budget(BOOT_BUDGET, "boot the microvm") as step:
        await vm.launch(disk=str(work / "alpine.qcow2"),
                        args=microvm_args(daemon_work),
                        overlay=False, timeout_sec=BOOT_BUDGET)
        step.note("qemu answered")

    # THE FIRST FACT: THE KERNEL CLAIMED THE DISK.
    async with budget(CONSOLE_BUDGET, "the console says vda") as step:
        await wait_console(step, console, "vda")
    print("the kernel claimed /dev/vda")

    # AND THE SECOND: USERSPACE FINISHED AND A SHELL IS WAITING. The root filesystem autologs
    # vmuser from inittab, so there is never a `login:` prompt - the prompt is the user's own.
    async with budget(CONSOLE_BUDGET, "the console says the prompt") as step:
        await wait_console(step, console, "localhost:~$")
    print("the guest reached a shell as vmuser")

    # TWENTY SECONDS AT A PROMPT, so the recording is a machine that stayed up rather than a boot
    # log that scrolled past. `budget` makes the nap itself bounded, which a plain `sleep` is not.
    async with budget(SETTLE_SECONDS + 5, "sit at the prompt") as step:
        await step.sleep(SETTLE_SECONDS)

    text = console.read_text(errors="replace")
    assert "localhost:~$" in text, "the prompt vanished"
    print("console: %d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))

    # THE MACHINE IS STOPPED BY THIS SIGNATURE TOO, BUT `stop` IS THE RUNNER'S ON ANY EXIT, so this
    # is belt: the runner stops the machine in its own `finally`, which is what frees /dev/kvm.
    await vm.stop()
    print("alpine microvm: booted, logged in, and stopped")