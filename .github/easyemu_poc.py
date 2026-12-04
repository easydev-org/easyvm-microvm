#!/usr/bin/env python3
"""PoC: prove easyemu replaces qemu+easyvm-daemon for ONE leg end to end, incl. the STRONG CHECK.

    python3 .github/easyemu_poc.py --work /work --easyemu /usr/local/bin/easyemu

Runs on a KVM runner with /dev/net/tun + CAP_NET_ADMIN. Phases:

  1. HOST NET: a bridge with 172.30.0.1/24 + a TAP on it. The guest image bakes a STATIC 172.30.0.2/24
     (gateway .1) and dials 172.30.0.1:47590 at boot (easyvm-agent -connect), so no DHCP is needed.
  2. BOOT with `easyemu serve --config ... --agent-listen 172.30.0.1:47590`: the reverse listener binds
     BEFORE the VM starts, so the guest's connect is accepted. The VM boots our published alpine disk.
  3. STRONG CHECK over the reverse channel: POST /api/command {command:agent, agent_path:/exec,
     agent_body:{sh:"id -un; uname -srm"}} and require exit 0 + real output. This is the SAME path the
     install stage uses, with NO sshd, NO qemu-guest-agent, NO listening port in the guest.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

BRIDGE = "br-ee0"
TAP = "ee0tap"
HOST_IP = "172.30.0.1"
DAEMON = "127.0.0.1:18080"


def say(m):
    print("poc: %s" % m, flush=True)


def sh(cmd, check=True):
    say("$ %s" % " ".join(cmd) if isinstance(cmd, list) else cmd)
    return subprocess.run(cmd, check=check, shell=isinstance(cmd, str))


def net_up():
    # idempotent host side: bridge with 172.30.0.1/24, tap attached. CAP_NET_ADMIN required.
    subprocess.run(["ip", "link", "del", BRIDGE], check=False, capture_output=True)
    sh(["ip", "link", "add", "dev", BRIDGE, "type", "bridge"])
    sh(["ip", "link", "set", BRIDGE, "up"])
    sh(["ip", "addr", "add", f"{HOST_IP}/24", "dev", BRIDGE])
    subprocess.run(["ip", "link", "del", TAP], check=False, capture_output=True)
    sh(["ip", "tuntap", "add", "dev", TAP, "mode", "tap", "user", str(os.getuid())])
    sh(["ip", "link", "set", TAP, "master", BRIDGE])
    sh(["ip", "link", "set", TAP, "up"])


def net_down():
    subprocess.run(["ip", "link", "del", TAP], check=False, capture_output=True)
    subprocess.run(["ip", "link", "del", BRIDGE], check=False, capture_output=True)


def write_cfg(work: pathlib.Path) -> pathlib.Path:
    cfg = work / "run" / "alpine.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        'machine = "microvm"\n'
        'memory_mib = 512\n'
        'vcpus = 1\n'
        f'work_dir = "{work}/run/alpine"\n'
        f'serial_log = "{work}/run/alpine/console.log"\n'
        f'kernel = "{work}/microvm-bzImage"\n'
        'cmdline = "console=ttyS0 root=/dev/vda rw acpi=on"\n'
        'acpi = true\n'
        '[[disks]]\n'
        f'path = "{work}/alpine.raw"\n'
        'overlay = false\n'
        '[net]\n'
        f'tap = "{TAP}"\n'
        'up = true\n'
    )
    return cfg


def api(body, timeout=30):
    req = urllib.request.Request("http://" + DAEMON + "/api/command",
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def wait_state(timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen("http://" + DAEMON + "/api/state", timeout=5) as r:
                st = json.loads(r.read())
            if st.get("status"):
                return st
        except Exception:
            pass
        time.sleep(1)
    return None


def wait_agent(timeout):
    """Poll the reverse channel until an /exec succeeds (the guest dials out, then answers)."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            ans = api({"command": "agent", "agent_path": "/exec",
                       "agent_body": json.dumps({"sh": "id -un; uname -srm"}),
                       "timeout_sec": 30}, timeout=60)
            last = ans
            if ans.get("ok") and int(ans.get("status", 1)) == 0 and (ans.get("output") or "").strip():
                return ans
        except Exception as e:
            last = str(e)
        time.sleep(5)
    say("   last agent answer: %r" % (last,))
    return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", default="/work")
    ap.add_argument("--easyemu", default="easyemu")
    ap.add_argument("--boot-timeout", type=int, default=300)
    a = ap.parse_args()
    work = pathlib.Path(a.work)

    for f in ["microvm-bzImage", "alpine.raw"]:
        if not (work / f).exists():
            say("missing %s - pull it first" % f)
            return 2

    cfg = write_cfg(work)
    (work / "run" / "alpine").mkdir(parents=True, exist_ok=True)
    console = work / "run" / "alpine" / "console.log"
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    net_up()
    log = open(work / "run" / "alpine" / "serve.log", "wb")
    say("easyemu serve --agent-listen %s:47590 (reverse agent listener)" % HOST_IP)
    proc = subprocess.Popen(
        [a.easyemu, "serve", "--config", str(cfg), "--listen", DAEMON,
         "--agent-listen", f"{HOST_IP}:47590"],
        stdout=log, stderr=subprocess.STDOUT)
    ok = False
    try:
        st = wait_state(a.boot_timeout)
        say("state: %s" % json.dumps(st))
        if not st:
            say("FAIL: daemon never reached a running state")
            return 1
        # console marker: userspace came up
        deadline = time.monotonic() + a.boot_timeout
        while time.monotonic() < deadline:
            if console.exists() and "easyvm-agent" in console.read_text(errors="replace"):
                say("console: reached userspace (easyvm-agent started)")
                break
            time.sleep(2)
        say("STRONG CHECK over the reverse channel (no ssh, no qga, no guest listener)…")
        ans = wait_agent(a.boot_timeout)
        if ans:
            say("STRONG CHECK PASS: status=%s output=%r" % (ans.get("status"), ans.get("output")))
            ok = True
        else:
            say("STRONG CHECK FAIL: agent never answered over -connect")
        try:
            api({"command": "stop"}, timeout=10)
        except Exception:
            pass
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        log.close()
        net_down()

    say("RESULT: %s" % ("PASS - easyemu boots + runs a command via the reverse agent" if ok else "FAIL"))
    if not ok:
        say("---- serial tail ----")
        if console.exists():
            for l in console.read_text(errors="replace").splitlines()[-25:]:
                say("  console| %s" % l)
        say("---- serve log tail ----")
        try:
            for l in (work / "run" / "alpine" / "serve.log").read_text(errors="replace").splitlines()[-25:]:
                say("  serve| %s" % l)
        except Exception:
            pass
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
