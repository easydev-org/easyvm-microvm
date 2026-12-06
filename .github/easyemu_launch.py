#!/usr/bin/env python3
"""easyemu_launch — a drop-in replacement for the `easyvm` daemon+client, backed by `easyemu serve`.

WHY THIS EXISTS
---------------
The walkthroughs and `agentdisk.build_and_boot` speak the easyvm daemon API through
`easyvm.asyncvm.AsyncEasyVM`: `launch(disk, args=<qemu argv>, overlay=...)`, `agent(path, body=...)`,
`stop()`, `state()`, `screenshot()`, `power()`, `snapshot()`. The old daemon ran **qemu** with that argv.
`easyemu` is a Rust rust-vmm VMM with its own `MachineConfig` (TOML) and a `serve` HTTP control plane
(`POST /api/command`, `GET /api/state`, `/api/screen.png`). It does NOT take a qemu argv faithfully
(it ignores `-netdev`, derives ACPI from a field not `-machine`), so we cannot just forward the argv.

This module is the seam. It:
  * parses the SAME `args` vector the walks already build (so a walk changes only its import + the
    daemon URL), translating `-kernel/-initrd/-append/-m/-smp/-drive file=/-machine …,acpi=on|off
    /-netdev tap,ifname=…/-device virtio-net…,-vnc …` into an easyemu `MachineConfig` TOML — the
    fields `translate_launch` drops (network, acpi) are handled HERE, correctly;
  * starts `easyemu serve --config <toml> --listen <api> --agent-listen <bridge-ip>:47590` (the
    reverse listener the connect-only easyvm-agent dials out to);
  * exposes async methods shaped like `AsyncEasyVM` (`launch/agent/stop/state/screenshot/...`) that hit
    easyemu's `/api/command` with the field names easyemu reads (`agent_path`/`agent_body`).

The guest is NOT changed: it bakes a static 172.30.0.2/24 + `easyvm-agent -connect 172.30.0.1:47590`,
so on a real host TAP on a bridge with 172.30.0.1/24 the connect is accepted by `--agent-listen`.
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import time
import urllib.request

AGENT_PORT = 47590
BRIDGE_IP = "172.30.0.1"        # the address the guest dials (agentboot.AGENT_CONNECT is 172.30.0.1:47590)
BRIDGE = "br-ee0"
TAP = "ee0tap"


def _need(v, msg):
    if v is None:
        raise SystemExit("easyemu_launch: %s" % msg)
    return v


def parse_qemu_argv(args: list[str]) -> dict:
    """Turn the walks' qemu argv into structured fields for an easyemu MachineConfig."""
    f = {"kernel": None, "initrd": None, "cmdline": None, "mem": 512, "smp": 1,
         "disk": None, "acpi": True, "tap": None, "mac": None, "vnc": None, "display": False,
         "has_nic": False}
    i = 0
    while i < len(args):
        a = args[i]
        nxt = args[i + 1] if i + 1 < len(args) else None
        if a == "-kernel":
            f["kernel"] = nxt; i += 2; continue
        if a in ("-initrd", "-initrd-file"):
            f["initrd"] = nxt; i += 2; continue
        if a == "-append":
            f["cmdline"] = nxt; i += 2; continue
        if a == "-m":
            try: f["mem"] = int(str(nxt).rstrip("Mm"))
            except Exception: pass
            i += 2; continue
        if a == "-smp":
            try: f["smp"] = int(str(nxt).split(",")[0])
            except Exception: pass
            i += 2; continue
        if a == "-machine":
            spec = nxt or ""
            if "acpi=off" in spec: f["acpi"] = False
            i += 2; continue
        if a in ("-drive", "-hda", "-blockdev"):
            spec = nxt or ""
            for kv in spec.split(","):
                if kv.startswith("file="):
                    f["disk"] = kv[5:]
            if a == "-hda" and nxt and not f["disk"]:
                f["disk"] = nxt
            i += 2; continue
        if a == "-netdev":
            spec = nxt or ""
            if spec.startswith("tap"):
                for kv in spec.split(","):
                    if kv.startswith("ifname="): f["tap"] = kv[7:]
            i += 2; continue
        if a == "-device":
            spec = nxt or ""
            if "virtio-net" in spec:
                f["has_nic"] = True
                for kv in spec.split(","):
                    if kv.startswith("mac="): f["mac"] = kv[4:]
            if "virtio-gpu" in spec or "virtio-vga" in spec:
                f["display"] = True
            i += 2; continue
        if a == "-vnc":
            f["vnc"] = nxt; i += 2; continue
        i += 1
    # Diagnostic/override hooks (probe only): force vCPU count; append a virtio_mmio.device hint.
    _smp = os.environ.get("EASYEMU_SMP")
    if _smp:
        try: f["smp"] = int(_smp)
        except ValueError: pass
    _hint = os.environ.get("EASYEMU_VIRTIO_HINT")
    if _hint:
        f["cmdline"] = ((f["cmdline"] or "") + " " + _hint).strip()
    return f


