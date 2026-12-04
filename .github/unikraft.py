#!/usr/bin/env python3
"""easyvm — build a real Unikraft unikernel that boots on QEMU `-machine microvm`.

    python3 .github/unikraft.py --work /work

= WHAT IT PRODUCES ===================================================================

    unikraft-kernel    the unikernel ELF, booted as `qemu -machine microvm -kernel ...`

= WHY MULTIBOOT, AND NOT FIRECRACKER/PVH ==============================================

Unikraft's `kvm` platform has several boot protocols. The two that matter here:

    KVM_BOOT_PROTO_LXBOOT      the Linux 64-bit boot protocol - FIRECRACKER'S OWN loader.
                               QEMU's `-machine microvm` DOES NOT use this; it wants a
                               PVH ELF note ("Error loading uncompressed kernel without
                               PVH ELF note"). Unikraft emits no PVH note, so an Lxboot
                               image boots on Firecracker but NOT on qemu microvm.
    KVM_BOOT_PROTO_MULTIBOOT   QEMU's built-in multiboot loader. `-machine microvm` CAN load
                               a multiboot ELF with `-kernel` (MEASURED: it boots and prints
                               the Unikraft banner under `-machine microvm`).

So the microvm-bootable Unikraft build is QEMU + MULTIBOOT, and that is what this builds.

= THE ONE-LINE SOURCE PATCH ==========================================================

`lib/ukboot/boot.c` calls the `__init_array` constructors as `(*ctorfn)(argc, argv)` while
`uk_ctor_func_t` is `void (*)()`. With gcc 15 that is a hard error ("too many arguments to
function '*ctorfn'; expected 0, have 2") - it is a genuine upstream ABI bug, present in
RELEASE-0.16.3 and in main. This build applies the minimal, behaviour-preserving cast so the
tree compiles; the constructor is still called with (argc, argv) as the code intends.

= PINNED ==============================================================================

RELEASE-0.16.3 is pinned (a release, not `stable`/main, so the build does not drift under us).
The libs used are the ones INSIDE the unikraft core repo (lib/ukboot, lib/nolibc, ...), so
there are no external `lib-*` repos to fetch.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys

VERSION = "RELEASE-0.16.3"
CORE = "https://github.com/unikraft/unikraft"
OUT = "unikraft-kernel"

# Boot protocol: QEMU + multiboot (the only combination `-machine microvm` accepts from Unikraft).
CONFIG = """\
CONFIG_PLAT_KVM=y
CONFIG_ARCH_X86_64=y
CONFIG_KVM_VMM_QEMU=y
CONFIG_KVM_BOOT_PROTO_MULTIBOOT=y
CONFIG_LIBUKBOOT=y
CONFIG_LIBUKBOOT_INITALL=y
CONFIG_LIBUKBOOT_MAINTHREAD=y
CONFIG_LIBNOLIBC=y
CONFIG_LIBUKDEBUG=y
CONFIG_LIBUKDEBUG_PRINTK=y
CONFIG_LIBUKDEBUG_PRINTK_INFO=y
CONFIG_LIBUKALLOC=y
CONFIG_LIBUKALLOCBBUDDY=y
CONFIG_LIBUKARGPARSE=y
CONFIG_LIBUKCONSOLE=y
CONFIG_LIBUKSCHED=y
CONFIG_LIBUKSCHEDCOOP=y
CONFIG_LIBUKTIME=y
"""

APP_MAIN = r"""#include <stdio.h>

int main(int argc, char *argv[])
{
    printf("HELLO-FROM-UNIKRAFT\n");
    printf("unikernel: unikraft " UNIKRAFT_VERSION_STR "\n");
    printf("argc=%d\n", argc);
    return 0;
}
"""


def say(msg: str) -> None:
    print("unikraft: %s" % msg, flush=True)


def run(argv, *, cwd=None, step=""):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join((r.stdout + r.stderr).splitlines()[-30:])
        raise SystemExit("unikraft: %s failed (exit %d):\n%s" % (step or argv[0], r.returncode, tail))
    return r


def build(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    core = work / "unikraft-core"
    if not (core / "Makefile").exists():
        if core.exists():
            shutil.rmtree(core)
        say("cloning unikraft %s" % VERSION)
        run(["git", "clone", "--depth", "1", "--branch", VERSION, CORE, str(core)], step="git clone")

    # = THE ctor ABI PATCH (gcc 15): see the module docstring. =========================
    boot_c = core / "lib" / "ukboot" / "boot.c"
    text = boot_c.read_text()
    bad = "\t\t(*ctorfn)(argc, argv);"
    good = "\t\t((void (*)(int, char **))*ctorfn)(argc, argv);"
    if bad in text:
        boot_c.write_text(text.replace(bad, good, 1))
        say("patched ukboot ctor call (gcc 15 ABI)")

    app = work / "unikraft-app"
    (app / "build").mkdir(parents=True, exist_ok=True)

    # THE APP: one C file that prints a marker the install walk asserts on.
    (app / "main.c").write_text(
        APP_MAIN.replace("UNIKRAFT_VERSION_STR", '"%s"' % VERSION))
    (app / "Makefile.uk").write_text(
        "$(eval $(call addlib,apphelloworld))\n"
        "APPHELLOWORLD_SRCS-y += $(APPHELLOWORLD_BASE)/main.c\n")
    (app / "Makefile").write_text(
        "UK_ROOT ?= %s\n"
        "UK_LIBS ?= %s\n"
        "LIBS :=\n"
        "all:\n"
        "\t@$(MAKE) -C $(UK_ROOT) A=$(CURDIR) L=$(LIBS)\n"
        "$(MAKECMDGOALS):\n"
        "\t@$(MAKE) -C $(UK_ROOT) A=$(CURDIR) L=$(LIBS) $@\n" % (core, core / "lib"))
    (app / ".config").write_text(CONFIG)

    say("resolving config")
    run(["make", "olddefconfig"], cwd=app, step="make olddefconfig")
    say("building unikernel (this compiles the unikraft core)")
    try:
        jobs = int(subprocess.run(["nproc"], capture_output=True, text=True).stdout.strip())
    except ValueError:
        jobs = 2
    run(["make", "-j%d" % max(jobs, 2)], cwd=app, step="make")

    built = app / "build" / "app_qemu-x86_64"
    if not built.exists():
        # THE IMAGE IS NAMED AFTER THE APP DIRECTORY (`<dir>_qemu-x86_64`), so glob broadly.
        cands = [c for c in (app / "build").glob("*_qemu-x86_64")
                 if not c.name.endswith((".dbg", ".bootinfo", ".cmd"))]
        if not cands:
            cands = [c for c in (app / "build").glob("*x86_64")
                     if not c.name.endswith((".dbg", ".bootinfo", ".cmd"))
                     and c.name != "uk-gdb.py"]
        if not cands:
            raise SystemExit("unikraft: build produced no kernel in %s" % (app / "build"))
        built = cands[0]
    out = work / OUT
    shutil.copyfile(built, out)
    out.chmod(0o755)
    say("done: %s (%d KiB)" % (out.name, out.stat().st_size >> 10))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="unikraft.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    work = pathlib.Path(a.work or a.work_pos or __import__("os").environ.get("EASYVM_WORK", "/work"))
    work.mkdir(parents=True, exist_ok=True)
    build(work)
    return 0


if __name__ == "__main__":
    sys.exit(main())
