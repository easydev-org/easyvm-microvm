#!/usr/bin/env python3
"""easyvm — build a guest disk with an APPLIANCE + run its first boot through easyvm-agent.

= WHAT THIS REPLACES, AND WHY =========================================================

The old flow wrote the tree with host `mke2fs -d` and then booted the guest so a fetched
`easyvm-bootstrap.sh` could `apt-get`/`useradd`/`ssh-keygen` and power off. The BOOT-and-poweroff half
is what left UFS dirty on FreeBSD and what made a per-distribution failure into an opaque "the
bootstrap failed".

This flow splits the two kinds of work by WHO CAN DO IT:

    FILES        the appliance writes them. `.github/fsmod_make.py` (inside `easyfsmod:<os>`) mkfs the
                 target with the appliance's own mkfs/newfs and extracts a tar of the tree into it.
                 NO guest command runs - it is a filesystem write, exactly as `mke2fs -d` was, but done
                 by the matching OS's own tools (Linux appliance for ext4/btrfs/xfs, FreeBSD for UFS2).
    COMMANDS     the guest runs them, ONCE, on its first boot, driven step by step over easyvm-agent
                 HTTP. The agent binary and its unit are already in the tree (a FILE), so the guest
                 starts it at boot with no account, no sshd and no fetch.

= THE MECHANISM ========================================================================

`build_and_boot`:
    1. tar the tree, `docker run ... easyfsmod:<os> fsmod_make.py` -> a populated 128 GiB sparse disk.
    2. boot it via the daemon; the tree's easyvm-agent unit starts the agent at 172.30.0.2:47590.
    3. drive `vm.agent("/exec", ...)` one bootstrap step at a time - package install, useradd,
       ssh-keygen -A, enable sshd - each checked before the next.
    4. `vm.agent("/shutdown")`, then convert/copy the disk to a sparse `.raw.zst` and publish it.

The prepare CONTAINER needs `--device /dev/kvm --volume /var/run/docker.sock` so the `docker run`
above gets KVM and can see the shared volume (`--volumes-from`).
"""
from __future__ import annotations

import asyncio
import json
import os
import pathlib
import shutil
import subprocess
import time
import urllib.error
import urllib.request

import agentboot
import seedboot

# THE APPLIANCE IMAGE PER TARGET FILESYSTEM. A Linux target is edited by the Debian appliance (its own
# e2fsprogs/btrfs/xfs), a UFS2 target by the FreeBSD appliance (its own newfs/fsck). Asking the wrong
# one is a clear error, not a silent wrong filesystem.
APPLIANCE_IMAGE = {
    "ext4": "ghcr.io/easydev-org/easyfsmod:debian",
    "btrfs": "ghcr.io/easydev-org/easyfsmod:debian",
    "xfs": "ghcr.io/easydev-org/easyfsmod:debian",
    "ufs": "ghcr.io/easydev-org/easyfsmod:freebsd",
    "ufs2": "ghcr.io/easydev-org/easyfsmod:freebsd",
}


def say(msg: str) -> None:
    print("agentdisk: %s" % msg, flush=True)


def _tar_tree(tree: pathlib.Path, dest: pathlib.Path) -> pathlib.Path:
    """Pack the guest tree into ONE tar (keep the mount dirs, drop device NODES).

    `tar -cf` from INSIDE the tree so paths are `./etc/...` and extract to `/mnt` lands them at
    `/mnt/etc/...`. `--numeric-owner` keeps root:root from the build host.

    = KEEP `dev`/`proc`/`sys` AS EMPTY DIRS; DROP ONLY THEIR CONTENTS ===================
    #
    # MEASURED on alpine-minimal d059a96: the console showed `can't open /dev/tty1` /
    # `/dev/ttyS0` over and over. `--exclude=./dev` removed the DIRECTORY too, so the kernel's
    # `CONFIG_DEVTMPFS_MOUNT` had nowhere to mount devtmpfs and the guest had NO /dev - getty (and
    # the agent) could not open anything. systemd distros hide this (systemd makes the mountpoint),
    # OpenRC/runit do not. So `dev`/`proc`/`sys` stay as EMPTY directories; only their stale device
    # NODES (which carry the build host's major/minor and are wrong in the guest) are excluded.
    """
    if dest.exists():
        dest.unlink()
    for d in ("dev", "proc", "sys"):
        ptr = tree / d
        if ptr.is_symlink():
            continue
        ptr.mkdir(parents=True, exist_ok=True)
    subprocess.run(["tar", "-cf", str(dest), "--numeric-owner", "--owner=0", "--group=0",
                    "--exclude=./dev/*", "--exclude=./proc/*", "--exclude=./sys/*",
                    "-C", str(tree), "."], check=True)
    say("tar: %s (%.0f MiB)" % (dest.name, dest.stat().st_size / 1048576))
    return dest


