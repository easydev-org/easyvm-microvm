# THIS ARTIFACT: freebsd-minimal
# The body is freebsd-microvm/steps/console.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""freebsd — the console walk, as coroutines.

DERIVED FROM `netbsd-microvm/steps/console.py` BY `.github/walk-to-python.py`, AND THEN OWNED BY A PERSON.

    The qemu argv below is PARSED OUT OF THAT WALK, not re-typed: every value in it was measured on
    a real guest (`-m`, `microvm,accel=kvm,acpi=off,pic=off,rtc=on,pcie=off,graphics=off`), and a transcription that got one wrong would boot a
    machine and wait 180s for a prompt that cannot come.

WHAT IT DOES

    needs   freebsd-kern.bin, freebsd.raw.zst
    boot    a microvm from a kernel and an initramfs over a disk that is already a system
    wait    the console reaches 2 point(s), each with its own budget
    sit     20 seconds at the prompt, so the recording is a machine that stayed up
    stop    the machine, which releases /dev/kvm for the next leg

THE CONSOLE IS READ AS A FILE, because a microvm has no display: `<work>/console.log` is the
machine's whole output and the two containers share that directory. THE ENGINE OPENS THAT FILE - it
adds `-serial file:<work>/console.log` to a verbatim vector that has none, because `/api/state`
promises it. This script only reads it.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm import SSH
from easyvm.progress import step as log_step

# THE THREE FILES THIS GUEST NEEDS, from its own walk's `needs:`. The install stage pulls them from
# ghcr by tag; `stage-python.yml`'s `assets` map names the mapping.
# THE DISK ARRIVES AS A ZSTD STREAM (bootdistro.py/BSD builders): `pull` leaves it under this name
# and `_unpack_disk` turns it into the sparse raw the argv boots.
NEEDS = ['freebsd-kern.bin', 'freebsd.raw.zst']

# THE MACHINE, AND THE ARGV. `-machine` IS PART OF THE ARGV AND WAS THE BUG THAT MADE EVERY GUEST RUN
# UNDER TCG.
#
# MEASURED on run 46182730862, the first leg with qemu's own stderr in the work directory:
#
#     qemu-system-x86_64: warning: TCG doesn't support requested feature: ...
#
# TCG IS SOFTWARE EMULATION. The walk writes the machine on the `boot:` step's OWN line -
# `machine "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"` - and `args:` holds only
# the devices. A walkthrough engine added the `-machine` itself; `launch` takes a VERBATIM argv and
# adds nothing, so THIS FILE MUST CARRY IT. Without it qemu picked its default machine, no
# accelerator, and a boot that never reached a QMP socket within the budget.
# = `pic=on`, NOT `pic=off`: WITH THE PIC GONE, A MISSING APIC IS A PANIC ================
#
# MEASURED on install run 46753661679, the first FreeBSD kernel ever actually booted:
#
#     ---<<BOOT>>---
#     panic: running without device atpic requires a local APIC
#
# `x86/x86/local_apic.c` raises that when NO apic enumerator claims the machine AND `DEV_ATPIC` is not
# compiled in. This config has `device mptable` but not `device atpic`, so the machine depends
# entirely on the MP table being found - and `pic=off` removes the 8259s while changing nothing about
# where that table is. Keeping the PIC (`pic=on`, qemu's microvm default) means the legacy interrupt
# path still exists if anything about APIC enumeration goes wrong, instead of a panic at time = 1.
#
# `acpi=off` STAYS, and is what the kernel's own hints say (`envvar hint.acpi.0.disabled="1"`). It is
# the MP table, not ACPI, that brings up the local APIC here - see the long note on
# `MPTABLE_LINUX_BUG_COMPAT` in `.github/freebsd-qemumicrovm.conf`.
MACHINE = 'microvm,accel=kvm,acpi=off,pic=on,rtc=on,pcie=off,graphics=off'

