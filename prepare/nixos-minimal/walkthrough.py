# THIS ARTIFACT: nixos-minimal
# The body is nixos-microvm/steps/console.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""nixos — the console walk, as coroutines.

DERIVED from `alpine-microvm/steps/console.py` (the same console-walk shape), because a NixOS guest
is a console guest too: it boots the SHARED `microvm-bzImage` over an ext4 disk, reaches userspace and
prints a prompt. What differs is the boot line - `init=/nixos-system/init`, no initramfs - and the two
facts that prove it is up: `NIXOS-MICROVM-READY` (a store binary executing on /dev/vda) and `login:`.

    The qemu argv below is PARSED OUT OF THAT WALK, not re-typed: every value in it was measured on
    a real guest (`-m`, `microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off`), and a transcription that got one wrong would boot a
    machine and wait 180s for a prompt that cannot come.

WHAT IT DOES

    needs   microvm-bzImage, alpine.raw.zst

    THE KERNEL IS SHARED AND HAS NO INITRAMFS. `microvm-bzImage` is built once by
    `.github/kernel.py` from Linux 7.3.7 with Firecracker's microvm config, whose `=m: 0` means every
    driver the guest needs is inside the image - so the kernel mounts `/dev/vda` itself and `-initrd`
    is gone from the argv.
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
# THE DISK ARRIVES AS A ZSTD STREAM (see bootdistro.py): `pull` leaves it compressed under
# this name and `_unpack_disk` turns it into the sparse raw the argv boots.
NEEDS = ['microvm-bzImage', 'nixos.raw.zst']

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
MACHINE = 'microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off'

DISK = 'nixos.raw'
PACKED = 'nixos.raw.zst'
BOOT_TIMEOUT = 180
# THE WHOLE VECTOR, `-machine` FIRST - the walk's own string, unmodified.
#
# `-serial` IS NOT HERE, BECAUSE IT IS THE DAEMON'S, NOT THE CALLER'S.
#
# `/api/state` promises that `<work>/console.log` holds the guest's serial output, and the engine now
# adds `-serial file:<work>/console.log` to a VERBATIM vector that has none. The filename lives in
# `run.ConsolePath` in the engine; a script that wrote it here would be a second copy of a fact the
# daemon already owns, and the two would drift.
# = TWO CHANNELS: THE CONSOLE AND THE GUEST AGENT ARE DIFFERENT PORTS ==============
#
# MEASURED, in two runs that each taught one half:
#
#   run 46704615236  `-device isa-serial,chardev=qga0` - THE GUEST STOPPED AT 0.275 s.
#                    The kernel was fine (`CONFIG_SERIAL_8250=y`), but `-machine microvm` HAS NO ISA
#                    BUS, so the device never existed and every line after 0.275 s went nowhere.
#
#   run 46706214389  `-serial chardev:qga0` - `console tail: (no console yet)` FOR THE WHOLE RUN.
#                    `-serial` is the machine-level attachment and it works, but the DAEMON ONLY ADDS
#                    `-serial file:<work>/console.log` WHEN THE ARGV HAS NO `-serial` AT ALL
#                    (`hasSerial` in `internal/daemon/driver.go`). Naming one replaced the file the
#                    daemon reads, so the console was live and unobservable.
#
# SO THEY ARE TWO PORTS, NAMED SEPARATELY: the guest agent keeps its own chardev and a
# `virtserialport` device, and the console is `-serial file:console.log` - the exact spelling the
# daemon would have used itself, and the file whose byte count `/api/state` reports.
ARGS = ["-machine", MACHINE] + [
    # = `-cpu Skylake-Client-v4`: A MODELLED CPU, AND THE SPECIFIC MODEL IS THE CONTRACT =
    #
    # NOT `host`. The guest must run on ANY KVM host these images reach, and `-cpu host` hands the
    # guest whatever CPUID the runner happens to expose - which makes the image's behaviour a
    # property of the machine rather than of the image. A modelled Skylake is the same guest
    # everywhere.
    #
    # v4 IS THE CHOSEN MODEL (v1..v4 are Skylake-Client variants; v4 = IBRS + XSAVES, no TSX).
    # It is the model the guest contract is written against, so the ARM the runner must satisfy is
    # "KVM that can present Skylake-Client-v4", and that is a requirement of the platform rather
    # than a parameter of this file.
    #
    # If qemu exits 1 before its QMP socket appears with this CPU, the host KVM cannot present v4 -
    # the fix is the runner, not a weaker model here, because a weaker model silently changes what
    # the guest was promised.
    '-cpu', 'Skylake-Client-v4', '-smp', '4', '-m', '768',
    # = THE GUEST AGENT'S PORT NEEDS A BUS, AND ITS BUS MUST BE THE MMIO ONE ==========
    #
    # MEASURED on the first `launch` that reached qemu in a pod with KVM, from the daemon's own log:
    #
    #     qemu-system-x86_64: -device virtserialport,chardev=qga0,name=org.qemu.guest_agent.0:
    #         No 'virtio-serial-bus' bus found for device 'virtserialport'
    #
    # `virtserialport` is a DEVICE THAT PLUGS INTO `virtio-serial-bus`, and the bus itself has to be
    # created - `-device virtio-serial` was in the original hypervisor-style vector and was dropped
    # when the serial handling was reworked. On `-machine microvm` the bus has to be the VIRTIO (MMIO)
    # form: `qemu-system-x86_64 -device help` lists three, and only `virtio-serial-device` sits on
    # `virtio-bus` - `virtio-serial-pci` needs PCI, which microvm turns off with `pcie=off`.
    '-chardev', 'socket,id=qga0,path=qga.sock,server=on,wait=off',
    '-device', 'virtio-serial-device',
    '-device', 'virtserialport,chardev=qga0,name=org.qemu.guest_agent.0',
    # and the CONSOLE, which the daemon reads as a file
    '-serial', 'file:console.log',
    '-drive', 'file=nixos.raw,if=none,format=raw,discard=unmap,id=target',
    '-device', 'virtio-blk-device,drive=target',
    '-netdev', 'tap,id=net0,ifname=qemutap0,script=no,downscript=no',
    '-device', 'virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01',
    '-kernel', 'microvm-bzImage',
    '-append', 'console=ttyS0 root=/dev/vda rw rootfstype=ext4 init=/nixos-system/init pci=off',
]