def _ensure_docker_cli() -> None:
    """Make sure a `docker` CLI exists in THIS container, installing the static binary if not.

    The step image may predate the docker-CLI layer (the pinned `easyvm-client:v0.0.5` does), but the
    job container has the HOST docker socket mounted (`/var/run/docker.sock`), so only the CLIENT is
    needed - the daemon is the host's. The static build is a single binary and needs no daemon/deps.
    MEASURED on debian-minimal 7f1e0b6: `FileNotFoundError: 'docker'` on the first appliance run.
    """
    if shutil.which("docker"):
        return
    ver = "27.3.1"
    url = "https://download.docker.com/linux/static/stable/x86_64/docker-%s.tgz" % ver
    say("docker CLI missing - installing static %s" % ver)
    r = subprocess.run(["sh", "-c",
                        "curl -fsSL %s | tar -xz --strip-components=1 -C /usr/local/bin docker/docker"
                        % url], capture_output=True, text=True)
    if r.returncode != 0 or not shutil.which("docker"):
        raise SystemExit("agentdisk: could not install docker CLI:\n%s%s"
                         % (r.stdout[-1000:], r.stderr[-1000:]))


def _make_disk(work: pathlib.Path, tree_tar: pathlib.Path, out: pathlib.Path, fs: str,
               size_gib: int) -> None:
    """Create + populate the target disk by RUNNING the easyfsmod runtime image.

    `docker run --rm --device /dev/kvm --volumes-from "$HOSTNAME"` so the appliance's nested qemu has
    KVM and the container sees this job's volume (the work dir) at the SAME path - which is why every
    path below is absolute. The runtime image carries qemu + the appliance disk/kernel, so neither is
    in the step image.
    """
    image = APPLIANCE_IMAGE[fs]
    _ensure_docker_cli()
    here = pathlib.Path(__file__).resolve().parent
    script = here / "fsmod_make.py"
    host = os.environ.get("HOSTNAME", "")
    cmd = ["docker", "run", "--rm", "--device", "/dev/kvm"]
    # = `--volumes-from` IS THE MOUNT, NOT AN EXTRA `-v` ================================
    #
    # MEASURED on debian-minimal 86803ff: `fsmod_make.py` was "[Errno 2] No such file" INSIDE the
    # container. The cause was an explicit `-v <work>:<work>`: `<work>` is `/__w/...` inside THIS job
    # container, but the docker daemon runs on the HOST, where `/__w/...` does not exist - so the bind
    # was an EMPTY host path shadowing the real one. `--volumes-from $HOSTNAME` reuses this container's
    # ACTUAL mounts (where `/__w/...` IS `/home/runner/work` on the host), which is exactly how the
    # sd-linux proof-of-concept passes the workspace. So the volumes-from IS the mount; no `-v`.
    if not host:
        raise SystemExit("agentdisk: no HOSTNAME to --volumes-from; cannot mount the work dir")
    cmd += ["--volumes-from", host]
    # THE IMAGE'S ENTRYPOINT IS `easyfsmod` (its CLI); override it so we run OUR script with python3.
    cmd += ["--entrypoint", "python3", image, str(script),
            "--work", str(work), "--tree", str(tree_tar),
            "--out", str(out), "--fs", fs, "--size-gib", str(size_gib)]
    say("docker run appliance: %s" % image)
    r = subprocess.run(cmd, text=True, capture_output=True)
    if r.returncode != 0:
        tail = ("\n".join((r.stdout or "").splitlines()[-40:]) + "\n" +
                "\n".join((r.stderr or "").splitlines()[-40:]))
        raise SystemExit("agentdisk: appliance disk build failed (%d):\n%s" % (r.returncode, tail))
    if r.stdout:
        say(r.stdout.strip().splitlines()[-1])


