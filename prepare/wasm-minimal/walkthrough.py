# THIS ARTIFACT: wasm-minimal
# The body is wasm-microvm/steps/console.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""wasm-minimal — a WASM-on-bare-metal unikernel booted on `-machine microvm`, asserted on console.

= WHAT IT IS ==========================================================================

`.github/wasm.py` builds a PVH-ELF unikernel (freestanding 32-bit C, its own serial driver) that
carries the real wasm3 interpreter (the full engine, not a toy) and an embedded `.wasm` module. On
boot it decodes and EXECUTES the module's bytecode - functions calls, a loop with `br_if`, and linear
memory load/store - and prints `run() via wasm3 = 127` and `WASM3-OK` on the serial console. There is
no Linux, no OS and no separate wasm runtime: the kernel IS the runtime.

= THE BOOT PROTOCOL ==================================================================

PVH: the ELF carries `XEN_ELFNOTE_PHYS32_ENTRY`, so `-machine microvm` loads it with `-kernel` and
enters in 32-bit protected mode. It is booted with `-kernel` and NO `-drive`; a 1 MiB placeholder
disk only satisfies the daemon's `launch` stat (the ARGV never names it).

= THE CHECK ==========================================================================

`WASM3-OK` in `<work>/console.log` (printed after `run() via wasm3 = 127`) is the evidence: real
wasm bytecode - with function calls, a loop and memory access - was executed on bare metal. No ssh,
no agent, no shell.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

KERNEL = 'wasm-kernel'
DISK = 'wasm-disk.raw'
NEEDS = [KERNEL]

MACHINE = 'microvm,accel=kvm,acpi=off,pic=on,rtc=on,pcie=off,graphics=off'
ARGS = ['-machine', MACHINE, '-cpu', 'Skylake-Client-v4', '-smp', '1', '-m', '128',
        '-kernel', KERNEL, '-append', 'console=ttyS0']
# WASM3-OK is printed only after `run() via wasm3 = 127`; assert on both for an unambiguous proof.
WAITS = [('run() via wasm3 = 127', 180), ('WASM3-OK', 30)]
SETTLE_SECONDS = 5
BOOT_TIMEOUT = 120


def _make_placeholder(path: pathlib.Path) -> None:
    try:
        import subprocess
        subprocess.run(['qemu-img', 'create', '-f', 'raw', str(path), '1M'],
                       check=True, capture_output=True)
    except Exception:  # noqa: BLE001
        if not path.exists():
            path.write_bytes(b'\0' * 4096)


def _daemon_paths(args: list[str], daemon_work: str) -> list[str]:
    return ['%s/%s' % (daemon_work.rstrip('/'), KERNEL) if a == KERNEL else a for a in args]


async def wait_console(step, console: pathlib.Path, wanted: str, poll: float = 1.0) -> None:
    while True:
        text = console.read_text(errors='replace') if console.exists() else ''
        if wanted in text:
            log_step('console said %r' % wanted)
            return
        step.note('waiting for %r; tail: %s' % (wanted, text[-200:].replace('\n', ' | ')))
        await step.sleep(poll)


async def run(vm: AsyncEasyVM, work: pathlib.Path) -> None:
    daemon_work = os.environ.get('EASYVM_DAEMON_WORK', '/work')
    console = work / 'console.log'
    for name in NEEDS:
        if not (work / name).exists():
            raise SystemExit('no %s in %s - the assets pull step must run first' % (name, work))
    _make_placeholder(work / DISK)
    try:
        console.unlink()
    except FileNotFoundError:
        pass
    log_step('boot the wasm-baremetal unikernel', '%s over %s (no disk)' % (KERNEL, DISK))
    async with budget(BOOT_TIMEOUT, 'boot the unikernel') as step:
        await vm.launch(disk=str(work / DISK),
                        args=_daemon_paths(ARGS, daemon_work),
                        overlay=False, timeout_sec=BOOT_TIMEOUT)
        step.note('qemu answered')
    for wanted, seconds in WAITS:
        async with budget(seconds, 'the console says %r' % wanted) as step:
            await wait_console(step, console, wanted)
    async with budget(SETTLE_SECONDS + 5, 'sit at the console') as step:
        await step.sleep(SETTLE_SECONDS)
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass
