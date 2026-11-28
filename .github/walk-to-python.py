#!/usr/bin/env python3
"""Turn every microvm `console.walk` into a `console.py`, without re-typing its qemu arguments.

= WHY A GENERATOR AND NOT 37 HAND-WRITTEN FILES ======================================

    The qemu argv in each walk was MEASURED on a real guest - `-m 1536` for nixos, `-append ...
    init=/nixos-system/init`, netbsd's `-kernel MICROVM` with no initramfs at all. A transcription
    that got one of those wrong would produce a leg that boots a machine and waits 180 seconds for a
    prompt that cannot come, and the failure would look like a guest problem.

    So the argv is PARSED OUT OF THE WALK and written into the Python file as a list literal. The
    walk stays in the tree until the python leg is green, and this script is what keeps the two in
    step: run it again after a walk changes.

= WHAT IS NOT AUTOMATIC ===============================================================

    The waits. A walk says `until "login" from console timeout 180`, and this becomes a
    `wait_console(step, console, "login")` inside a `budget(180, ...)`. That is mechanical for the
    console walks; the desktops' `see:`/`check` steps are NOT, and this script refuses a walk it
    cannot translate rather than guessing.

Usage:
    python3 .github/walk-to-python.py alpine-microvm/steps/console.walk
    python3 .github/walk-to-python.py --all
"""

from __future__ import annotations

import re
import sys
import pathlib

class Unsupported(Exception):
    """The walk does something this generator does not translate - it says so rather than guess."""