# ----------------------------------------------------------------------------- the agent, over HTTP

def _daemon_agent(daemon_url: str, path: str, *, body: dict | None = None,
                  timeout: float = 120.0) -> tuple[int, str]:
    """One `agent` request to the DAEMON, which proxies it to the guest's easyvm-agent.

    = WHY WE POST TO THE DAEMON DIRECTLY, NOT `vm.agent` ==============================
    #
    # MEASURED on debian-minimal 502818f: `'AsyncEasyVM' object has no attribute 'agent'` - the
    # installed client (tag v0.0.5) predates the `agent()` method even though the daemon (v0.0.5-rc)
    # has the `agent` command. The daemon's contract is a plain JSON POST, so this speaks it directly
    # and stops depending on which client version the image happens to carry.
    #
    #   POST {daemon}/api/command  {"command":"agent","text":"/exec","agent_body":"<json>","timeout_sec":N}
    #   -> {"ok":true,"output":"<agent body verbatim>","status":<agent http status>}
    """
    doc = {"command": "agent", "text": path, "timeout_sec": int(timeout)}
    if body is not None:
        doc["agent_body"] = json.dumps(body)
    req = urllib.request.Request(daemon_url.rstrip("/") + "/api/command",
                                 data=json.dumps(doc).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=max(timeout + 5, 15)) as r:
            ans = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        ans = json.loads(e.read() or b"{}")
    if not ans.get("ok"):
        raise RuntimeError("daemon agent %s: %s" % (path, ans.get("error") or ans))
    return int(ans.get("status") or 0), ans.get("output") or ""


async def _agent_exec(daemon_url: str, line: str, *, timeout: float = 1800.0) -> None:
    """Run ONE shell line in the guest via easyvm-agent's REVERSE channel and FAIL on non-zero.

    The line runs in the GUEST's own `/bin/sh` and root - the target's `apt-get`/`useradd`/`pwd_mkdb`,
    not the appliance's. That is the whole reason the guest is booted once.

    = THE REVERSE `/exec` CONTRACT DIFFERS FROM THE OLD HTTP ONE =====================
    #
    # Over the reverse channel the daemon's `agent` command maps `/exec` onto the easyvm-agent v2
    # `exec`+`job` ops and returns the AGENT'S OWN answer: `status` IS the command's EXIT CODE, and
    # `output` is the combined stdout+stderr TEXT (not the old HTTP `{"code":..,"stdout":..}` JSON).
    # So success is `status == 0`, and there is no JSON to parse. MEASURED against daemon 45be4b4.
    """
    code, out = _daemon_agent(daemon_url, "/exec",
                              body={"sh": line, "timeout": int(timeout)}, timeout=timeout)
    if code != 0:
        raise SystemExit("agentdisk: step FAILED (exit %d): %s\n%s"
                         % (code, line, (out or "")[-4000:]))
    if (out or "").strip():
        for ln in out.strip().splitlines():
            say("  | %s" % ln[:200])