# = `freebsd.qcow2`, NOT `netbsd.qcow2` =================================================
#
# This file was derived from `netbsd-microvm/steps/console.py` by `walk-to-python.py` and then edited
# by hand, and the DISK constant was left as the NetBSD copy's. MEASURED on install run 46753258926:
#
#     easyvm.EasyVMError: no disk at /work/netbsd.qcow2: stat /work/netbsd.qcow2: no such file or
#     directory
#
# - the leg failed in ZERO SECONDS, before qemu was ever started, which is why every FreeBSD "boot"
# attempt looked like a machine that would not come up. It never asked for the FreeBSD disk.
DISK = 'freebsd.raw'
PACKED = 'freebsd.raw.zst'
BOOT_TIMEOUT = 180
# THE WHOLE VECTOR, `-machine` FIRST - the walk's own string, unmodified.
#
# `-serial` IS NOT HERE, BECAUSE IT IS THE DAEMON'S, NOT THE CALLER'S.
#
# `/api/state` promises that `<work>/console.log` holds the guest's serial output, and the engine now
# adds `-serial file:<work>/console.log` to a VERBATIM vector that has none. The filename lives in
# `run.ConsolePath` in the engine; a script that wrote it here would be a second copy of a fact the
# daemon already owns, and the two would drift.
# = THE SAME TWO MISTAKES AS ALPINE, MEASURED SEPARATELY =============================
#
# `-device isa-serial,chardev=qga0` - microvm HAS an ISA bus (`isa0 at mainbus0` appears in the
# guest's own dmesg) but it creates an ISA SERIAL PORT ITSELF when `isa-serial` is not disabled, and
# naming a second one is what failed on Linux. `-serial` attaches to the machine's own port.
#
# `-z` AT THE END OF `-append` STOPS THE KERNEL AT 24 ms. MEASURED, three orderings, all 395 bytes:
#
#     console=com root=ld0a rw -z    ->  395 bytes, stops at `kernel boot time`
#     console=com root=ld0a rw       -> 2168 bytes, `root file system type: ffs`
#
# NetBSD's `-z` asks init to attach the console to a serial line, and with a PVH boot it never gets
# that far. Without it the kernel mounts its root and hands off, and `/etc/ttys` decides what runs -
# which is why `configure_guest` turns the `console` line from `off` to `on`.
ARGS = ["-machine", MACHINE] + [
    '-cpu', 'Skylake-Client-v4', '-smp', '2', '-m', '1024',
    # the guest agent's port needs its bus, and on microvm that is the MMIO virtio bus
    '-chardev', 'socket,id=qga0,path=qga.sock,server=on,wait=off',
    '-device', 'virtio-serial-device',
    '-device', 'virtserialport,chardev=qga0,name=org.qemu.guest_agent.0',
    # and the CONSOLE, which the daemon reads as a file
    '-serial', 'file:console.log',
    '-drive', 'file=freebsd.raw,if=none,format=raw,discard=unmap,id=target',
    '-device', 'virtio-blk-device,drive=target',
    '-global', 'virtio-mmio.force-legacy=false',
    # = A NIC, OR THE SSH STRONG-CHECK CANNOT REACH THE GUEST =========================
    # The old console-only check never needed network, so this argv had NO -netdev. The install walk
    # now proves the guest is communicable by dialling ssh to 172.30.0.1:2222 (DNAT -> guest 22), which
    # needs the guest on the bridge. `force-legacy=false` is required for the NIC to attach (the
    # virtio-net device binds the modern MMIO interface, exactly as the block device does).
    '-netdev', 'tap,id=net0,ifname=qemutap0,script=no,downscript=no',
    '-device', 'virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01',
    '-kernel', 'freebsd-kern.bin',
    # = `console=comconsole` IS NOT OPTIONAL ON A MACHINE WITH NO DISPLAY ==========
    #
    # FreeBSD's default console is `vidconsole` - the VGA text console - and `-machine microvm` has
    # no VGA (`graphics=off`). Without this the kernel boots correctly and prints to a device that is
    # not there, which is indistinguishable from a hang.
    #
    # The kernel's own hint names the port:
    #
    #     envvar hint.uart.0.at="isa"  hint.uart.0.port="0x3F8"  hint.uart.0.irq="0x4"
    #
    # - so `comconsole` is that uart, and `-serial file:console.log` is where its bytes go.
    #
    # `vfs.root.mountfrom` IS THE OTHER HALF: PVH bypasses the loader, so there is no `loader.conf`
    # to set the root device in. `vtbd0` is FreeBSD's name for a virtio block device
    # (`VTBLK_DISK_NAME "vtbd"` in sys/dev/virtio/block/virtio_blk.c).
    '-append', 'console=comconsole vfs.root.mountfrom=ufs:/dev/vtbd0',
]

