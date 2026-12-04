#!/usr/bin/env python3
"""easyvm — inject easyvm-agent into a disk and drive it over HTTP, instead of fetch-a-script-and-run.

= WHAT THIS REPLACES ===================================================================

The old model: write `easyvm-bootstrap.sh` into the share; the guest's boot hook FETCHES it from the
bridge and runs it as one shell blob, signaling completion on the console. That needs the guest to
have a fetcher (curl/wget), needs the daemon's share server, and gives one big opaque failure.

The new model: put `easyvm-agent` (a static HTTP agent, easydev-org/easyvm-agent) INTO the disk with a
unit that starts it at boot; boot the disk; the HOST's python then calls the agent step by step over
HTTP and reads each step's output. The agent binary and the service are placed during the EDIT phase
(before the disk is sealed), so the running guest has them from the first second - no fetch, no share,
no network needed at boot beyond qemu's user-net port-forward the agent listens behind.

= THE STEPS ARE A LIST, NOT A BLOB =====================================================

The caller hands a list of shell lines (or argv). Each runs as its own `POST /exec`, and its
`{code,stdout,stderr}` is checked before the next - so a failure names the exact step, not "the
bootstrap failed". This is the "python calls the agent and gets output, line by line" model.

= TRANSPORT ============================================================================

qemu user-mode network forwards a host-local port to the agent's guest port:

    -netdev user,id=agentnet,hostfwd=tcp:127.0.0.1:<hostport>-:<agentport>
    -device virtio-net-device,netdev=agentnet

The forward binds 127.0.0.1 on the host, so only this process can reach the agent; `X-Agent-Token` is
defence in depth. No tap, no dnsmasq, no iptables, no guest DHCP configuration.
"""
from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import time
import urllib.error
import urllib.request

AGENT_BIN = "easyvm-agent"          # the filename the binary is installed under, inside the guest
AGENT_GUEST_PORT = 47590            # the daemon's reverse listener port (guest dials OUT to it)
AGENT_INSTALL = "/usr/local/bin/easyvm-agent"
# THE REVERSE CHANNEL: the guest DIALS the daemon's bridge listener; the daemon accepts. Nothing in
# the guest listens, so no sshd, no qemu-guest-agent and no inbound port are needed (NAT-only pipeline).
AGENT_CONNECT = "172.30.0.1:%d" % AGENT_GUEST_PORT


def say(msg: str) -> None:
    print("agentboot: %s" % msg, flush=True)


# ----------------------------------------------------------------------------- acquisition

def agent_binary(work: pathlib.Path, *, os_name: str = "linux", arch: str = "amd64") -> pathlib.Path:
    """The easyvm-agent binary for `os_name`, from <work> or pulled from its release.

    A BUILD FETCHES IT ONCE and caches it under <work>; the edit phase copies it into the disk tree.
    Pulled from the GitHub release of easydev-org/easyvm-agent (pure static binaries per platform).
    """
    dest = work / ("easyvm-agent-%s-%s" % (os_name, arch))
    if dest.exists():
        return dest
    url = ("https://github.com/easydev-org/easyvm-agent/releases/latest/download/"
           "easyvm-agent-%s-%s%s" % (os_name, arch, ".exe" if os_name == "windows" else ""))
    say("fetching %s" % url)
    req = urllib.request.Request(url, headers={"User-Agent": "easyvm-agentboot"})
    with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    dest.chmod(0o755)
    return dest


# ----------------------------------------------------------------------------- injection