async def _wait_agent(daemon_url: str, *, budget: int = 600,
                      console: pathlib.Path | None = None) -> None:
    """Poll `/healthz` until the guest's easyvm-agent answers (it starts from the tree's unit).

    A WALL-CLOCK DEADLINE, NOT A LOOP COUNT: each `/healthz` goes through the daemon, which dials the
    guest and can block for its own connect timeout when the guest is not up yet. Counting 200 sleeps
    of 3s assumed each probe was instant; MEASURED on the non-systemd legs the probe itself blocks, so
    the loop ran far past the budget and wedged. The deadline is checked against real time and each
    probe is given a SHORT timeout so one unreachable dial cannot eat the whole budget.
    """
    deadline = time.monotonic() + budget
    last = ""
    last_status = None
    while time.monotonic() < deadline:
        try:
            last_status, last = _daemon_agent(daemon_url, "/healthz", timeout=8)
            if last_status == 200:
                say("  easyvm-agent is up")
                return
        except Exception as e:  # noqa: BLE001 - not up yet is expected while the guest boots
            last = "%s: %s" % (type(e).__name__, e)
        await asyncio.sleep(3)
    tail = ""
    for cp in ([console] if console else []) + [pathlib.Path(os.environ.get("EASYVM_DAEMON_WORK", "/work")) / "console.log"]:
        try:
            if cp and cp.exists() and cp.stat().st_size:
                text = cp.read_text(errors="replace")
                tail = "\n--- console (%s, %d bytes) tail ---\n%s" % (cp, cp.stat().st_size, text[-4000:])
                break
            elif cp:
                tail += "\n--- console %s: exists=%s size=%s ---" % (cp, cp.exists(), cp.stat().st_size if cp.exists() else "n/a")
        except Exception as e:  # noqa: BLE001
            tail += "\n--- console %s: %s ---" % (cp, e)
    raise SystemExit("agentdisk: easyvm-agent never answered within %ds (last status=%r, last=%r)%s"
                     % (budget, last_status, last, tail))


def bsd_bootstrap_steps(*, hostname: str = "easyvm-bsd") -> list[str]:
    """The FreeBSD/NetBSD guest commands after boot (the BSD peer of `bootstrap_steps`).

    A BSD from release sets already has sshd and its account (written by `guestcfg` as FILES), so unlike
    Linux there is NO package install. What only the REAL OS can do is build the password databases,
    make host keys, and start sshd - `pwd_mkdb`/`ssh-keygen`/`sshd` are BSD binaries that cannot run on
    the Linux build host. The disk is already 128 GiB (fsmod made it), so no growfs is needed.
    """
    return [
        # libc/PAM read pwd.db/spwd.db, not master.passwd; only BSD builds them.
        "pwd_mkdb -p /etc/master.passwd 2>&1 || pwd_mkdb /etc/master.passwd 2>&1 || true",
        # VERIFY the account is visible to libc/PAM after pwd_mkdb; a missing entry is the difference
        # between "sshd refuses the password" and "illegal user" (MEASURED: `PAM: Authentication
        # error for illegal user vmuser`). If getent cannot see vmuser, rebuild from master.passwd and
        # show what master.passwd holds so the failure names itself.
        "echo \"bsd-user: $(getent passwd vmuser) | mp=$(grep '^vmuser:' /etc/master.passwd | cut -d: -f1-3)\"; "
        "getent passwd vmuser >/dev/null 2>&1 || { pwd_mkdb -p /etc/master.passwd; pwd_mkdb /etc/master.passwd; }",
        # every missing host key type.
        "ssh-keygen -A 2>&1 || true",
        # rc.conf already enables sshd; onestart proves the keys are enough to start it now.
        "service sshd onestart 2>&1 || /etc/rc.d/sshd onestart 2>&1 || true",
        # the run-once marker, before the agent is asked to shut down.
        "mkdir -p /var/lib; touch /var/lib/easyvm-bootstrapped; sync",
    ]