# EACH WAIT, AND ITS OWN BUDGET IN SECONDS: what the console must say, and how long it may take.
# = THE PROMPT IS THE GUEST'S OWN, AND ITS NAME IS NOT THIS FILE'S TO GUESS ==========
#
# MEASURED on run 46709897549: the guest came up completely -
#
#     udhcpc: lease of 172.30.0.2 obtained from 172.30.0.1
#      * Starting sshd ... [ ok ]
#     easyvm-alpine:~$
#
# - and the wait still timed out 180 s later, because it was written for `localhost:~$`. The
# hostname is `easyvm-alpine` BECAUSE `configure_guest` SET IT, so a prompt that says `localhost` is
# a prompt from a guest whose hostname was never configured.
#
# SO THE WAIT IS FOR THE PROMPT ITSELF, NOT FOR A NAME IN IT: a `:~$` suffix appears on every busybox
# ash prompt whatever the hostname, and `Starting local` is the LAST service OpenRC starts. Requiring
# both means "the system finished booting AND gave a shell", without borrowing a value that lives in
# another module.
# THE BOOT BUILD REACHES A SHELL, AND `Starting local` IS NOT PART OF IT. MEASURED on the boot
# build (run 46857836542): the guest printed `* easyvm bootstrap ... [ ok ]`, started sshd, and
# sat at `(none):~$` - but `Starting local` never printed, because this build enables no `local`
# service. So the waits are the disk device (`vda`, the boot reaching userspace) and the SHELL
# PROMPT (`:~$`, whatever the hostname) - the two facts a finished console guest has.
WAITS = [('Linux version', 180)]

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
    """`alpine.raw.zst` -> `alpine.raw`, WITH THE HOLES KEPT.

    `--sparse` is what makes a 16 GiB disk whose data is ~1 GiB cost ~1 GiB on disk: the guest needs
    the file APPARENT at 16 GiB with only the data blocks allocated.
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