def toml_config(f: dict, *, work_dir: str, serial_log: str) -> str:
    """Render a MachineConfig TOML. Network/acpi are set from the parsed argv (easyemu's own
    translate_launch ignores -netdev and derives acpi from a field, so we do it here)."""
    lines = ['machine = "microvm"',
             "memory_mib = %d" % f["mem"],
             "vcpus = %d" % max(1, f["smp"]),
             'work_dir = "%s"' % work_dir,
             'serial_log = "%s"' % serial_log,
             'kernel = "%s"' % _need(f["kernel"], "argv has no -kernel")]
    if f["initrd"]:
        lines.append('initrd = "%s"' % f["initrd"])
    if f["cmdline"] is not None:
        lines.append('cmdline = "%s"' % f["cmdline"])
    lines.append("acpi = %s" % ("true" if f["acpi"] else "false"))
    if not f["acpi"]:
        lines.append("mptable = true")
    if f["display"]:
        lines.append("input = true")
    if f["disk"]:
        lines.append("[[disks]]")
        lines.append('path = "%s"' % f["disk"])
        lines.append("overlay = false")
    if f["tap"]:
        lines.append("[net]")
        lines.append('tap = "%s"' % f["tap"])
        lines.append("up = true")
        if f["mac"]:
            lines.append('mac = "%s"' % f["mac"])
    if f["display"] or f["vnc"]:
        lines.append("[display]")
        lines.append('vnc = "%s"' % (f["vnc"] or "127.0.0.1:5900"))
    return "\n".join(lines) + "\n"


def net_up(tap: str = TAP):
    """Host side: a bridge with 172.30.0.1/24 (the guest's baked gateway + agent target) and a TAP.

    Optional DHCP: if `dnsmasq` is installed, serve DHCP on the bridge so a guest that uses DHCP for
    its address (NixOS networkd; the others bake a static 172.30.0.2 and ignore it) gets a lease from
    the same 172.30.0.0/24. Mirrors easyemu's own scripts/net-up.sh.
    """
    for cmd in (["ip", "link", "del", BRIDGE],):
        subprocess.run(cmd, capture_output=True, check=False)
    subprocess.run(["ip", "link", "add", "dev", BRIDGE, "type", "bridge"], check=False, capture_output=True)
    subprocess.run(["ip", "link", "set", BRIDGE, "up"], check=True)
    subprocess.run(["ip", "addr", "add", f"{BRIDGE_IP}/24", "dev", BRIDGE], check=False, capture_output=True)
    subprocess.run(["ip", "link", "del", tap], capture_output=True, check=False)
    subprocess.run(["ip", "tuntap", "add", "dev", tap, "mode", "tap", "user", str(os.getuid())],
                   check=True)
    subprocess.run(["ip", "link", "set", tap, "master", BRIDGE], check=True)
    subprocess.run(["ip", "link", "set", tap, "up"], check=True)
    # DHCP for guests that ask for it (NixOS). Best-effort: a guest with a static IP works without it.
    if shutil.which("dnsmasq"):
        conf = pathlib.Path("/tmp/ee-dnsmasq.conf")
        conf.write_text("interface=%s\nbind-dynamic\nport=0\n"
                        "dhcp-range=172.30.0.100,172.30.0.150,255.255.255.0,2h\n"
                        "dhcp-option=3,%s\ndhcp-option=6,%s\n" % (BRIDGE, BRIDGE_IP, BRIDGE_IP))
        net_down(bring_down_bridge=False)  # kill a stale dnsmasq only
        pid = subprocess.run(["dnsmasq", "-C", str(conf), "--pid-file=/tmp/ee-dnsmasq.pid",
                              "--log-facility=/tmp/ee-dnsmasq.log"], capture_output=True)
        if pid.returncode == 0:
            print("easyemu_launch: dnsmasq DHCP on %s" % BRIDGE, flush=True)


def net_down(tap: str = TAP, bring_down_bridge: bool = True):
    try:
        p = pathlib.Path("/tmp/ee-dnsmasq.pid")
        if p.exists():
            subprocess.run(["kill", p.read_text().strip()], capture_output=True)
            p.unlink()
    except Exception:
        pass
    subprocess.run(["ip", "link", "del", tap], capture_output=True, check=False)
    if bring_down_bridge:
        subprocess.run(["ip", "link", "del", BRIDGE], capture_output=True, check=False)


