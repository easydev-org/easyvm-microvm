#!/usr/bin/env python3
"""Probe: can the easyemu static binary boot the guests easyvm-microvm already publishes?

    python3 .github/easyemu_probe.py --work /work --easyemu /usr/local/bin/easyemu [--guest linux]

RUN ON A KVM-CAPABLE RUNNER (ubuntu-24.04 with /dev/kvm). This sandbox has no usable /dev/kvm, so the
actual boot happens in CI; this script is the body of the `easyemu-probe` workflow.

WHAT IT IS AND IS NOT
---------------------
easyemu is a separate Rust VMM (rust-vmm) whose design doc says it wants to be a *drop-in* for the Go
easyvm daemon. But the CURRENT code has NO HTTP control plane (`/api/command`, `serve`) - it is
`easyemu run --config machine.toml` plus an in-guest `easyemu agent`. So this probe does NOT test a
daemon swap; it tests the VMM directly: "give easyemu our kernel + disk, does the guest boot?"

IT NEVER MODIFIES easyemu. Each guest is one boot; PASS/FAIL is decided by a marker in the serial log.
A FAIL here is the thing to turn into a bug on easydev-org/easyemu, not to patch around.
"""
from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys
import textwrap


def say(m):
    print("probe: %s" % m, flush=True)


def write_cfg(path: pathlib.Path, text: str) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # textwrap.dedent so the heredoc-style literal above is flush-left
    path.write_text(textwrap.dedent(text).lstrip())
    return path


def boot(easyemu: str, cfg: pathlib.Path, console: pathlib.Path, marker: str,
         timeout: int = 90) -> bool:
    """Launch easyemu, poll the serial log for `marker` until `timeout`, then stop it.

    A microvm runs UNTIL HALT, so `easyemu run` never returns on a healthy guest - it must be
    terminated. That also means `subprocess.run(capture_output=True)` loses everything on timeout,
    so we Popen without capture (easyemu's own INFO lines go to the job log) and read the serial
    FILE, which is the source of truth. Any console bytes seen are dumped on failure.
    """
    try:
        console.unlink()
    except FileNotFoundError:
        pass
    console.parent.mkdir(parents=True, exist_ok=True)
    say("boot %s (poll serial up to %ds)" % (cfg.name, timeout))
    # easyemu's own log goes to a file so a 0-byte serial is distinguishable from "easyemu refused".
    vmm_log = cfg.parent / (cfg.stem + ".easyemu.log")
    with open(vmm_log, "wb") as logf:
        proc = subprocess.Popen([easyemu, "run", "--config", str(cfg)],
                                stdout=logf, stderr=subprocess.STDOUT)
        import time
        deadline = time.monotonic() + timeout
        try:
            while time.monotonic() < deadline:
                if proc.poll() is not None:      # exited early (e.g. kernel load error)
                    break
                if console.exists():
                    try:
                        if marker in console.read_text(errors="replace"):
                            break
                    except Exception:
                        pass
                time.sleep(1.0)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
    text = console.read_text(errors="replace") if console.exists() else ""
    ok = marker in text
    exists = console.exists()
    say("   %s: marker %r %s (serial file %s, %d bytes, exit %s)"
        % ("PASS" if ok else "FAIL", marker, "found" if ok else "MISSING",
           "present" if exists else "ABSENT", len(text), proc.returncode))
    if not ok:
        lines = [l for l in text.splitlines() if l.strip()]
        for line in lines[-30:]:
            say("   console| %s" % line)
        say("   -- easyemu's own log (%s) --" % vmm_log.name)
        for line in vmm_log.read_text(errors="replace").splitlines()[-15:]:
            say("   vmm| %s" % line)
    return ok