def _write(path: pathlib.Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or path.exists():
        path.unlink()
    path.write_text(text)
    path.chmod(mode)


def inject(tree: pathlib.Path, *, family: str, binary: pathlib.Path,
           token: str = "", port: int = AGENT_GUEST_PORT) -> None:
    """Copy the agent binary into `tree` and install a unit/rc that starts it AS ROOT at boot.

    THE AGENT MUST BE ROOT AND MUST START AT BOOT: it runs mount/mkfs/newfs/zpool/chroot on the target
    disk. `family` picks the init:
        systemd  (linux)   /etc/systemd/system/easyvm-agent.service, enabled in multi-user.target
        rc       (bsd)     /etc/rc.local line (enabled by rc; runs as root)
    """
    # THE BINARY. Same path on every OS; `rc.local` and the unit both name it.
    bindst = tree / AGENT_INSTALL.lstrip("/")
    bindst.parent.mkdir(parents=True, exist_ok=True)
    bindst.write_bytes(binary.read_bytes())
    bindst.chmod(0o755)
    env = "AGENT_TOKEN=%s AGENT_PORT=%d" % (token, port)

    if family == "systemd":
        unit = (
            "[Unit]\nDescription=easyvm-agent - HTTP agent for host-side disk editing\n"
            "After=network.target\n\n"
            "[Service]\n# ROOT, ALWAYS: mount/mkfs/newfs/zpool/chroot on the target disk\n"
            "User=root\nEnvironment=%s\n"
            # BRING UP THE FIXED ADDRESS BEFORE STARTING: the host dials 172.30.0.2:47590, and
            # networkd does not always apply the static file on these minimal roots (MEASURED on
            # opensuse). Setting it here (root, idempotent) removes the dependence on networkd/DHCP.
            "ExecStartPre=/bin/sh -c 'IP=$(command -v ip || echo /sbin/ip); for i in /sys/class/net/*; do n=$(basename $i); [ $n = lo ] && continue; $IP link set $n up 2>/dev/null; $IP addr add 172.30.0.2/24 dev $n 2>/dev/null; $IP route add default via 172.30.0.1 dev $n 2>/dev/null; done'\n"
            "ExecStart=%s -connect %s\nRestart=always\nRestartSec=1\n\n"
            "[Install]\nWantedBy=multi-user.target\n" % (env, AGENT_INSTALL, AGENT_CONNECT))
        # THE UNIT GOES UNDER /etc/systemd/system - THE CANONICAL, ALWAYS-HONORED LOCATION =====
        #
        # MEASURED on debian-minimal 68013e3: the unit placed under
        # `/usr/local/lib/systemd/system/multi-user.target.wants` was NOT started - the guest booted
        # (network up, 172.30.0.2 answered) but nothing listened on the agent port. The `.wants`
        # directory under a /usr path is searched for UNIT FILES, but an enable symlink there is not
        # reliably honoured, and `/etc` is where every systemd distribution reads enables from. These
        # are plain systemd LXC roots (debian/ubuntu/fedora/opensuse/arch - not nixos), so /etc works.
        unitdir = tree / "etc/systemd/system"
        unit_rel = "/etc/systemd/system/easyvm-agent.service"
        _write(unitdir / "easyvm-agent.service", unit)
        wants = unitdir / "multi-user.target.wants"
        wants.mkdir(parents=True, exist_ok=True)
        link = wants / "easyvm-agent.service"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to(unit_rel)
        say("injected easyvm-agent.service under /etc/systemd/system (canonical)")
    elif family == "rc":
        # FreeBSD/NetBSD: rc.local runs as root after the network; bring up the fixed address, then
        # start the agent in the background. The address is set here too (belt-and-suspenders with
        # rc.conf's ifconfig_*), because rc.local is the one hook both BSDs always run.
        #
        # = INJECT RIGHT AFTER THE SHEBANG, NOT APPENDED ================================
        # MEASURED on netbsd 247673f: the agent "never connected" because `seedboot.arm_rc` writes a
        # bootstrap rc.local that ENDS with `exit 0`, and appending the agent start AFTER that `exit`
        # means it never runs. Insert it as the FIRST command (after the shebang) so it always fires,
        # before the one-shot bootstrap (which may itself power off).
        rc = tree / "etc/rc.local"
        prev = rc.read_text() if rc.exists() else "#!/bin/sh\n"
        bringup = ("for i in $(ifconfig -l 2>/dev/null); do "
                   "case \"$i\" in lo0) continue;; esac; "
                   "ifconfig $i inet 172.30.0.2/24 2>/dev/null; "
                   "route add default 172.30.0.1 2>/dev/null; done\n")
        want = (bringup +
                "%s %s -connect %s >/var/log/easyvm-agent.log 2>&1 &\n" % (env, AGENT_INSTALL, AGENT_CONNECT))
        if "easyvm-agent" not in prev:
            if prev.startswith("#!"):
                nl = prev.find("\n") + 1
                body = prev[:nl] + want + prev[nl:]
            else:
                body = "#!/bin/sh\n" + want + prev
            _write(rc, body, mode=0o755)
        else:
            _write(rc, prev, mode=0o755)
        # rc.local must be enabled.
        _enable_rc_local(tree)
        say("injected easyvm-agent start into /etc/rc.local (rc, root)")
    elif family == "openrc":
        # ALPINE: an OpenRC service in /etc/init.d, added to the `default` runlevel.
        #
        # MEASURED on alpine-minimal 348b8a7: the guest booted with OpenRC but had NO address
        # (`dial 172.30.0.2:47590: no route to host`) - `/etc/network/interfaces` asks DHCP and the
        # lease was not there when the agent was needed. The agent runs as root at boot, so it brings
        # up the FIXED address itself (bridge .1, guest .2) before starting: no DHCP dependence.
        initd = tree / "etc/init.d/easyvm-agent"
        script = ("#!/sbin/openrc-run\n"
                  "description=\"easyvm-agent - HTTP agent for host-side disk editing\"\n"
                  "command=%s\ncommand_args=\"-connect %s\"\n"
                  "command_background=true\npidfile=\"/run/easyvm-agent.pid\"\n"
                  "export AGENT_PORT=%d\n"
                  "start_pre() {\n"
                  "  IP=$(command -v ip || echo /sbin/ip)\n"
                  "  for i in $(ls /sys/class/net 2>/dev/null); do\n"
                  "    [ \"$i\" = lo ] && continue\n"
                  "    \"$IP\" link set $i up 2>/dev/null\n"
                  "    \"$IP\" addr add 172.30.0.2/24 dev $i 2>/dev/null\n"
                  "    \"$IP\" route add default via 172.30.0.1 dev $i 2>/dev/null\n"
                  "  done\n"
                  "}\n" % (AGENT_INSTALL, AGENT_CONNECT, port))
        if token:
            script += "export AGENT_TOKEN=%s\n" % token
        _write(initd, script, mode=0o755)
        link = tree / "etc/runlevels/default/easyvm-agent"
        link.parent.mkdir(parents=True, exist_ok=True)
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to("/etc/init.d/easyvm-agent")
        say("injected OpenRC service easyvm-agent (default runlevel, root)")
    elif family == "runit":
        # VOID: a runit service directory. ENABLED WHERE runsvdir ACTUALLY SCANS, NOT IN THE
        # `/var/service` SYMLINK: Void ships `/var/service` as a symlink to a directory that does not
        # exist at build time, so a link written there is followed to a place runsvdir never reads.
        # `etc/runit/runsvdir/default` is the real directory runsvdir is pointed at.
        svc = tree / "etc/sv/easyvm-agent"
        # BRING UP THE FIXED ADDRESS HERE TOO: a runit guest may boot before dhcpcd holds a lease, and
        # the host dials 172.30.0.2:47590. Setting it in the service (root) removes the DHCP dependence.
        bringup = ("IP=$(command -v ip || echo /sbin/ip)\n"
                   "for i in $(ls /sys/class/net 2>/dev/null); do\n"
                   "  [ \"$i\" = lo ] && continue\n"
                   "  \"$IP\" link set $i up 2>/dev/null; \"$IP\" addr add 172.30.0.2/24 dev $i 2>/dev/null\n"
                   "  \"$IP\" route add default via 172.30.0.1 dev $i 2>/dev/null\n"
                   "done\n")
        run = ("#!/bin/sh\n"
               + bringup +
               "export AGENT_PORT=%d\n%s"
               "exec %s -connect %s 2>&1\n"
               % (port, ("export AGENT_TOKEN=%s\n" % token) if token else "", AGENT_INSTALL, AGENT_CONNECT))
        _write(svc / "run", run, mode=0o755)
        real = tree / "etc/runit/runsvdir/default"
        real.mkdir(parents=True, exist_ok=True)
        link = real / "easyvm-agent"
        if link.is_symlink() or link.exists():
            link.unlink()
        link.symlink_to("/etc/sv/easyvm-agent")
        # Repoint a dangling `/var/service` at the real dir so `/var/service/<svc>` finds it too.
        var = tree / "var/service"
        if var.is_symlink():
            tgt = os.readlink(var)
            if not (tree / tgt.lstrip("/")).exists():
                var.unlink()
                var.symlink_to("/etc/runit/runsvdir/default")
        elif var.is_dir():
            l2 = var / "easyvm-agent"
            if l2.is_symlink() or l2.exists():
                l2.unlink()
            l2.symlink_to("/etc/sv/easyvm-agent")
        say("injected runit service easyvm-agent (etc/runit/runsvdir/default, root)")
    else:
        raise SystemExit("agentboot: unknown family %r" % family)


def _enable_rc_local(tree: pathlib.Path) -> None:
    """Make sure `rc` runs /etc/rc.local at boot on FreeBSD and NetBSD."""
    rc_conf = tree / "etc/rc.conf"
    text = rc_conf.read_text() if rc_conf.exists() else ""
    add = []
    # FreeBSD runs rc.local if rc.local_enable? Actually rc runs /etc/rc.local unconditionally when it
    # is executable; NetBSD needs `rc_local=YES`. Add both keys harmlessly.
    if 'rc_local="YES"' not in text and "rc_local=YES" not in text:
        add.append('rc_local="YES"')
    if add:
        rc_conf.parent.mkdir(parents=True, exist_ok=True)
        rc_conf.write_text(text + "\n" + "\n".join(add) + "\n")


# ----------------------------------------------------------------------------- the agent client

class AgentClient:
    """Minimal HTTP client for easyvm-agent, over the forwarded local port."""

    def __init__(self, host: str, port: int, token: str = "", timeout: float = 3600):
        self.base = "http://%s:%d" % (host, port)
        self.token = token
        self.timeout = timeout

    def _req(self, method: str, path: str, body: bytes | None = None,
             timeout: float | None = None) -> tuple[int, bytes]:
        req = urllib.request.Request(self.base + path, data=body, method=method)
        if self.token:
            req.add_header("X-Agent-Token", self.token)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def healthz(self) -> bool:
        try:
            st, _ = self._req("GET", "/healthz", timeout=5)
            return st == 200
        except Exception:  # noqa: BLE001
            return False

    def exec(self, line: str, *, timeout: int = 3600) -> tuple[int, str]:
        body = json.dumps({"sh": line, "timeout": timeout}).encode()
        st, raw = self._req("POST", "/exec", body, timeout=timeout + 30)
        if st != 200:
            return st, raw.decode(errors="replace")
        doc = json.loads(raw)
        out = (doc.get("stdout") or "") + (doc.get("stderr") or "")
        return int(doc.get("code", 0)), out

    def shutdown(self) -> None:
        try:
            self._req("POST", "/shutdown", b"{}", timeout=10)
        except Exception:  # noqa: BLE001
            pass


# ----------------------------------------------------------------------------- boot + drive

def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def run(vm, work: pathlib.Path, *, disk: str, args: list[str], family: str,
        steps: list[str], token: str = "", boot_marker: str = "Linux version",
        boot_budget: int = 600, agent_timeout: int = 240) -> str:
    """Boot `disk` (argv in `args`, WITHOUT the agent net - added here), wait for easyvm-agent, run
    each step over HTTP, then shut the guest down. Returns the console text.

    `args` must NOT already carry the agent netdev; this adds it (user-net + hostfwd) so the caller's
    machine type stays as it built it.
    """
    work = pathlib.Path(work)
    console = work / "console.log"
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    host_port = _free_port()
    net = ["-netdev", "user,id=agentnet,hostfwd=tcp:127.0.0.1:%d-:%d" % (host_port, AGENT_GUEST_PORT),
           "-device", "virtio-net-device,netdev=agentnet"]
    full_args = list(args) + net

    import asyncio
    say("boot the guest with easyvm-agent on 127.0.0.1:%d -> guest:%d" % (host_port, AGENT_GUEST_PORT))
    await vm.launch(disk=disk, args=full_args, overlay=False, timeout_sec=boot_budget)

    client = AgentClient("127.0.0.1", host_port, token)
    deadline = time.time() + agent_timeout
    while time.time() < deadline:
        if client.healthz():
            say("easyvm-agent is up")
            break
        await asyncio.sleep(2)
    else:
        tail = console.read_text(errors="replace")[-2000:] if console.exists() else "(none)"
        raise SystemExit("agentboot: easyvm-agent never answered on :%d\nconsole:\n%s"
                         % (host_port, tail))

    # RUN EACH STEP, STOP AT THE FIRST NON-ZERO, AND SHOW ITS OWN OUTPUT.
    for i, line in enumerate(steps, 1):
        code, out = client.exec(line)
        say("step %d/%d: %s" % (i, len(steps), line[:80]))
        if code != 0:
            raise SystemExit("agentboot: step %d FAILED (code %d): %s\n%s"
                             % (i, code, line, out[-4000:]))

    client.shutdown()
    await asyncio.sleep(3)
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass
    return console.read_text(errors="replace") if console.exists() else ""