def parse(path: pathlib.Path) -> dict:
    """Read a console walk into the facts a Python file needs.

    A LINE-BY-LINE STATE MACHINE RATHER THAN ONE REGEX, because the boot step spans six lines and a
    regex for it was the first thing tried - it matched nothing on all eight walks, and a regex that
    silently matches nothing is worse than a parser that raises.
    """
    import ast

    lines = path.read_text().splitlines()
    name = path.parent.parent.name.replace("-microvm", "")
    needs: list[str] = []
    disk = ""
    machine = ""
    args: list[str] = []
    boot_timeout = 0
    waits: list[tuple[str, int]] = []
    settle = 0
    screen_read = False
    screen_checks: list[tuple] = []
    disk_size = 0

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()

        # step "needs a b c"
        if stripped.startswith('step "needs '):
            inside = stripped[len('step "needs '):].rstrip('"')
            needs = inside.split()
            i += 1
            continue

        # `disk` IS TWO SHAPES, and they are different actions:
        #     step "disk arch.qcow2"   / disk arch.qcow2        - the file already exists
        #     step "make a disk ..."   / disk / file x / size N - CREATE it, N GiB
        # A walk that creates its disk is one whose guest is not already on it, and a generated
        # script that treated the two the same would boot an empty file.
        if stripped.startswith('step "disk '):
            disk = stripped[len('step "disk '):].rstrip('"')
            i += 1
            continue
        if stripped.startswith('step "make a disk'):
            j = i + 1
            f = size = 0
            while j < len(lines) and not lines[j].startswith("step "):
                inner = lines[j].strip()
                if inner.startswith("file "):
                    disk = inner.split()[1]
                elif inner.startswith("size "):
                    size = int(inner.split()[1])
                j += 1
            if disk and size:
                disk_size = size
                i = j
                continue

        # step "boot as a microvm ..." then: boot / machine "..."/ args [[...]] / timeout N
        if stripped.startswith('step "boot as a microvm'):
            # THE `timeout` ON THE BOOT STEP IS THE BUDGET, and it is inside the step's block, so the
            # block runs to the next `step` at column 0.
            j = i + 1
            while j < len(lines) and not lines[j].startswith("step "):
                inner = lines[j].strip()
                if inner.startswith('machine "'):
                    machine = inner[len('machine "'):].rstrip('"')
                elif inner.startswith("args "):
                    # THE ARGV IS A LITERAL: a list of lists of strings. `literal_eval` is the same
                    # parse Python will do with the generated code, so nothing is re-typed by hand.
                    pairs = ast.literal_eval(inner[len("args "):])
                    args = [x for pair in pairs for x in pair]
                elif inner.startswith("timeout "):
                    boot_timeout = int(inner.split()[1])
                j += 1
            i = j
            continue

        # step "the console will say \"x\""  /  until x  /  from console  /  timeout N
        #
        # THE WANTED TEXT COMES FROM THE `until` LINE, NOT FROM THE STEP'S NAME. The name has the
        # text inside escaped quotes and every attempt to unescape it here produced
        # `step "the console will say \"vda` - a wait for a sentence the guest never prints, which
        # would sit 180 seconds and report the wrong thing. `until` is the line that means it.
        if stripped.startswith('step "the console will say'):
            wanted = ""
            seconds = 0
            j = i + 1
            while j < len(lines) and not lines[j].startswith("step "):
                inner = lines[j].strip()
                if inner.startswith("until "):
                    arg = inner[len("until "):]
                    # `until "GNOME Display Manager"` and `until login` are both legal; the quotes
                    # are the walk's, not the console's.
                    wanted = arg[1:-1] if arg.startswith('"') and arg.endswith('"') else arg
                elif inner.startswith("timeout "):
                    seconds = int(inner.split()[1])
                j += 1
            if wanted and seconds:
                waits.append((wanted, seconds))
            i = j
            continue

        # step "wait 20s" - AND ONLY THAT SHAPE. `step "wait for the console to say ..."` is a
        # CONSOLE WAIT with a different name, and a prefix match on `step "wait ` read its text as a
        # number (`int('for the console...')`).
        m_wait = re.fullmatch(r'step "wait (\d+)s"', stripped)
        if m_wait:
            settle = int(m_wait.group(1))
            i += 1
            continue

        # step "wait for the console to say \"x\", waiting up to Ns"  /  until x  /  from console
        if stripped.startswith('step "wait for the console to say'):
            wanted = ""
            seconds = 0
            j = i + 1
            while j < len(lines) and not lines[j].startswith("step "):
                inner = lines[j].strip()
                if inner.startswith("until "):
                    arg = inner[len("until "):]
                    wanted = arg[1:-1] if arg.startswith('"') and arg.endswith('"') else arg
                elif inner.startswith("timeout "):
                    seconds = int(inner.split()[1])
                j += 1
            if wanted and seconds:
                waits.append((wanted, seconds))
            i = j
            continue

        # THE CAPTURE STEP, WHICH TWO VERBS NAME:
        #     step "read the whole screen as \"screen\""      (`read`)
        #     step "see the whole screen as \"page\""        (`see`)
        # Both mean "take a frame for the checks below", and matching only the first made a `see`
        # fall through to the check parser, which then read `mode ''` and refused the file.
        if stripped.startswith('step "read the whole screen') or \
                stripped.startswith('step "see'):
            screen_read = True
            i += 1
            continue

        # A `check` STEP AGAINST THE CAPTURED FRAME:
        #
        #   step "the screen is not black"      mode mean_between   range [1, 255]
        #   step "the screen is not one flat colour"  mode spread_between  range [1, 128]
        #   step "the bar is there"             mode mean_between   range [3, 255]  rect [0,744,1024,768]
        #
        # THE THIRD SHAPE IS WHY THIS MATCHES ANY `check`, not the two sentence openings: a qtile
        # desktop asserts on its BAR's rectangle rather than the whole screen, and a generator that
        # only knew the first two would have dropped that assertion - a test that passes without
        # checking what it claims.
        if stripped.startswith('step "') and "check" in "\n".join(
                lines[i + 1:i + 8]):
            mode = ""
            lo = hi = 0
            rect = None
            j = i + 1
            while j < len(lines) and not lines[j].startswith("step "):
                inner = lines[j].strip()
                if inner.startswith("mode "):
                    mode = inner.split()[1]
                elif inner.startswith("range "):
                    lo, hi = ast.literal_eval(inner[len("range "):])
                elif inner.startswith("rect "):
                    raw_rect = inner[len("rect "):].strip()
                    if not raw_rect.startswith("["):
                        # A NAMED REGION - `rect middle`, `rect "bottom 4.5%"`. It is the walkthrough
                        # language's own rectangle vocabulary, and there is no Python equivalent
                        # without inventing one. Refusing by name beats guessing a rectangle that
                        # might be wrong: an assertion against the wrong region passes for ever.
                        raise Unsupported("a named region %r has no coordinate form" % raw_rect)
                    rect = ast.literal_eval(raw_rect)
                j += 1
            if mode not in ("mean_between", "spread_between", "text"):
                raise Unsupported("screen check mode %r" % mode)
            if mode == "text":
                j2 = i + 1
                words: list[str] = []
                while j2 < len(lines) and not lines[j2].startswith("step "):
                    inner = lines[j2].strip()
                    if inner.startswith("words "):
                        # `words [[Alpine]]` AND `words [[install], [ubuntu]]` - the words inside are
                        # BARE IDENTIFIERS, not quoted strings, so `literal_eval` raises on them.
                        # They are split on the brackets and commas instead.
                        raw = inner[len("words "):]
                        words = [w.strip().strip('"\'') for w in
                                 raw.replace("[[", "").replace("]]", "").split(",") if w.strip()]
                    j2 += 1
                screen_checks.append((stripped.split('"')[1], "text", words, 0, rect))
                i = j2
                continue
            screen_checks.append((stripped.split('"')[1], mode, lo, hi, rect))
            i = j
            continue

        # ANY OTHER STEP IS NOT PART OF THE CONSOLE SHAPE. The desktops add `see:`/`check` steps and
        # this generator refuses them rather than dropping them silently - a dropped assertion is a
        # test that passes without checking anything.
        if stripped.startswith("step ") and not stripped.startswith(
                ('step "stop the machine', 'step "publish')):
            raise Unsupported("step %r is not part of the console shape" % stripped[:60])

        i += 1

    if not needs:
        raise Unsupported("no `step \"needs ...\"`")
    if not disk:
        raise Unsupported("no `step \"disk ...\"`")
    if not args or not machine:
        # A PURE READING EXAMPLE - `reading-example.walk` - has no boot, no disk and no guest: it
        # demonstrates `read:`/`check:` against a frame supplied by a previous step. It is not a leg
        # and translating it into a script that boots nothing would be a file that always passes.
        raise Unsupported("no boot step: this is a reading example, not a leg")
    if not waits:
        raise Unsupported("no `until ... from console`")

    return {"name": name, "dir": path.parent.parent.as_posix(),
            "walk": path.as_posix(), "needs": needs, "disk": disk,
            "boot_timeout": boot_timeout, "machine": machine,
            "args": args, "waits": waits, "settle": settle,
            "screen": screen_read, "checks": screen_checks, "disk_size": disk_size}


