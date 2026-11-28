# THIS ARTIFACT: arch-plasma-bigscreen
# The body is arch-plasma-bigscreen-microvm/steps/desktop.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""arch-plasma-bigscreen — the console walk, as coroutines.

GENERATED FROM `arch-plasma-bigscreen-microvm/steps/desktop.walk` BY `.github/walk-to-python.py`, AND THEN OWNED BY A PERSON.

    The qemu argv below is PARSED OUT OF THAT WALK, not re-typed: every value in it was measured on
    a real guest (`-m`, `microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=on,graphics=off`), and a transcription that got one wrong would boot a
    machine and wait 240s for a prompt that cannot come.

WHAT IT DOES

    needs   arch-vmlinuz, arch-initramfs, arch.qcow2
    boot    a microvm from a kernel and an initramfs over a disk that is already a system
    wait    the console reaches 3 point(s), each with its own budget
    sit     35 seconds at the prompt, so the recording is a machine that stayed up
    stop    the machine, which releases /dev/kvm for the next leg

THE CONSOLE IS READ AS A FILE, because a microvm has no display: `<work>/console.log` is the
machine's whole output and the two containers share that directory. `-serial file:` is in the argv
for the same reason - `launch` takes a verbatim argv, so the engine adds only its own sockets.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

# THE THREE FILES THIS GUEST NEEDS, from its own walk's `needs:`. The install stage pulls them from
# ghcr by tag; `stage-python.yml`'s `assets` map names the mapping.
NEEDS = ['arch-vmlinuz', 'arch-initramfs', 'arch.qcow2']

# THE MACHINE, AND THE ARGV. `-machine` IS PART OF THE ARGV AND WAS THE BUG THAT MADE EVERY GUEST RUN
# UNDER TCG.
#
# MEASURED on run 46182730862, the first leg with qemu's own stderr in the work directory:
#
#     qemu-system-x86_64: warning: TCG doesn't support requested feature: ...
#
# TCG IS SOFTWARE EMULATION. The walk writes the machine on the `boot:` step's OWN line -
# `machine "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"` - and `args:` holds only
# the devices. A walkthrough engine added the `-machine` itself; `launch` takes a VERBATIM argv and
# adds nothing, so THIS FILE MUST CARRY IT. Without it qemu picked its default machine, no
# accelerator, and a boot that never reached a QMP socket within the budget.
MACHINE = 'microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=on,graphics=off'

# THE CONSOLE THE WAITS READ, named once and ABOVE the vector that uses it.
SERIAL_LOG = "/work/console.log"
DISK = 'arch.qcow2'
BOOT_TIMEOUT = 240
# THE WHOLE VECTOR, `-machine` FIRST - the walk's own string, unmodified.
#
# `-serial file:` IS ALSO NOT IN `args:`, AND ITS ABSENCE IS THE SAME KIND OF BUG. MEASURED on run
# 46183493382, the first run with KVM working: qemu started, ran 186 seconds, and the wait for `vda`
# expired with `console tail: (no console yet)` - because this stage reads `<work>/console.log` and
# NOTHING WAS WRITING IT. The walk's `-chardev socket,id=qga0` + `-device isa-serial,chardev=qga0` is
# the GUEST AGENT's serial port; the console a step polls is `-serial file:`, which a walkthrough
# engine contributed and a verbatim `launch` does not.
#
# THE PATH IS THE DAEMON'S, because qemu opens it: `_daemon_paths` rewrites `file=` and the kernel,
# and this one is added already absolute.
ARGS = ["-machine", MACHINE] + ['-cpu', 'Skylake-Client-v4', '-smp', '4', '-m', '1536', '-chardev', 'socket,id=qga0,path=qga.sock,server=on,wait=off', '-device', 'isa-serial,chardev=qga0', '-device', 'virtio-vga,xres=1024,yres=768', '-audiodev', 'none,id=snd0', '-device', 'ich9-intel-hda', '-device', 'hda-duplex,audiodev=snd0', '-drive', 'file=arch.qcow2,if=none,format=qcow2,discard=unmap,id=target', '-device', 'virtio-blk-device,drive=target', '-netdev', 'tap,id=net0,ifname=qemutap0,script=no,downscript=no', '-device', 'virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01', '-kernel', 'arch-vmlinuz', '-initrd', 'arch-initramfs', '-append', 'console=ttyS0 root=/dev/vda rw rootfstype=ext4'] + ["-serial", "file:" + SERIAL_LOG]

# EACH WAIT, AND ITS OWN BUDGET IN SECONDS: what the console must say, and how long it may take.
WAITS = [('login', 180), ('vmuser', 180), ('ARCH-SESSION-STARTING: plasma-bigscreen', 180)]

SETTLE_SECONDS = 35
DISK_SIZE = 0          # GiB; 0 means the disk arrives from ghcr


