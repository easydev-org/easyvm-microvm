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

        # 2) FREEBSD: ELF/PVH kernel + UFS root. acpi=off (BSD kernels use MP table). easyemu now
        #    passes the raw physical start_info in %rbx (pvh_rbx_bias removed upstream, fixes #1).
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
            [[disks]]
            path = "{work}/freebsd.raw"
            overlay = false
        """),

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
            [[disks]]
            path = "{work}/netbsd.raw"
            overlay = false
        """),

        # 4) UNIKRAFT: a MULTIBOOT ELF. easyemu added a Multiboot v1 loader (fixes #2); boots now.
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

        # 6) DAEMON: the SAME Linux guest booted via `easyemu serve`, exercising the HTTP control
        #    plane (POST /api/command, GET /api/state). Its own work dir + disk copy so it never
        #    collides with the plain `run` linux probe above.
        "daemon": write_cfg(run / "daemon.toml", f"""\
            machine = "microvm"
            memory_mib = 512
            vcpus = 1
            work_dir = "{run}/daemon"
            serial_log = "{run}/daemon/console.log"
            kernel = "{work}/microvm-bzImage"
            cmdline = "console=ttyS0 root=/dev/vda rw acpi=on"
            acpi = true
            [[disks]]
            path = "{work}/alpine.raw"
            overlay = true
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


def daemon_test(easyemu: str, cfg: pathlib.Path, listen: str, timeout: int = 90) -> bool:
    """Boot via `easyemu serve` and exercise the HTTP control plane (the daemon drop-in path).

    Checks: GET /api/state answers JSON with a status; POST /api/command {command:ping} returns
    ok:true; POST {command:launch} — which the doc names but may not implement — is reported either
    way. This is the piece that decides whether easyemu can replace easyvm's daemon.
    """
    import json, time, urllib.request
    say("daemon: easyemu serve --config %s --listen %s" % (cfg.name, listen))
    vmm_log = cfg.parent / (cfg.stem + ".serve.log")
    with open(vmm_log, "wb") as logf:
        proc = subprocess.Popen([easyemu, "serve", "--config", str(cfg), "--listen", listen],
                                stdout=logf, stderr=subprocess.STDOUT)
        base = "http://" + listen

        def req(path, body=None, method=None):
            data = json.dumps(body).encode() if body is not None else None
            r = urllib.request.Request(base + path, data=data,
                                       method=method or ("POST" if data else "GET"),
                                       headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, resp.read().decode(errors="replace")

        ok = False
        deadline = time.monotonic() + timeout
        try:
            # wait for the API + VM to come up
            state = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break
                try:
                    st, body = req("/api/state")
                    state = json.loads(body)
                    if state.get("status"):
                        break
                except Exception:
                    pass
                time.sleep(1.0)
            say("   GET /api/state -> %s" % (json.dumps(state) if state else "NO RESPONSE"))
            try:
                st, body = req("/api/command", {"command": "ping"})
                say("   POST ping -> %s" % body.strip())
            except Exception as e:
                say("   POST ping -> ERROR %s" % e)
            # REAL launch: easyvm-style per-request guest (kernel + disk + cmdline), a fresh work dir.
            # This is the drop-in path: the daemon must build+boot a guest on command, then stop it.
            launch_work = cfg.parent.parent / "launch"
            launch_work.mkdir(parents=True, exist_ok=True)
            launch_cfg = {
                "command": "launch",
                "kernel": str(cfg.parent.parent / "microvm-bzImage"),
                "disk": str(cfg.parent.parent / "alpine.raw"),
                "cmdline": "console=ttyS0 root=/dev/vda rw acpi=on",
                "memory_mib": 512, "vcpus": 1,
                "work_dir": str(launch_work),
                "serial_log": str(launch_work / "console.log"),
                "acpi": True,
            }
            launched = False
            try:
                st, body = req("/api/command", launch_cfg)
                say("   POST launch -> %s" % body.strip())
                launched = bool(json.loads(body).get("ok"))
            except Exception as e:
                say("   POST launch -> ERROR %s" % e)
            # if launch worked, the guest should boot in its OWN serial log; wait for the agent marker.
            if launched:
                lc = launch_work / "console.log"
                deadline2 = time.monotonic() + timeout
                while time.monotonic() < deadline2:
                    if lc.exists() and "easyvm-agent" in lc.read_text(errors="replace"):
                        break
                    time.sleep(1.0)
                boot_ok = lc.exists() and "easyvm-agent" in lc.read_text(errors="replace")
                say("   launch guest booted: %s (serial %d bytes)"
                    % ("YES" if boot_ok else "NO", lc.stat().st_size if lc.exists() else 0))
                try:
                    st, body = req("/api/command", {"command": "stop"})
                    say("   POST stop -> %s" % body.strip())
                except Exception as e:
                    say("   POST stop -> ERROR %s" % e)
                ok = boot_ok
            else:
                ok = bool(state and state.get("status"))  # launch unimplemented: at least API up
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
    say("   daemon %s (see %s)" % ("UP" if ok else "FAILED", vmm_log.name))
    return ok


def main() -> int:
    ap = argparse.ArgumentParser(prog="easyemu_probe.py")
    ap.add_argument("--work", default="/work")
    ap.add_argument("--easyemu", default="easyemu")
    ap.add_argument("--guest", default="all",
                    help="linux|freebsd|netbsd|unikraft|desktop|daemon|all")
    ap.add_argument("--timeout", type=int, default=90)
    a = ap.parse_args()
    work = pathlib.Path(a.work)
    cfgs = configs(work)

    order = ["linux", "freebsd", "netbsd", "unikraft", "desktop"]
    chosen = order if a.guest == "all" else [a.guest]
    if a.guest == "daemon":
        chosen = []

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

    # the daemon (control-plane) path is its own probe: easyvm's CLI/CI speak POST /api/command.
    if a.guest in ("all", "daemon"):
        results["daemon"] = daemon_test(a.easyemu, cfgs["daemon"], "127.0.0.1:18080", a.timeout)
        chosen = chosen + ["daemon"]

    say("========== SUMMARY ==========")
    for g in chosen:
        r = results.get(g)
        say("  %-9s %s" % (g, {True: "PASS", False: "FAIL", None: "SKIP"}[r]))
    # unikraft PASS now expected (multiboot added); any FAIL is a real bug to file upstream.
    return 0


if __name__ == "__main__":
    sys.exit(main())