SCREEN_BLOCK = '''
    # A DESKTOP THAT PAINTED IS NOT A DESKTOP THAT EXISTS: two questions about ONE frame, because
    # "not black" has two failure shapes. A machine with no GPU records a uniformly BLACK frame; a
    # shell that started but never painted records a uniformly COLOURED one, whose mean is fine and
    # whose spread is zero. MEASURED on a real desktop: mean 59, spread 21 - against 0.0 and 0.03.
    frame = await vm.screenshot()
    rect = {rect!r}
    mean = await asyncio.to_thread(frame.mean_brightness, rect)
    spread = await asyncio.to_thread(frame.brightness_spread, rect)
    log_step("screen", "mean %.1f, spread %.1f" % (mean, spread))
{checks}
'''

TEMPLATE = '''#!/usr/bin/env python3
"""{name} — the console walk, as coroutines.

GENERATED FROM `{walk}` BY `.github/walk-to-python.py`, AND THEN OWNED BY A PERSON.

    The qemu argv below is PARSED OUT OF THAT WALK, not re-typed: every value in it was measured on
    a real guest (`-m`, `{machine}`), and a transcription that got one wrong would boot a
    machine and wait {boot}s for a prompt that cannot come.

WHAT IT DOES

    needs   {needs_lines}
    boot    a microvm from a kernel and an initramfs over a disk that is already a system
    wait    the console reaches {wait_count} point(s), each with its own budget
    sit     {settle} seconds at the prompt, so the recording is a machine that stayed up
    stop    the machine, which releases /dev/kvm for the next leg

THE CONSOLE IS READ AS A FILE, because a microvm has no display: `<work>/console.log` is the
machine's whole output and the two containers share that directory. `-serial file:` is in the argv
for the same reason - `launch` takes a verbatim argv, so the engine adds only its own sockets.
"""

from __future__ import annotations

import asyncio
import os
import pathlib

from easyvm.asyncvm import AsyncEasyVM, budget
from easyvm.progress import step as log_step

# THE THREE FILES THIS GUEST NEEDS, from its own walk's `needs:`. The install stage pulls them from
# ghcr by tag; `stage-python.yml`'s `assets` map names the mapping.
NEEDS = {needs!r}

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
MACHINE = {machine!r}

# THE CONSOLE THE WAITS READ, named once and ABOVE the vector that uses it.
SERIAL_LOG = "/work/console.log"
DISK = {disk!r}
BOOT_TIMEOUT = {boot_timeout}
# THE WHOLE VECTOR, `-machine` FIRST - the walk's own string, unmodified.
#
# `-serial file:` IS ALSO NOT IN `args:`, AND ITS ABSENCE IS THE SAME KIND OF BUG. MEASURED on run
# 46183493382, the first run with KVM working: qemu started, ran 186 seconds, and the wait for `vda`
# expired with `console tail: (no console yet)` - because this stage reads `<work>/console.log` and
# NOTHING WAS WRITING IT. The walk's `-chardev socket,id=qga0` + `-device isa-serial,chardev=qga0` is
# the GUEST AGENT's serial port; the console a step polls is `-serial file:`, which a walkthrough
# engine contributed and a verbatim `launch` does not.
#
# THE PATH IS THE DAEMON'S, because qemu opens it: `_daemon_paths` rewrites `file=` and the kernel,
# and this one is added already absolute.
ARGS = ["-machine", MACHINE] + {args!r} + ["-serial", "file:" + SERIAL_LOG]

# EACH WAIT, AND ITS OWN BUDGET IN SECONDS: what the console must say, and how long it may take.
WAITS = {waits!r}

SETTLE_SECONDS = {settle}
DISK_SIZE = {disk_size}          # GiB; 0 means the disk arrives from ghcr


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
        tail = text[-300:].replace("\\n", " | ") if text else "(no console yet)"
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


async def run(vm: AsyncEasyVM, work: pathlib.Path) -> None:
    daemon_work = os.environ.get("EASYVM_DAEMON_WORK", "/work")
    console = work / "console.log"

    for name in NEEDS:
        if not (work / name).exists():
            raise SystemExit("no %s in %s - the assets pull step must run first" % (name, work))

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

    for wanted, seconds in WAITS:
        async with budget(seconds, "the console says %r" % wanted) as step:
            await wait_console(step, console, wanted)

    # A GUEST AT A PROMPT FOR A WHILE, so the recording is a machine that stayed up rather than a
    # boot log that scrolled past.
    async with budget(SETTLE_SECONDS + 5, "sit at the console") as step:
        await step.sleep(SETTLE_SECONDS)

{screen_block}
    text = console.read_text(errors="replace")
    log_step("console", "%d bytes, ends with %r" % (len(text), text.strip().splitlines()[-1]))

    await vm.stop()
    log_step("microvm: booted, reached its console, and stopped")
'''