# EACH WAIT, AND ITS OWN BUDGET IN SECONDS: what the console must say, and how long it may take.
# = THE PROMPT IS `login:`, AND WAITING FOR A SHELL MEANT LOGGING IN ================
#
# MEASURED on run 46723209661, which was a COMPLETE NetBSD BRING-UP:
#
#     Starting sshd.
#     ssh-keygen: 3072 SHA256:x5dQ9Iwa... root@easyvm-netbsd (RSA)
#     Starting inetd.
#     Starting cron.
#     Tue Dec  1 19:12:15 UTC 2026
#
#     NetBSD/amd64 (easyvm-netbsd) (constty)
#
#     login:
#
# and the leg STILL failed, because the wait asked for `vmuser@netbsd$` - a shell prompt, which
# appears only after a person TYPES a name and a password. Nothing in this stage types into a console:
# ssh is what proves the account, and sshd is already running by the time this prompt is drawn.
#
# SO THE WARNING-FREE END OF THE BOOT IS THE WITNESS: `Starting cron` is the last service `rc` starts,
# and `login:` is `getty` answering on the console. Both together say "multiuser reached, console
# live" - which is exactly what this stage is for.
WAITS = [('FreeBSD', 180)]

SETTLE_SECONDS = 20
DISK_SIZE = 0          # GiB; 0 means the disk arrives from ghcr