class EasyemuVM:
    """Async client shaped like `easyvm.asyncvm.AsyncEasyVM`, backed by `easyemu serve`.

    The daemon is started lazily by the first `launch()` (so a walk that never boots, e.g. a
    prepare-only path, costs nothing). `launch(disk, args)` parses `args` into a MachineConfig and
    (re)starts the VM via easyemu's `serve` (one VM per process today — a `launch` on an already-running
    instance stops the old and starts the new). `agent(path, body)` runs the reverse-channel op.
    """

    def __init__(self, daemon_url: str, *, easyemu: str | None = None, work: str = "/tmp/easyemu-walk",
                 agent_listen: str | None = None):
        self.base = daemon_url.rstrip("/")
        self.easyemu = easyemu or os.environ.get("EASYEMU_BIN", "/usr/local/bin/easyemu")
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.agent_listen = agent_listen or ("%s:%d" % (BRIDGE_IP, AGENT_PORT))
        self._proc: subprocess.Popen | None = None
        self._net = False

    # ---- HTTP (sync, run in a thread) ------------------------------------------------
    def _post_sync(self, payload: dict, timeout: float) -> dict:
        req = urllib.request.Request(self.base + "/api/command",
                                     data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return json.loads(e.read() or b"{}")

    async def _post(self, payload: dict, timeout: float = 60.0) -> dict:
        return await asyncio.to_thread(self._post_sync, payload, timeout)

    def remote_path(self, path: str) -> str:
        """The daemon and the client share one work directory (CI puts both in the same container on
        $RUNNER_TEMP/ee), so the walk's path is already valid where the daemon writes. Kept as a named
        hook because the easyvm client has one, and a future split would translate here."""
        return str(path)

    def _wait_up_sync(self, deadline: float) -> dict:
        last = {}
        while time.monotonic() < deadline:
            if self._proc and self._proc.poll() is not None:
                tail = ""
                try:
                    tail = (self.work / "serve.log").read_text(errors="replace")[-1500:]
                except Exception:
                    pass
                raise SystemExit("easyemu serve exited early (see %s):\n%s" % (self.work / "serve.log", tail))
            try:
                with urllib.request.urlopen(self.base + "/api/state", timeout=3) as r:
                    last = json.loads(r.read() or b"{}")
                if last.get("status"):
                    return last
            except Exception:
                pass
            time.sleep(0.5)
        raise SystemExit("easyemu serve never reached a running state: %r" % last)

    def _start_sync(self, args: list[str], disk: str, timeout: float) -> dict:
        f = parse_qemu_argv(args)
        # The explicit `disk` arg (a daemon-absolute path) wins over the argv's possibly-relative
        # `-drive file=`; and any relative kernel/initrd/disk is resolved against the work dir, since
        # easyemu opens them relative to ITS cwd (the walks spell files relative to /work).
        if disk:
            f["disk"] = disk
        for k in ("kernel", "initrd", "disk"):
            v = f.get(k)
            if v and not os.path.isabs(v):
                f[k] = str(self.work / v)
        # THE GUEST NEEDS A REAL TAP ON A BRIDGE WITH 172.30.0.1 TO REACH ITS AGENT TARGET. The walk's
        # argv names the tap (e.g. ifname=qemutap0); create that exact interface on our bridge (which
        # carries 172.30.0.1) so the baked static 172.30.0.2/24 guest can dial out and be accepted.
        # EASYEMU_NO_TAP=1 skips net entirely (diagnosis: does a guest boot without the TAP?).
        want_net = f.get("has_nic") and os.environ.get("EASYEMU_NO_TAP") != "1"
        if want_net:
            net_up(f["tap"] or TAP)
            self._net = True
            f["tap"] = f["tap"] or TAP
        else:
            f["tap"] = None
        cfg = self.work / "machine.toml"
        serial = self.work / "console.log"
        cfg.write_text(toml_config(f, work_dir=str(self.work / "run"), serial_log=str(serial)))
        try:
            serial.unlink()
        except FileNotFoundError:
            pass
        self._stop_sync()
        log = open(self.work / "serve.log", "wb")
        argv = [self.easyemu, "serve", "--config", str(cfg),
                "--listen", self.base.replace("http://", "")]
        if self._net:
            argv += ["--agent-listen", self.agent_listen]
        self._proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
        self._proc._log = log  # keep the handle
        return self._wait_up_sync(time.monotonic() + timeout)

    def _stop_sync(self):
        if self._proc and self._proc.poll() is None:
            try:
                self._post_sync({"command": "stop"}, 10)
            except Exception:
                pass
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        if getattr(self._proc, "_log", None):
            try: self._proc._log.close()
            except Exception: pass
        self._proc = None

    # ---- AsyncEasyVM-shaped API ------------------------------------------------------
    async def launch(self, disk: str, args: list[str], overlay: bool = False,
                     timeout_sec: float = 120, **_ignored) -> dict:
        return await asyncio.to_thread(self._start_sync, list(args), disk, float(timeout_sec))

    async def state(self) -> dict:
        return await self._post({"command": "state"})

    async def stop(self) -> None:
        await asyncio.to_thread(self._stop_sync)
        if self._net:
            net_down(); self._net = False

    async def agent(self, path: str, *, body=None, token: str = "", timeout: float = 120) -> dict:
        """Run an agent op over the reverse channel. easyemu reads `agent_path`/`agent_body`."""
        doc = {"command": "agent", "agent_path": path, "timeout_sec": int(timeout)}
        if body is not None:
            doc["agent_body"] = body if isinstance(body, str) else json.dumps(body)
        if token:
            doc["agent_token"] = token
        ans = await self._post(doc, timeout=timeout + 30)
        if not ans.get("ok"):
            raise RuntimeError(ans.get("error") or str(ans))
        return ans

    async def exec_agent(self, sh: str, *, timeout: float = 120) -> tuple[int, str]:
        """Convenience: run one shell line, return (exit_code, combined output)."""
        ans = await self.agent("/exec", body={"sh": sh}, timeout=timeout)
        return int(ans.get("status") or 0), ans.get("output") or ""

    async def screenshot(self, path: str | None = None, **_ignored):
        """The screen as an `easyvm.Frame`, because a walk does `frame.mean_brightness(...)` and
        `frame.brightness_spread(...)` on it. Returning raw PNG bytes made the desktop walks die with
        `AttributeError: 'bytes' object has no attribute 'mean_brightness'` right after the session
        came up. We fetch `/api/screen.png` (our VNC frame) and wrap it in the same Frame the easyvm
        client builds, so the walk's own assertions run unchanged."""
        def _get():
            with urllib.request.urlopen(self.base + "/api/screen.png", timeout=30) as r:
                return r.read()
        png = await asyncio.to_thread(_get)
        if path:
            pathlib.Path(path).write_bytes(png)
        from easyvm import Frame  # the client is installed in the walkthrough image
        # PNG IHDR: width is bytes 16..20, height 20..24 (big-endian).
        w = int.from_bytes(png[16:20], "big") if len(png) >= 24 else 0
        h = int.from_bytes(png[20:24], "big") if len(png) >= 24 else 0
        return Frame(png=png, width=w, height=h)

    # ---- desktop-recording surface (easy-hypervisor) --------------------------------------
    # Recording is real: easyvm-daemon samples the VNC framebuffer at `fps`, encodes H.264 with the
    # openh264 Rust crate, and muxes an MP4 with the mp4 crate — no external ffmpeg. This mirrors the
    # easyvm client: start says where, the daemon does the work, stop finalises the MP4 and reports it.
    async def start_recording(self, path: str, fps: int = 1, **_ignored) -> None:
        await self._post({"command": "startrecording", "path": self.remote_path(path),
                          "fps": int(fps) if fps else 1}, timeout=60.0)
        self._recording = path

    async def stop_recording(self):
        # The daemon writes the moov atom on stop; a longer recording takes a moment to finalise.
        from easyvm import Recording
        doc = await self._post({"command": "stoprecording"}, timeout=300.0)
        rec = doc.get("recording") or {}
        return Recording(path=rec.get("path", getattr(self, "_recording", "") or ""),
                         frames=int(rec.get("frames") or 0),
                         seconds=float(rec.get("seconds") or 0.0))

    async def wait_for(self, wanted, seconds, step=None) -> bool:
        # Poll the console log for a substring, mirroring the walkthrough helper.
        import time as _t
        deadline = _t.monotonic() + seconds
        log = self.work / "console.log"
        while _t.monotonic() < deadline:
            try:
                if wanted in log.read_text(errors="replace"):
                    return True
            except FileNotFoundError:
                pass
            await asyncio.sleep(1.0)
        return False

    async def power(self, action: str) -> None:
        await self._post({"command": action})

    async def snapshot(self):
        return await self._post({"command": "snapshot"})