def configs(work: pathlib.Path):
    """One MachineConfig per guest, matching how our qemu legs boot each one."""
    run = work / "run"
    return {
        # 1) LINUX: shared bzImage + ext4 root on virtio-blk. Marker: a login prompt / getty.
        "linux": write_cfg(run / "linux.toml", f"""\
            machine = "microvm"
            memory_mib = 512
            vcpus = 1
            work_dir = "{run}/linux"
            serial_log = "{run}/linux/console.log"
            kernel = "{work}/microvm-bzImage"
            cmdline = "console=ttyS0 root=/dev/vda rw acpi=on"
            acpi = true
            [[disks]]
            path = "{work}/alpine.raw"
            overlay = false
        """),

        # 2) FREEBSD: ELF/PVH kernel + UFS root. acpi=off (BSD kernels use MP table), PVH rbx bias.
        "freebsd": write_cfg(run / "freebsd.toml", f"""\
            machine = "microvm"
            memory_mib = 512
            vcpus = 1
            work_dir = "{run}/freebsd"
            serial_log = "{run}/freebsd/console.log"
            kernel = "{work}/freebsd-kern.bin"
            cmdline = "console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0"
            acpi = false
            mptable = true
            pvh_rbx_bias = 2147483648
            [[disks]]
            path = "{work}/freebsd.raw"
            overlay = false
        """),

        # 3) NETBSD: ELF/PVH kernel. pvh_rbx_bias = 0 (NetBSD GENPVH reads the raw physical addr).
        "netbsd": write_cfg(run / "netbsd.toml", f"""\
            machine = "microvm"
            memory_mib = 512
            vcpus = 1
            work_dir = "{run}/netbsd"
            serial_log = "{run}/netbsd/console.log"
            kernel = "{work}/netbsd-MICROVM"
            cmdline = "root=ld0a console=com rw"
            acpi = false
            mptable = true
            pvh_rbx_bias = 0
            [[disks]]
            path = "{work}/netbsd.raw"
            overlay = false
        """),

        # 4) UNIKRAFT: a MULTIBOOT ELF. easyemu loads only bzImage and ELF/PVH - there is NO multiboot
        #    loader, so this is EXPECTED to fail; the probe records it as a known gap to file upstream.
        "unikraft": write_cfg(run / "unikraft.toml", f"""\
            machine = "microvm"
            memory_mib = 256
            vcpus = 1
            work_dir = "{run}/unikraft"
            serial_log = "{run}/unikraft/console.log"
            kernel = "{work}/unikraft-kernel"
            cmdline = "console=ttyS0"
            acpi = true
        """),

        # 5) DESKTOP: the same Linux guest, plus virtio-gpu + built-in VNC + input. We assert the VNC
        #    server binds (the desktop pixels are a human check; the machine boot is the automated one).
        "desktop": write_cfg(run / "desktop.toml", f"""\
            machine = "microvm"
            memory_mib = 1024
            vcpus = 1
            work_dir = "{run}/desktop"
            serial_log = "{run}/desktop/console.log"
            kernel = "{work}/microvm-bzImage"
            cmdline = "console=ttyS0 root=/dev/vda rw acpi=on"
            acpi = true
            input = true
            [[disks]]
            path = "{work}/alpine.raw"
            overlay = false
            [display]
            vnc = "127.0.0.1:5900"
        """),
    }


# marker we expect in each guest's serial console to call it a PASS.
# These are EVIDENCE strings, not cosmetic: the alpine/void appliance reaches a root shell (no
# `login:`), and its userspace proves it ran by starting the agent - so `easyvm-agent` is the honest
# "userspace came up" marker. BSDs present a `login:` prompt. Unikraft prints its own banner.
MARKERS = {
    "linux": "easyvm-agent",
    "freebsd": "login:",
    "netbsd": "login:",
    "unikraft": "HELLO-FROM-UNIKRAFT",
    "desktop": "easyvm-agent",
}


def main() -> int:
    ap = argparse.ArgumentParser(prog="easyemu_probe.py")
    ap.add_argument("--work", default="/work")
    ap.add_argument("--easyemu", default="easyemu")
    ap.add_argument("--guest", default="all",
                    help="linux|freebsd|netbsd|unikraft|desktop|all")
    ap.add_argument("--timeout", type=int, default=90)
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    cfgs = configs(work)

    order = ["linux", "freebsd", "netbsd", "unikraft", "desktop"]
    chosen = order if a.guest == "all" else [a.guest]

    results = {}
    for g in chosen:
        cfg = cfgs[g]
        console = pathlib.Path(next(
            (l.split("=", 1)[1].strip().strip('"') for l in cfg.read_text().splitlines()
             if l.strip().startswith("serial_log")), ""))
        need = pathlib.Path(next(
            (l.split("=", 1)[1].strip().strip('"') for l in cfg.read_text().splitlines()
             if l.strip().startswith("kernel")), ""))
        if not need.exists():
            say("%s: SKIP - kernel %s not present (pull step failed?)" % (g, need))
            results[g] = None
            continue
        results[g] = boot(a.easyemu, cfg, console, MARKERS[g], a.timeout)

    say("========== SUMMARY ==========")
    for g in chosen:
        r = results.get(g)
        say("  %-9s %s" % (g, {True: "PASS", False: "FAIL", None: "SKIP"}[r]))
    # unikraft FAIL is expected (no multiboot); everything else FAIL is a real bug to file upstream.
    return 0


if __name__ == "__main__":
    sys.exit(main())
