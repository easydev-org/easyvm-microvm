# THIS ARTIFACT: unikraft-minimal
# The body is unikraft-microvm/steps/console.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""unikraft-minimal — boot a real Unikraft unikernel on `-machine microvm` and assert on its console.

= WHAT IT IS ==========================================================================

A UNIKERNEL has no root filesystem, no userspace and no package manager: the "disk" is the kernel
image itself. `.github/unikraft.py` builds a pinned Unikraft (RELEASE-0.16.3) helloworld whose `kvm`
platform uses QEMU's MULTIBOOT loader - the one protocol `-machine microvm` accepts from Unikraft
(Lxboot is Firecracker-only; there is no PVH note). The image is booted with `-kernel` and talks on
the serial console.

= THE PLACEHOLDER DISK ===============================================================

The daemon's `launch` requires a `disk` FILE (it stats it and, if the argv names `-drive`, rewrites
it). A unikernel has no disk, so this leg gives a 1 MiB empty raw that the ARGV never references:
`ReplaceTargetDisk` only touches `-drive file=<disk>` tokens, and there are none, so the file is
inert. It exists only to satisfy `launch`.

= THE CHECK ==========================================================================

The unikernel prints `HELLO-FROM-UNIKRAFT` at boot. That string in `<work>/console.log` is the
evidence it truly booted: no ssh, no agent, no shell - a unikernel has none of those.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

KERNEL = 'unikraft-kernel'
DISK = 'unikraft-disk.raw'
NEEDS = [KERNEL]

MACHINE = 'microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off'
ARGS = ['-machine', MACHINE, '-cpu', 'Skylake-Client-v4', '-smp', '1', '-m', '256',
        '-kernel', KERNEL, '-append', 'console=ttyS0']
WAITS = [('HELLO-FROM-UNIKRAFT', 120)]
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
    out = []
    for a in args:
        if a == KERNEL:
            out.append('%s/%s' % (daemon_work.rstrip('/'), KERNEL))
        else:
            out.append(a)
    return out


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
    log_step('boot the unikernel', '%s over %s (no disk)' % (KERNEL, DISK))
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