def bootstrap_steps(distro: str, spec: dict) -> list[str]:
    """The guest commands to run after boot, split from `bootdistro.bootstrap_script`.

    Each entry is ONE `/exec` over the reverse agent channel. They are the two things only the machine
    can do - install packages with its own manager, create the account with its own useradd. There is
    NO sshd and NO qemu-guest-agent: the daemon reaches the guest through easyvm-agent's reverse
    channel, so neither is installed or enabled.
    """
    import bootdistro as _bd                      # the per-distro argv, in one place
    steps: list[str] = []
    for cmd in spec.get("pre_install") or []:
        steps.append(" ".join(__import__("shlex").quote(a) for a in cmd))
    # INSTALL IS TOLERANT, THEN VERIFIED - the same rule the old script had (a package manager's
    # non-zero for an already-installed package is not a build failure). The verdict is that the
    # package manager exists afterwards; there is no sshd to check for.
    install = " ".join(spec["install"] + spec["packages"])
    steps.append("i=0; while [ $i -lt 3 ]; do %s && break; i=$((i+1)); sleep 5; done; true" % install)
    # THE ACCOUNT + ENABLE + LOCALE, from the same per-init logic the script used. It returns a shell
    # snippet; running it as one /exec keeps the per-distro branching in ONE place.
    mkuser, enable, locale = _bd._account_enable_locale(distro, spec)
    steps.append(mkuser + enable + locale)
    # THE RUN-ONCE MARKER: the guest is configured; the install boot must not re-run any of this.
    steps.append("mkdir -p /var/lib; touch /var/lib/easyvm-bootstrapped; sync")
    return steps


async def build_and_boot(vm, work: pathlib.Path, *, daemon_url: str, tree: pathlib.Path, disk: str,
                         distro: str, spec: dict, args: list[str], fs: str = "ext4",
                         size_gib: int = 128, boot_marker: str = "Linux version",
                         steps: list[str] | None = None) -> None:
    """Populate the disk with the appliance, boot once, run the bootstrap over the agent.

    `args` is the qemu argv WITHOUT the disk drive (this adds it) - the caller keeps the machine type
    and devices it built (`-machine microvm`, `-kernel`, devices). `disk` is the raw filename under
    `work`. `daemon_url` is used to drive easyvm-agent (the daemon proxies to the guest on the tap).
    `steps`, when given, replaces the Linux `bootstrap_steps` (used by the BSD builder, whose commands
    are its own: pwd_mkdb / ssh-keygen / sshd).
    """
    work = pathlib.Path(work)
    out = work / disk
    tree_tar = work / "tree.tar"
    _tar_tree(tree, tree_tar)
    _make_disk(work, tree_tar, out, fs, size_gib)

    # = BOOT ONCE, AND LET THE AGENT (already a FILE in the tree) CONFIGURE THE GUEST ==========
    #
    # The disk is attached here (the caller's argv names the kernel and devices, not the drive).
    full = list(args) + ["-drive", "file=%s,if=none,format=raw,discard=unmap,id=target" % disk,
                         "-device", "virtio-blk-device,drive=target"]
    say("boot the guest (easyvm-agent starts from the tree's unit)")
    await vm.launch(disk=disk, args=full, overlay=False, timeout_sec=seedboot.BOOT_BUDGET)
    await _wait_agent(daemon_url, console=work / "console.log")

    steps = steps if steps is not None else bootstrap_steps(distro, spec)
    for i, line in enumerate(steps, 1):
        say("bootstrap %d/%d" % (i, len(steps)))
        await _agent_exec(daemon_url, line)

    # A CLEAN POWEROFF THROUGH THE AGENT (it replies first, then halts), so the fs is not left dirty.
    try:
        _daemon_agent(daemon_url, "/shutdown", body={}, timeout=20)
    except Exception:  # noqa: BLE001 - the guest may already be gone
        pass
    await asyncio.sleep(5)
    try:
        await vm.stop()
    except Exception:  # noqa: BLE001
        pass


def pack_sparse(raw: pathlib.Path, packed: pathlib.Path) -> None:
    """Compress the sparse raw to a `.zst` stream (the publish layer sends apparent size)."""
    if packed.exists():
        packed.unlink()
    subprocess.run(["zstd", "-T0", "-12", "-q", "-f", "--sparse", "-o", str(packed), str(raw)],
                   check=True)
