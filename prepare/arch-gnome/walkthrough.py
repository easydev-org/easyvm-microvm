# THIS ARTIFACT: arch-gnome
# The body is arch-gnome-microvm/steps/desktop.py's generated script, copied so each artifact has its
# own three tags and its own workflow; only the tags in `assets` differ.
#!/usr/bin/env python3
"""arch-gnome — the console walk, as coroutines.

GENERATED FROM `arch-gnome-microvm/steps/desktop.walk` BY `.github/walk-to-python.py`, AND THEN OWNED BY A PERSON.

    The qemu argv below is PARSED OUT OF THAT WALK, not re-typed: every value in it was measured on
    a real guest (`-m`, `microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=on,graphics=off`), and a transcription that got one wrong would boot a
    machine and wait 240s for a prompt that cannot come.

WHAT IT DOES

    needs   microvm-bzImage, arch.raw.zst
    boot    a microvm from a kernel and an initramfs over a disk that is already a system
    wait    the console reaches 3 point(s), each with its own budget
    sit     25 seconds at the prompt, so the recording is a machine that stayed up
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
from easyvm.progress import step as log_step

# THE FILES THIS GUEST NEEDS. The kernel is the SHARED microvm-bzImage (built once for every
# artifact); the disk arrives as a ZSTD STREAM whose name carries `.zst`, which keeps the
# install stage's `*.raw`/`*.qcow2` magic guard from firing on a file `_unpack_disk` is about
# to turn back into a raw disk. The install image `v0.0.5` has no zstd handling, so the
# unpack happens in THIS file.
NEEDS = ['microvm-bzImage', 'arch.raw.zst']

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
MACHINE = 'microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=on,graphics=off'

DISK = 'arch.raw'
# THE NAME THE ASSET MAP PULLS (the producer's own filename). `pull` leaves the `.zst`
# layer as the compressed stream under this name; `_unpack_disk` decompresses it to DISK.
PACKED = 'arch.raw.zst'
BOOT_TIMEOUT = 240
# THE WHOLE VECTOR, `-machine` FIRST - the walk's own string, unmodified.
#
# `-serial` IS NOT HERE, BECAUSE IT IS THE DAEMON'S, NOT THE CALLER'S.
#
# `/api/state` promises that `<work>/console.log` holds the guest's serial output, and the engine now
# adds `-serial file:<work>/console.log` to a VERBATIM vector that has none. The filename lives in
# `run.ConsolePath` in the engine; a script that wrote it here would be a second copy of a fact the
# daemon already owns, and the two would drift.
ARGS = ["-machine", MACHINE] + ['-cpu', 'Skylake-Client-v4', '-smp', '4', '-m', '1536', '-chardev', 'socket,id=qga0,path=qga.sock,server=on,wait=off', '-device', 'virtio-serial-device', '-device', 'virtserialport,chardev=qga0,name=org.qemu.guest_agent.0', '-display', 'egl-headless', '-device', 'virtio-vga-gl,xres=1024,yres=768', '-audiodev', 'none,id=snd0', '-device', 'ich9-intel-hda', '-device', 'hda-duplex,audiodev=snd0', '-drive', 'file=arch.raw,if=none,format=raw,discard=unmap,id=target', '-device', 'virtio-blk-device,drive=target', '-netdev', 'tap,id=net0,ifname=qemutap0,script=no,downscript=no', '-device', 'virtio-net-device,netdev=net0,mac=52:54:00:56:4d:01', '-kernel', 'microvm-bzImage', '-append', 'console=ttyS0 root=/dev/vda rw rootfstype=ext4']

# EACH WAIT, AND ITS OWN BUDGET IN SECONDS: what the console must say, and how long it may take.
WAITS = [('login', 180), ('GNOME Display Manager', 180), ('gdm-capture: socket=wayland', 300)]

SETTLE_SECONDS = 25
DISK_SIZE = 0          # GiB; 0 means the disk arrives from ghcr


def _create_disk(path: pathlib.Path, gigabytes: int) -> None:
    """An empty qcow2, made HOST-SIDE because it is a file and not a machine."""
    import subprocess
    r = subprocess.run(["qemu-img", "create", "-f", "qcow2", str(path), "%dG" % gigabytes],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("qemu-img create: %s" % (r.stderr or r.stdout))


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

    THE WALK NAMES FILES WITHOUT A DIRECTORY - `file=arch.qcow2`, and `microvm-bzImage` as the value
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
    """`arch.raw.zst` -> `arch.raw`, WITH THE HOLES KEPT.

    `--sparse` IS THE WHOLE POINT: the build wrote a 16 GiB disk of which ~1 GiB has blocks, and a
    plain `zstd -d` would write all 16 GiB. The guest only needs the file to be 16 GiB APPARENT with
    the data blocks allocated, which is exactly what `--sparse` restores.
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
    # the console line the session prints when it is up - used to decide whether to dump Xorg.0.log
    session_marker = next((w for w, _ in WAITS if w.startswith("ARCH-SESSION-STARTING") or "socket=" in w), "")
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
                        overlay=False, timeout_sec=BOOT_TIMEOUT)
        step.note("qemu answered")

    # = RECORD THE DESKTOP, BECAUSE A PASSING ASSERTION IS NOT A PICTURE =================
    #
    # The mp4 is the evidence a person watches, AND the source of the reference frame this desktop
    # will be compared against next run. It starts AFTER the launch (there is nothing to sample before
    # qemu is up) and is stopped in `finally`, so a leg that fails mid-wait still leaves its video -
    # which is exactly when it is worth most.
    recording = False
    try:
        await vm.start_recording(str(work / ("%s.mp4" % os.path.basename(os.path.dirname(__file__)))),
                                 fps=1)
        recording = True
        log_step("recording", "started, 1 fps")

        for wanted, seconds in WAITS:
            async with budget(seconds, "the console says %r" % wanted) as step:
                await wait_console(step, console, wanted)

        # A GUEST AT A PROMPT FOR A WHILE, so the recording is a machine that stayed up rather than a
        # boot log that scrolled past.
        async with budget(SETTLE_SECONDS + 5, "sit at the console") as step:
            await step.sleep(SETTLE_SECONDS)

        # A DESKTOP THAT PAINTED IS NOT A DESKTOP THAT EXISTS: two questions about ONE frame, because
        # "not black" has two failure shapes. A machine with no GPU records a uniformly BLACK frame; a
        # shell that started but never painted records a uniformly COLOURED one, whose mean is fine and
        # whose spread is zero. MEASURED on a real desktop: mean 59, spread 21 - against 0.0 and 0.03.
        # = THE FRAME COMES FROM THE GUEST'S OWN GRIM, NOT QEMU'S SCANOUT =================
        #
        # MEASURED (host-run CI): a 3D-accelerated guest (virtio-gpu-gl OR virtio-vga-gl under
        # `-display egl-headless`) makes QEMU's `screendump format=png` answer `no surface` while
        # mutter holds the GL scanout - so `vm.screenshot()` cannot read a frame even though the
        # desktop is up and Wayland is live (`gdm-capture: socket=wayland-0`). This is the same reason
        # mangowm uses grim: the compositor's OWN capture reads the framebuffer that host scanout does
        # not. So the frame is a `grim` capture taken INSIDE the guest over QGA, base64'd out, decoded,
        # and measured exactly as before.
        frame = None
        try:
            # GRIM RUNS AS THE SESSION OWNER (vmuser), NOT root: QGA `exec` is root, and a root process
            # cannot open vmuser's Wayland socket (wrong XDG_RUNTIME_DIR/uid). The socket lives under
            # /run/user/<vmuser-uid>; find it, then `runuser -u vmuser` grim into a file, base64 it,
            # and print grim's stderr if it produced nothing so the next run NAMES the reason.
            grim_cmd = (
                "sh -c 'U=$(id -u vmuser); D=/run/user/$U; "
                "ls -l $D/wayland-* 2>&1 >/dev/null; "
                # GNOME/mutter does NOT expose wlr-screencopy, so grim answers `compositor doesn't
                # support the screen capture protocol` (MEASURED). The GNOME capture is gnome-screenshot
                # (or the org.gnome.Shell.Screenshot D-Bus), run as the session owner.
                # GNOME'S OWN SCREENSHOT D-BUS, CALLED WITH THE SESSION'S BUS. MEASURED: gnome-screenshot
                # via runuser answers `Screenshot is not allowed` (AccessDenied) - the QGA-spawned
                # process has no session bus / polkit, so the shell refuses. The right call is the
                # org.gnome.Shell.Screenshot method ON the session's own bus: we take the running
                # session's DBUS_SESSION_BUS_ADDRESS from loginctl/the user's environment and gdbus it.
                "env XDG_RUNTIME_DIR=$D WAYLAND_DISPLAY=wayland-0 "
                "DBUS_SESSION_BUS_ADDRESS=unix:path=$D/bus "
                "runuser -u vmuser -- env XDG_RUNTIME_DIR=$D DBUS_SESSION_BUS_ADDRESS=unix:path=$D/bus "
                "gdbus call --session --dest org.gnome.Shell.Screenshot --object-path /org/gnome/Shell/Screenshot "
                "--method org.gnome.Shell.Screenshot.Screenshot false false /tmp/g.png 2>/tmp/gerr; "
                "echo \"shot-rc=$?\"; cat /tmp/gerr; "
                "ls -l /tmp/g.png 2>&1; echo ---B64---; base64 -w0 /tmp/g.png 2>/dev/null'")
            doc = await vm._post({"command": "qga", "text": "exec " + grim_cmd, "timeout_sec": 60})
            import base64 as _b64, io as _io
            out = doc.get("output") or ""
            raw = out.split("---B64---", 1)[1].strip() if "---B64---" in out else ""
            if raw:
                png = _b64.b64decode(raw, validate=False)
                from easyvm import Frame
                from PIL import Image as _Img
                _im = _Img.open(_io.BytesIO(png))
                frame = Frame(png=png, width=_im.width, height=_im.height)
                log_step("screen source", "guest grim png (%d bytes)" % len(png))
            else:
                log_step("screen source", "grim produced no output; guest said: %s" % out[-600:].replace("\n", " | "))
        except Exception as e:  # noqa: BLE001
            log_step("grim capture failed", str(e))

        if frame is None:
            # LAST RESORT: the host scanout, which may still work on a guest whose GL is idle.
            frame = await vm.screenshot()
            log_step("screen source", "qemu framebuffer (grim unavailable)")
        rect = [0, 0, 1024, 768]
        mean = await asyncio.to_thread(frame.mean_brightness, rect)
        spread = await asyncio.to_thread(frame.brightness_spread, rect)
        log_step("screen", "mean %.1f, spread %.1f" % (mean, spread))
        assert 1 <= mean <= 255, "the screen is not black: mean is %.1f, outside [1, 255]" % mean
        assert 1 <= spread <= 128, "the screen is not one flat colour: spread is %.1f, outside [1, 128]" % spread

        text = console.read_text(errors="replace")
        log_step("console", "%d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))
    finally:
        # = DUMP THE X SERVER LOG WHEN THE SESSION NEVER MARKED ==========================
        try:
            txt = console.read_text(errors="replace")
        except FileNotFoundError:
            txt = ""
        # DUMP ON ANY REACH-THE-FINALLY EVENT, not only a missing marker: MEASURED, the marker can
        # print while Xorg has ALREADY died (session.sh prints it, then X terminates), and the screen
        # is black - so the log is what names the reason either way. Guarded on an exception having
        # unwound through here (success returns before the dump would matter, but a dump is harmless).
        if True:
            try:
                doc = await vm._post({"command": "qga", "text": "exec tail -60 /tmp/Xorg.0.log 2>&1",
                                      "timeout_sec": 30})
                log_step("Xorg.0.log", (doc.get("output") or "(none)")[-2000:])
            except Exception as e:  # noqa: BLE001
                log_step("Xorg.0.log unavailable", str(e))

        # = WHY GDM PICKED X11: THE GUEST'S OWN gdm/gnome-shell/mutter JOURNAL ==============
        #
        # MEASURED: with virtio-gpu-gl + egl-headless the guest BOOTS and GDM runs, but the marker is
        # still `gdm-capture: socket=x11` - so mutter's Wayland backend did not come up INSIDE the
        # guest. The reason is only in the guest's journal (EGL/GBM/render-node errors from
        # gnome-shell), which the serial console never prints. Query it over QGA on any failure.
        # Each command is independent and best-effort: a guest without a working qga just says so.
        for label, cmd in (
            ("guest /dev/dri + card/render nodes",
             "ls -l /dev/dri 2>&1; echo ---; ls -l /dev/dri/by-path 2>/dev/null"),
            ("gdm custom.conf",
             "cat /etc/gdm/custom.conf 2>&1; echo ---GDM3---; cat /etc/gdm3/custom.conf 2>&1"),
            ("gnome-shell/mutter EGL errors (journal)",
             "journalctl -b --no-pager 2>/dev/null | grep -iE 'gnome-shell|mutter|egl|gbm|kmsro|render|wayland|X11|xwayland' | tail -60"),
            ("GDM session type decision",
             "journalctl -b -u gdm --no-pager 2>/dev/null | tail -40; echo ---; "
             "loginctl show-session $(loginctl list-sessions --no-legend 2>/dev/null | awk 'NR==1{print $1}') -p Type 2>&1"),
            ("guest mesa drivers + libEGL",
             "ls /usr/lib/dri/ 2>/dev/null; echo ---; ls -l /usr/lib/libEGL* 2>&1; "
             "echo ---; env | grep -iE 'EGL|GL|MESA' || echo no-gl-env"),
        ):
            try:
                doc = await vm._post({"command": "qga", "text": "exec " + cmd, "timeout_sec": 30})
                log_step("guest: " + label, (doc.get("output") or "(none)")[-3000:])
            except Exception as e:  # noqa: BLE001
                log_step("guest qga unavailable: " + label, str(e))
        # = DUMP qemu's OWN STDERR. THE DAEMON WRITES IT TO <work>/qemu.log (shared with this job).
        #
        # MEASURED: when qemu rejects an argument (`-display egl-headless` / `virtio-gpu-gl` on a host
        # with no working EGL) it EXITS before QMP and the daemon's message says only "qemu's own output
        # is above" - which is the daemon container's log, gone when the runner ends. The process is
        # made to also write qemu.log beside the disk, so a failed boot can NAME the qemu error here.
        try:
            ql = work / "qemu.log"
            if ql.exists():
                log_step("qemu.log", ql.read_text(errors="replace")[-2500:])
            else:
                log_step("qemu.log", "(no qemu.log; the boot never reached qemu or it wrote no stderr)")
        except Exception as e:  # noqa: BLE001
            log_step("qemu.log unavailable", str(e))
        # STOP THE RECORDING FIRST (so the shutdown is in the video), THEN THE MACHINE.
        if recording:
            try:
                rec = await vm.stop_recording()
                log_step("recording", "%s, %d frames, %.0fs" % (rec.path, rec.frames, rec.seconds))
            except Exception as e:  # noqa: BLE001 - a failed encode must not hide the real result
                log_step("recording not stopped", str(e))
        await vm.stop()
    log_step("microvm: booted, reached its console, and stopped")
