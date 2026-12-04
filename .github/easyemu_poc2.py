#!/usr/bin/env python3
"""PoC v2: drive easyemu through the `easyemu_launch.EasyemuVM` shim (the same API the walks use).

This is the seam the batch migration will use: `launch(disk, args=<qemu argv>)`, `exec_agent(...)`,
`stop()`. It boots our published alpine disk with the REAL argv from the walk, and proves the strong
check runs over the reverse channel. If this passes, swapping a walk's import to the shim is enough.
"""
from __future__ import annotations

import argparse
import asyncio
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import easyemu_launch as E


def say(m):
    print("poc2: %s" % m, flush=True)


# the alpine walk's argv (same shape as prepare/alpine-minimal/walkthrough.py ARGS)
ARGS = [
    "-machine", "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off",
    "-cpu", "Skylake-Client-v4", "-smp", "1", "-m", "512",
    "-serial", "file:console.log",
    "-drive", "file=alpine.raw,if=none,format=raw,discard=unmap,id=target",
    "-device", "virtio-blk-device,drive=target",
    "-netdev", "tap,id=net0,ifname=ee0tap,script=no,downscript=no",
    "-device", "virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01",
    "-kernel", "microvm-bzImage",
    "-append", "console=ttyS0 root=/dev/vda rw acpi=on",
]


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/work")
    ap.add_argument("--easyemu", default="/usr/local/bin/easyemu")
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    for f in ("microvm-bzImage", "alpine.raw"):
        if not (work / f).exists():
            say("missing %s" % f); return 2

    # Resolve the files the argv names to ABSOLUTE paths (easyemu opens them relative to its cwd).
    def _abs(a: str) -> str:
        if a in ("microvm-bzImage", "alpine.raw"):
            return str(work / a)
        if a.startswith("file="):
            fpath = a[5:].split(",")[0]
            if fpath in ("microvm-bzImage", "alpine.raw"):
                return "file=" + str(work / fpath) + a[5 + len(fpath):]
        return a
    args = [_abs(x) for x in ARGS]
    vm = E.EasyemuVM("http://127.0.0.1:18080", easyemu=a.easyemu, work=str(work / "shim"))
    ok = False
    try:
        st = await vm.launch(disk=str(work / "alpine.raw"), args=args, overlay=False, timeout_sec=300)
        say("launched: %s" % st)
        # wait for userspace in the console, then strong-check over the reverse channel
        console = work / "shim" / "console.log"
        import time
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            if console.exists() and "easyvm-agent" in console.read_text(errors="replace"):
                break
            await asyncio.sleep(2)
        say("console reached userspace")
        deadline = time.monotonic() + 300
        res = None
        while time.monotonic() < deadline:
            try:
                code, out = await vm.exec_agent("id -un; uname -srm", timeout=60)
                if code == 0 and out.strip():
                    res = (code, out); break
            except Exception as e:
                say("agent retry: %s" % str(e)[:120])
            await asyncio.sleep(5)
        if res:
            say("STRONG CHECK PASS: status=%s output=%r" % res)
            ok = True
        else:
            say("STRONG CHECK FAIL")
    finally:
        try:
            await vm.stop()
        except Exception:
            pass
    say("RESULT: %s" % ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
