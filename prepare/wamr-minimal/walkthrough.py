# THIS ARTIFACT: wamr-minimal
# The body is wamr-microvm/steps/console.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""wamr-minimal — boot a real **WAMR-on-Unikraft** unikernel and run a complex `.wasm`, on `-machine microvm`.

= WHAT IT IS ==========================================================================

A Unikraft unikernel carrying **Intel/Bytecode-Alliance WAMR** (via the official `unikraft/lib-wamr`)
as its WebAssembly runtime - the production-shaped counterpart to the other wasm leg (`.github/wasm.py`,
which drops wasm3 on bare metal with no OS). `.github/wamr.py` builds a pinned Unikraft kernel and packs
the `.wasm` into a cpio initrd; this boots both and asserts on the serial console.

= THE TWO FILES, AND HOW THEY ARE DELIVERED ==========================================

    wamr-kernel        `-kernel`  - Unikraft's MULTIBOOT ELF (the only form `-machine microvm` loads)
    wamr-initrd.cpio   `-initrd`  - a cpio(newc) holding `/main.wasm`; libvfscore auto-mounts it on `/`

The kernel is told `-append /main.wasm`, which is the path the WAMR product-mini main opens and runs.

= THE CHECK ==========================================================================

The module computes `add(3,4)` (stored to and reloaded from linear memory) plus `fac(5)` = **127**, and
prints `WAMR-COMPLEX-OK 127` ONLY when the result is exactly 127 (otherwise `WAMR-COMPLEX-BAD`). So the
console marker is a genuine proof that function calls, a `br_if` loop, locals and memory load/store all
executed correctly under WAMR on the unikernel - not a fixed `Hello world` string.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

KERNEL = 'wamr-kernel'
INITRD = 'wamr-initrd.cpio'
DISK = 'wamr-disk.raw'
NEEDS = [KERNEL, INITRD]

MACHINE = 'microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off'
ARGS = ['-machine', MACHINE, '-cpu', 'Skylake-Client-v4', '-smp', '1', '-m', '256',
        '-kernel', KERNEL, '-initrd', INITRD, '-append', '/main.wasm']
# The marker ENCODES the computed value; 127 is the correct answer.
WAITS = [('WAMR-COMPLEX-OK 127', 120)]
SETTLE_SECONDS = 5
BOOT_TIMEOUT = 120
DISK_SIZE_MB = 1


def _make_placeholder(path: pathlib.Path) -> None:
    """A 1 MiB empty raw - satisfies `launch`'s disk stat; the ARGV has no `-drive` for it."""
    try:
        import subprocess
        subprocess.run(['qemu-img', 'create', '-f', 'raw', str(path), '1M'],
                       check=True, capture_output=True)
    except Exception:  # noqa: BLE001 - a plain file is enough
        if not path.exists():
            path.write_bytes(b'\0' * 4096)


def _daemon_paths(args: list[str], daemon_work: str) -> list[str]:
    base = daemon_work.rstrip('/')
    return ['%s/%s' % (base, a) if a in (KERNEL, INITRD) else a for a in args]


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
    log_step('boot the WAMR-on-Unikraft unikernel', '%s + %s over %s (no rootfs disk)'
             % (KERNEL, INITRD, DISK))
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