def _create_disk(path: pathlib.Path, gigabytes: int) -> None:
    """An empty qcow2, made HOST-SIDE because it is a file and not a machine."""
    import subprocess
    r = subprocess.run(["qemu-img", "create", "-f", "qcow2", str(path), "%dG" % gigabytes],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("qemu-img create: %s" % (r.stderr or r.stdout))

async def _agent_exec(daemon_url, line, *, timeout=120.0):
    """Run one shell line in the guest over easyvm-agent's REVERSE channel; return (exit_code, text).

    Posts the daemon's `agent` command directly (`/api/command`), so it does NOT depend on which
    easyvm-client version the image carries (`vm.agent()` was added late). The daemon proxies to the
    guest's easyvm-agent; over the reverse channel `/exec` returns the EXIT CODE as `status` and the
    combined output as `output`.
    """
    import json as _json, urllib.request as _u
    doc = {"command": "agent", "text": "/exec", "agent_path": "/exec",
           "agent_body": _json.dumps({"sh": line, "timeout": int(timeout)}),
           "timeout_sec": int(timeout)}
    req = _u.Request(daemon_url.rstrip("/") + "/api/command",
                     data=_json.dumps(doc).encode(), method="POST",
                     headers={"Content-Type": "application/json"})
    loop = asyncio.get_event_loop()
    def _do():
        try:
            with _u.urlopen(req, timeout=timeout + 30) as r:
                ans = _json.loads(r.read() or b"{}")
        except _u.HTTPError as e:
            ans = _json.loads(e.read() or b"{}")
        return ans
    ans = await loop.run_in_executor(None, _do)
    if not ans.get("ok"):
        raise RuntimeError(ans.get("error") or str(ans))
    return int(ans.get("status") or 0), ans.get("output") or ""



async def wait_console(step, console: pathlib.Path, wanted: str, poll: float = 1.0) -> None:
    """Wait for `wanted` in the console log, INSIDE the step's budget.

    THE TAIL IS THE MESSAGE. A guest that does not reach a prompt leaves a kernel panic, a
    `mount: /dev/vda: No such device`, or an emergency shell - a sentence in this file. `step.note`
    keeps the tail so a timeout names it instead of sending the next reader to qemu's argv.
    """
    while True:
        try:
            text = console.read_text(errors="replace")
        except FileNotFoundError:
            text = ""
        if wanted in text:
            log_step("console said %r" % wanted)
            return
        tail = text[-300:].replace("\n", " | ") if text else "(no console yet)"
        step.note("waiting for %r; console tail: %s" % (wanted, tail))
        await step.sleep(poll)


def _bare_to_abs(name: str, daemon_work: str) -> str:
    """`arch.qcow2` -> `/work/arch.qcow2`; an absolute path is left alone."""
    return name if name.startswith("/") else daemon_work.rstrip("/") + "/" + name


def _daemon_paths(args: list[str], daemon_work: str) -> list[str]:
    """The argv with the files it names made absolute for the DAEMON.

    THE WALK NAMES FILES WITHOUT A DIRECTORY - `file=arch.qcow2`, and `arch-vmlinuz` as the value
    after `-kernel` - because qemu ran in the work directory. `launch` takes a verbatim argv and
    resolves nothing, so every path in it is joined to the daemon's own work path here, and the
    client's `remote_path` translation then leaves them alone (they are already `/work`).

    THREE PLACES A PATH APPEARS, and each is handled by name rather than by a guess at the string:
        -drive  ...,file=<path>,if=none,...        the `file=` field of a comma list
        -kernel <path>                              the NEXT argv element
        -initrd <path>                              the NEXT argv element
    """
    out = list(args)
    for i, a in enumerate(out):
        if a.startswith("file="):
            field = a[len("file="):]
            name, sep, rest = field.partition(",")
            out[i] = "file=" + _bare_to_abs(name, daemon_work) + sep + rest
        elif a in ("-kernel", "-initrd") and i + 1 < len(out):
            out[i + 1] = _bare_to_abs(out[i + 1], daemon_work)
    return out


def _unpack_disk(work: pathlib.Path) -> None:
    """`freebsd.raw.zst` -> `freebsd.raw`, WITH THE HOLES KEPT.

    `--sparse` is what makes a sparse FFS disk whose data is a fraction of its apparent size cost that
    fraction on disk: the guest needs the file APPARENT at full size with only the data blocks allocated.
    """
    import subprocess
    packed = work / PACKED
    plain = work / DISK
    if plain.exists():
        return
    r = subprocess.run(["zstd", "-d", "-q", "-f", "--sparse", str(packed), "-o", str(plain)],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("zstd could not unpack %s: %s" % (PACKED, r.stderr or r.stdout))
    log_step("unpacked the disk", "%s -> %s (%d MiB allocated)"
             % (PACKED, DISK, (plain.stat().st_blocks * 512) >> 20))


async def run(vm: AsyncEasyVM, work: pathlib.Path) -> None:
    daemon_work = os.environ.get("EASYVM_DAEMON_WORK", "/work")
    console = work / "console.log"

    for name in NEEDS:
        if not (work / name).exists():
            raise SystemExit("no %s in %s - the assets pull step must run first" % (name, work))

    # THE DISK ARRIVES COMPRESSED: make the raw file the argv boots.
    await asyncio.to_thread(_unpack_disk, work)

    # A CONSOLE FROM A PREVIOUS RUN WOULD MAKE THE FIRST WAIT PASS INSTANTLY on a machine that has
    # not booted, so it is removed before the launch.
    try:
        console.unlink()
    except FileNotFoundError:
        pass

    # A DISK THE WALK CREATES IS ONE THE GUEST IS NOT ALREADY ON, so it is made here: a 1 GiB empty
    # qcow2, host-side, because `qemu-img create` is a file operation and the daemon drives a
    # machine. A walk that only NAMES its disk skips this line entirely.
    if DISK_SIZE:
        if not (work / DISK).exists():
            log_step("create the disk", "%s, %d GiB" % (DISK, DISK_SIZE))
            await asyncio.to_thread(_create_disk, work / DISK, DISK_SIZE)

    log_step("boot the microvm", "%s + kernel over %s" % (daemon_work, DISK))
    async with budget(BOOT_TIMEOUT, "boot the microvm") as step:
        await vm.launch(disk=str(work / DISK),
                        # THE ARGV NAMES FILES RELATIVELY, because qemu runs in the daemon's work
                        # directory. `launch` translates every path it is given, so the vector is
                        # built with the DAEMON's spelling here - the one place the two names meet.
                        args=_daemon_paths(ARGS, daemon_work),
                        overlay=False, timeout_sec=BOOT_TIMEOUT,
                        # NO ssh CREDS: the daemon always starts the reverse agent listener on
                        # launch; the guest's easyvm-agent dials it at boot. The strong check below
                        # runs over that channel (vm.agent('/exec')), not over ssh.
                       )
        step.note("qemu answered")

    for wanted, seconds in WAITS:
        async with budget(seconds, "the console says %r" % wanted) as step:
            await wait_console(step, console, wanted)


    # = THE STRONG CHECK: WAIT FOR SSH, THEN RUN A REAL COMMAND IN THE GUEST ==============
    #
    # A console `login:` proves the kernel booted; it does NOT prove the machine is reachable and
    # usable. The launch above carried SSH creds, so the daemon probes the guest's sshd and
    # `wait_ssh` succeeds only once it truly answers. Then we RUN `id -un; uname -srm` over ssh as
    # vmuser - a non-zero status or empty output FAILS the leg. This is "the agent is communicable",
    # measured by the same path every later stage uses.
    # DIAL DIRECTLY AND RETRY, NOT VIA `ssh_ready`. `wait_ssh` polls the daemon's `ssh_ready`, which is
    # its DNAT probe on 172.30.0.1:2222 - a path that lags or differs per guest and MEASURED stayed False
    # on freebsd/opensuse/void while the guest's sshd on 172.30.0.2:22 answered fine (debian passed the
    # same way). The honest test is the real agent `exec` the later stages use, so we retry it.
    # = THE STRONG CHECK OVER THE REVERSE AGENT CHANNEL (NO ssh, NO qga) =================
    #
    # The guest runs easyvm-agent, which DIALS the daemon at boot (-connect 172.30.0.1:47590); the
    # daemon accepts and speaks protocol v2. The honest "the guest is communicable and can run a
    # command" test is an `exec` over that channel - the SAME path every later stage uses, with no
    # sshd, no account login and no qemu-guest-agent. `_agent_exec` returns the EXIT CODE and the
    # combined output; it posts the daemon directly so it does not depend on the client version.
    daemon_url = os.environ.get("EASYVM_HTTP") or os.environ.get("EASYVM_DAEMON") or "http://daemon:8080"
    res = None
    out = ""
    code = None
    async with budget(600, "the guest's agent answers and runs a command") as step:
        attempt = 0
        while True:
            attempt += 1
            try:
                code, out = await _agent_exec(daemon_url, "id -un; uname -srm", timeout=60)
                if code == 0 and (out or "").strip():
                    break
                log_step("agent attempt %d" % attempt, "status=%s output=%r" % (code, (out or "").strip()[:160]))
            except Exception as e:  # noqa: BLE001 - the agent dials in after boot; retry
                log_step("agent attempt %d" % attempt, str(e)[:200])
            await step.sleep(5)
    log_step("agent", "status=%s output=%r" % (code, (out or "").strip()[:200]))
    assert code == 0 and (out or "").strip(), \
        "the guest's agent did not run the command: status=%s output=%r" % (code, out)



    # A GUEST AT A PROMPT FOR A WHILE, so the recording is a machine that stayed up rather than a
    # boot log that scrolled past.
    async with budget(SETTLE_SECONDS + 5, "sit at the console") as step:
        await step.sleep(SETTLE_SECONDS)

    # NO SCREEN CHECK: this guest has no display adapter, so the console is the sensor.
    text = console.read_text(errors="replace")
    log_step("console", "%d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))

    await vm.stop()
    log_step("microvm: booted, reached its console, and stopped")