def _create_disk(path: pathlib.Path, gigabytes: int) -> None:
    """An empty qcow2, made HOST-SIDE because it is a file and not a machine."""
    import subprocess
    r = subprocess.run(["qemu-img", "create", "-f", "qcow2", str(path), "%dG" % gigabytes],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("qemu-img create: %s" % (r.stderr or r.stdout))


async def wait_console(step, console: pathlib.Path, wanted: str, poll: float = 1.0) -> None:
    """Wait for `wanted` in the console log, INSIDE the step's budget.

    THE TAIL IS THE MESSAGE. A guest that does not reach a prompt leaves a kernel panic, a
    `mount: /dev/vda: No such device`, or an emergency shell - a sentence in this file. `step.note`
    keeps the tail so a timeout names it instead of sending the next reader to qemu's argv.
    """
    while True:
        try:
            text = console.read_text(errors="replace")
        except FileNotFoundError:
            text = ""
        if wanted in text:
            log_step("console said %r" % wanted)
            return
        tail = text[-300:].replace("\n", " | ") if text else "(no console yet)"
        step.note("waiting for %r; console tail: %s" % (wanted, tail))
        await step.sleep(poll)


def _bare_to_abs(name: str, daemon_work: str) -> str:
    """`arch.qcow2` -> `/work/arch.qcow2`; an absolute path is left alone."""
    return name if name.startswith("/") else daemon_work.rstrip("/") + "/" + name


def _daemon_paths(args: list[str], daemon_work: str) -> list[str]:
    """The argv with the files it names made absolute for the DAEMON.

    THE WALK NAMES FILES WITHOUT A DIRECTORY - `file=arch.qcow2`, and `arch-vmlinuz` as the value
    after `-kernel` - because qemu ran in the work directory. `launch` takes a verbatim argv and
    resolves nothing, so every path in it is joined to the daemon's own work path here, and the
    client's `remote_path` translation then leaves them alone (they are already `/work`).

    THREE PLACES A PATH APPEARS, and each is handled by name rather than by a guess at the string:
        -drive  ...,file=<path>,if=none,...        the `file=` field of a comma list
        -kernel <path>                              the NEXT argv element
        -initrd <path>                              the NEXT argv element
    """
    out = list(args)
    for i, a in enumerate(out):
        if a.startswith("file="):
            field = a[len("file="):]
            name, sep, rest = field.partition(",")
            out[i] = "file=" + _bare_to_abs(name, daemon_work) + sep + rest
        elif a in ("-kernel", "-initrd") and i + 1 < len(out):
            out[i + 1] = _bare_to_abs(out[i + 1], daemon_work)
    return out


async def run(vm: AsyncEasyVM, work: pathlib.Path) -> None:
    daemon_work = os.environ.get("EASYVM_DAEMON_WORK", "/work")
    console = work / "console.log"

    for name in NEEDS:
        if not (work / name).exists():
            raise SystemExit("no %s in %s - the assets pull step must run first" % (name, work))

    # A CONSOLE FROM A PREVIOUS RUN WOULD MAKE THE FIRST WAIT PASS INSTANTLY on a machine that has
    # not booted, so it is removed before the launch.
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    # A DISK THE WALK CREATES IS ONE THE GUEST IS NOT ALREADY ON, so it is made here: a 1 GiB empty
    # qcow2, host-side, because `qemu-img create` is a file operation and the daemon drives a
    # machine. A walk that only NAMES its disk skips this line entirely.
    if DISK_SIZE:
        if not (work / DISK).exists():
            log_step("create the disk", "%s, %d GiB" % (DISK, DISK_SIZE))
            await asyncio.to_thread(_create_disk, work / DISK, DISK_SIZE)

    log_step("boot the microvm", "%s + kernel over %s" % (daemon_work, DISK))
    async with budget(BOOT_TIMEOUT, "boot the microvm") as step:
        await vm.launch(disk=str(work / DISK),
                        # THE ARGV NAMES FILES RELATIVELY, because qemu runs in the daemon's work
                        # directory. `launch` translates every path it is given, so the vector is
                        # built with the DAEMON's spelling here - the one place the two names meet.
                        args=_daemon_paths(ARGS, daemon_work),
                        overlay=False, timeout_sec=BOOT_TIMEOUT)
        step.note("qemu answered")

    for wanted, seconds in WAITS:
        async with budget(seconds, "the console says %r" % wanted) as step:
            await wait_console(step, console, wanted)

    # A GUEST AT A PROMPT FOR A WHILE, so the recording is a machine that stayed up rather than a
    # boot log that scrolled past.
    async with budget(SETTLE_SECONDS + 5, "sit at the console") as step:
        await step.sleep(SETTLE_SECONDS)


    # A DESKTOP THAT PAINTED IS NOT A DESKTOP THAT EXISTS: two questions about ONE frame, because
    # "not black" has two failure shapes. A machine with no GPU records a uniformly BLACK frame; a
    # shell that started but never painted records a uniformly COLOURED one, whose mean is fine and
    # whose spread is zero. MEASURED on a real desktop: mean 59, spread 21 - against 0.0 and 0.03.
    frame = await vm.screenshot()
    rect = [0, 0, 1024, 768]
    mean = await asyncio.to_thread(frame.mean_brightness, rect)
    spread = await asyncio.to_thread(frame.brightness_spread, rect)
    log_step("screen", "mean %.1f, spread %.1f" % (mean, spread))
    assert 1 <= mean <= 255, "the screen is not black: mean is %.1f, outside [1, 255]" % mean
    assert 1 <= spread <= 128, "the screen is not one flat colour: spread is %.1f, outside [1, 128]" % spread

    text = console.read_text(errors="replace")
    log_step("console", "%d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))

    await vm.stop()
    log_step("microvm: booted, reached its console, and stopped")