def write(p: dict) -> pathlib.Path:
    walk = p["walk"]
    body = TEMPLATE.format(
        name=p["name"], walk=walk, machine=p["machine"],
        boot=p["boot_timeout"], settle=p["settle"], disk=p["disk"], args=p["args"],
        waits=p["waits"], boot_timeout=p["boot_timeout"],
        wait_count=len(p["waits"]),
        needs=p["needs"], needs_lines=", ".join(p["needs"]),
        screen_block=_render_screen(p), disk_size=p["disk_size"],
    )
    # THE NAME COMES FROM THE WALK, so `vga-console.walk` -> `vga-console.py` and a second walk in
    # one distribution does not overwrite the first. A desktop walk would otherwise write
    # `console.py` over `console.walk`'s translation, which is a silent loss of a leg.
    out = pathlib.Path(p["dir"]) / "steps" / (pathlib.Path(p["walk"]).stem + ".py")
    out.write_text(body)
    return out


def _render_screen(p: dict) -> str:
    """The screen-check block, or a comment saying the guest has no display.

    THE ASSERTIONS ARE THE WALK'S OWN NUMBERS, not invented here: `mean_between [1, 255]` means "not
    uniformly black" and `spread_between [1, 128]` means "not one flat colour". A desktop walk that
    had neither would be a leg that boots a machine and asserts nothing about what it painted.
    """
    if not p["screen"]:
        return "    # NO SCREEN CHECK: this guest has no display adapter, so the console is the sensor."
    checks = []
    for name, mode, lo, hi, rect in p["checks"]:
        if mode == "text":
            # `mode: text` WITH `words: [[Alpine]]` - every listed word must appear in the region.
            # It is a DIFFERENT QUESTION from brightness: a console can be nearly black and still
            # say the right thing, which is exactly what a text-mode guest is.
            words = lo  # the list is packed into the `lo` slot by the parser
            checks.append(
                '    assert asyncio.to_thread(frame.says, {words!r}, {rect!r}).__await__() is not None'
                .format(words=words, rect=rect))
            checks[-1] = (
                '    says = await asyncio.to_thread(frame.says, {words!r}, {rect!r})\n'
                '    log_step("text", "%r -> %s" % ({words!r}, frame.text_in({rect!r})[:120]))\n'
                '    assert says, "{name}: the screen does not say {words}"'
                .format(words=words, rect=rect, name=name))
            continue
        probe = "mean" if mode == "mean_between" else "spread"
        # BUILT BY CONCATENATION, NOT `%`-FORMATTING: the assert's own message uses `%.1f`, and a
        # `%`-format over the line that contains one is how this raised `unsupported format
        # character '('` the first time.
        checks.append(
            '    assert {lo} <= {p} <= {hi}, "{name}: {p} is %.1f, outside [{lo}, {hi}]" % {p}'
            .format(lo=lo, p=probe, hi=hi, name=name))
    return SCREEN_BLOCK.format(
        rect=p["checks"][0][4] if p["checks"] else [0, 0, 1024, 768],
        checks="\n".join(checks))


def main(argv: list[str]) -> int:
    import ast
    if len(argv) < 2:
        print(__doc__)
        return 2
    if argv[1] == "--all":
        files = sorted(pathlib.Path(".").glob("*-microvm/steps/console.walk"))
    else:
        files = [pathlib.Path(a) for a in argv[1:]]
    for f in files:
        try:
            p = parse(f)
        except Unsupported as e:
            print("SKIP %-52s %s" % (f, e))
            continue
        out = write(p)
        ast.parse(out.read_text())          # the generated file must at least be Python
        print("WROTE %-50s %d wait(s), %d args" % (out, len(p["waits"]), len(p["args"])))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))