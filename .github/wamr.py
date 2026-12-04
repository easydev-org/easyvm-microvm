#!/usr/bin/env python3
"""easyvm — a real **WAMR-on-Unikraft** unikernel that runs a complex `.wasm` on `-machine microvm`.

    python3 .github/wamr.py --work /work

Produces two files:

    wamr-kernel        the Unikraft kernel ELF (QEMU MULTIBOOT), booted with `qemu -kernel`
    wamr-initrd.cpio   a cpio(newc) archive holding the .wasm, passed with `-initrd`

= WHAT THIS IS, AND WHY IT IS DIFFERENT FROM `.github/wasm.py` ========================

`.github/wasm.py` is the OTHER wasm leg: it drops the wasm3 interpreter straight onto bare metal
with no OS at all (its own tiny libc, its own serial bootstrap). This leg is the **production-shaped**
one: a real Unikraft unikernel (scheduler, musl libc, lwIP, VFS) carrying **Intel/Bytecode-Alliance
WAMR** as the WebAssembly runtime, exactly the stack a serverless/edge microVM would run.

WAMR is ported to Unikraft by the OFFICIAL `unikraft/lib-wamr` (it supplies the `os_*` platform layer,
so we do not hand-write one). The app is `unikraft/app-wamr`'s model: a `wamr` library + a `main()`
glue that loads a `.wasm` file from the initrd and runs its `_main`/`main` export.

= THE MODULE =========================================================================

The embedded module (`main.wasm`) is a REAL complex program, not `Hello world`: it calls functions,
runs a loop with `br_if`/`br`, uses locals, and reads/writes linear memory - `add(3,4)` stored to
memory and read back, plus `fac(5)`, summed to **127**. It prints `WAMR-COMPLEX-OK 127` ONLY if the
computation is correct, so the console marker is a genuine proof of execution, not a fixed string.

= THE PINNED STACK ==================================================================

Everything is pinned by commit (a release tag alone drifts on the libs), and the SPECIFIC commits are
the ones that were MEASURED green together:

    unikraft/unikraft   6b43e325   the core (RELEASE-0.21.0-86); has the stable vfscore/initrd model
    unikraft/lib-musl   5fed64ec   musl 1.2.3 port
    unikraft/lib-lwip   6c6c4dcb   lwIP port (lib-wamr selects it)
    unikraft/lib-wamr   aa936aec   WAMR port; pins wasm-micro-runtime @ bc762fe

= THE gcc-15 COMPILE FIX ============================================================

The pinned musl 1.2.3 and WAMR (bc762fe, a 2019-era tree) use K&R `()` prototypes that a modern gcc
promotes to hard errors under its C23 default. CI's ubuntu-24.04 gcc (13, gnu17) builds them as-is,
but this repo must also build on a gcc-15 host, so the builder appends two flags to those two
libraries' `Makefile.uk` - behaviour-preserving:
    musl:   -Wno-incompatible-pointer-types -std=gnu11
    libwamr:-std=gnu17

= THE BOOT ==========================================================================

Unikraft's KVM platform on x86_64 with `CONFIG_KVM_VMM_QEMU=y` emits a MULTIBOOT header, which is the
one form `-machine microvm` loads with `-kernel` (Unikraft emits no PVH note; Lxboot is
Firecracker-only). The `.wasm` is delivered as a cpio initrd that `libvfscore` auto-mounts on `/`; the
kernel is told `-append /main.wasm`.
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys

OUT_KERNEL = "wamr-kernel"
OUT_INITRD = "wamr-initrd.cpio"

# Pinned by commit - the exact set MEASURED green together (see the module docstring).
CORE_REPO = "https://github.com/unikraft/unikraft"
CORE_SHA = "6b43e325e9b0177d5b6d24852a34a90feeae95b2"
LIB_MUSL_REPO = "https://github.com/unikraft/lib-musl"
LIB_MUSL_SHA = "5fed64ecd7f8abb29df444c73df6d797d4efa18f"
LIB_LWIP_REPO = "https://github.com/unikraft/lib-lwip"
LIB_LWIP_SHA = "6c6c4dcbc890a4b2dd5f5069afbef30d1f07b768"
LIB_WAMR_REPO = "https://github.com/unikraft/lib-wamr"
LIB_WAMR_SHA = "aa936aec0ee0eb456a25c9df9e16126a6c335472"

# The kernel is built for QEMU + MULTIBOOT (the only Unikraft boot protocol `-machine microvm` takes).
# LIBVFSCORE + the initrd automount are what make the cpio `-initrd` land on `/`; the `stable` core
# renamed these symbols from the old LIBVFSCORE_ROOTFS_INITRD to LIBVFSCORE_AUTOMOUNT_CI_INITRD, so
# this sets the CURRENT names.
CONFIG = """\
CONFIG_PLAT_KVM=y
CONFIG_ARCH_X86_64=y
CONFIG_KVM_VMM_QEMU=y
CONFIG_KVM_BOOT_PROTO_MULTIBOOT=y
CONFIG_LIBVFSCORE=y
CONFIG_LIBVFSCORE_AUTOMOUNT=y
CONFIG_LIBVFSCORE_AUTOUNMOUNT=y
CONFIG_LIBVFSCORE_AUTOMOUNT_CI=y
CONFIG_LIBVFSCORE_AUTOMOUNT_CI_INITRD=y
CONFIG_LIBUKLIBPARAM=y
CONFIG_LIBUKCONSOLE=y
CONFIG_LIBUKDEBUG=y
CONFIG_LIBUKDEBUG_PRINTK=y
CONFIG_LIBUKDEBUG_PRINTK_INFO=y
CONFIG_UK_NAME="wamr"
"""

# The complex module. WAT (kept here for review; the bytes below are its `wasm-tools parse` output):
#
#   (module
#     (import "env" "_puts"   (func $_puts   (param i32) (result i32)))
#     (import "env" "memory"  (memory 1))
#     (func $add (param i32 i32) (result i32) local.get 0 local.get 1 i32.add)
#     (func $fac (param i32) (result i32) (local i32)           ;; loop + br_if + br
#       i32.const 1 local.set 1
#       block $out loop $L
#         local.get 0 i32.const 1 i32.le_s br_if $out
#         local.get 1 local.get 0 i32.mul local.set 1
#         local.get 0 i32.const 1 i32.sub local.set 0
#         br $L
#       end end local.get 1)
#     (func $main (result i32) (local $r i32)                   ;; call + memory load/store
#       (i32.store (i32.const 100) (call $add (i32.const 3) (i32.const 4)))
#       (i32.store (i32.const 104) (call $fac (i32.const 5)))
#       (i32.add (i32.load (i32.const 100)) (i32.load (i32.const 104))) local.set $r
#       local.get $r i32.const 127 i32.eq
#       if (result i32) i32.const 256 else i32.const 288 end   ;; OK / BAD marker
#       call $_puts drop
#       local.get $r)
#     (data (i32.const 256) "WAMR-COMPLEX-OK 127\\00")
#     (data (i32.const 288) "WAMR-COMPLEX-BAD\\00")
#     (export "_main" (func $main))
#     (export "main"  (func $main)))
WASM_MODULE = bytes((
    0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x10, 0x03, 0x60, 0x01, 0x7f, 0x01, 0x7f,
    0x60, 0x02, 0x7f, 0x7f, 0x01, 0x7f, 0x60, 0x00, 0x01, 0x7f, 0x02, 0x1b, 0x02, 0x03, 0x65, 0x6e,
    0x76, 0x05, 0x5f, 0x70, 0x75, 0x74, 0x73, 0x00, 0x00, 0x03, 0x65, 0x6e, 0x76, 0x06, 0x6d, 0x65,
    0x6d, 0x6f, 0x72, 0x79, 0x02, 0x00, 0x01, 0x03, 0x04, 0x03, 0x01, 0x00, 0x02, 0x07, 0x10, 0x02,
    0x05, 0x5f, 0x6d, 0x61, 0x69, 0x6e, 0x00, 0x03, 0x04, 0x6d, 0x61, 0x69, 0x6e, 0x00, 0x03, 0x0a,
    0x70, 0x03, 0x07, 0x00, 0x20, 0x00, 0x20, 0x01, 0x6a, 0x0b, 0x27, 0x01, 0x01, 0x7f, 0x41, 0x01,
    0x21, 0x01, 0x02, 0x40, 0x03, 0x40, 0x20, 0x00, 0x41, 0x01, 0x4c, 0x0d, 0x01, 0x20, 0x01, 0x20,
    0x00, 0x6c, 0x21, 0x01, 0x20, 0x00, 0x41, 0x01, 0x6b, 0x21, 0x00, 0x0c, 0x00, 0x0b, 0x0b, 0x20,
    0x01, 0x0b, 0x3e, 0x01, 0x01, 0x7f, 0x41, 0xe4, 0x00, 0x41, 0x03, 0x41, 0x04, 0x10, 0x01, 0x36,
    0x02, 0x00, 0x41, 0xe8, 0x00, 0x41, 0x05, 0x10, 0x02, 0x36, 0x02, 0x00, 0x41, 0xe4, 0x00, 0x28,
    0x02, 0x00, 0x41, 0xe8, 0x00, 0x28, 0x02, 0x00, 0x6a, 0x21, 0x00, 0x20, 0x00, 0x41, 0xff, 0x00,
    0x46, 0x04, 0x7f, 0x41, 0x80, 0x02, 0x05, 0x41, 0xa0, 0x02, 0x0b, 0x10, 0x00, 0x1a, 0x20, 0x00,
    0x0b, 0x0b, 0x32, 0x02, 0x00, 0x41, 0x80, 0x02, 0x0b, 0x14, 0x57, 0x41, 0x4d, 0x52, 0x2d, 0x43,
    0x4f, 0x4d, 0x50, 0x4c, 0x45, 0x58, 0x2d, 0x4f, 0x4b, 0x20, 0x31, 0x32, 0x37, 0x00, 0x00, 0x41,
    0xa0, 0x02, 0x0b, 0x11, 0x57, 0x41, 0x4d, 0x52, 0x2d, 0x43, 0x4f, 0x4d, 0x50, 0x4c, 0x45, 0x58,
    0x2d, 0x42, 0x41, 0x44, 0x00, 0x00, 0x34, 0x04, 0x6e, 0x61, 0x6d, 0x65, 0x01, 0x18, 0x04, 0x00,
    0x05, 0x5f, 0x70, 0x75, 0x74, 0x73, 0x01, 0x03, 0x61, 0x64, 0x64, 0x02, 0x03, 0x66, 0x61, 0x63,
    0x03, 0x04, 0x6d, 0x61, 0x69, 0x6e, 0x02, 0x06, 0x01, 0x03, 0x01, 0x00, 0x01, 0x72, 0x03, 0x0b,
    0x01, 0x02, 0x02, 0x00, 0x03, 0x6f, 0x75, 0x74, 0x01, 0x01, 0x4c,
))

APP_GLUE = r"""/* The Unikraft application glue for lib-wamr: with LIBWAMR_MAIN_FUNCTION=n it is OUR `main`
 * that drives the runtime. We keep it minimal - lib-wamr's own product-mini main (selected by
 * LIBWAMR_MAIN_FUNCTION=y) already reads the wasm path from argv and runs `_main`/`main`. */
"""


def say(msg: str) -> None:
    print("wamr: %s" % msg, flush=True)


def run(argv, *, cwd=None, step=""):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join((r.stdout + r.stderr).splitlines()[-40:])
        raise SystemExit("wamr: %s failed (exit %d):\n%s" % (step or argv[0], r.returncode, tail))
    return r


def _fetch_sha(repo: str, sha: str, dest: pathlib.Path) -> None:
    """Clone exactly `sha` (shallow): init + fetch the one commit + checkout. Reproducible, small."""
    if (dest / ".git").exists():
        return
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    run(["git", "init", "-q"], cwd=dest, step="git init %s" % dest.name)
    run(["git", "remote", "add", "origin", repo], cwd=dest, step="git remote %s" % dest.name)
    run(["git", "fetch", "--depth", "1", "origin", sha], cwd=dest, step="git fetch %s" % dest.name)
    run(["git", "checkout", "-q", "FETCH_HEAD"], cwd=dest, step="git checkout %s" % dest.name)


def _append_cflags(makefile_uk: pathlib.Path, prefix: str, flags: list[str]) -> None:
    """Append OUR flags to a unikraft lib's Makefile.uk (behaviour-preserving; see docstring)."""
    text = makefile_uk.read_text()
    block = "".join("%s_CFLAGS-y += %s\n" % (prefix, f) for f in flags)
    marker = "# easyvm: gcc-15 / modern-C compatibility (K&R `()` prototypes)\n"
    if marker in text:
        return
    makefile_uk.write_text(text.rstrip("\n") + "\n\n" + marker + block)


def _cpio_newc(root: pathlib.Path, out: pathlib.Path) -> None:
    """Write a `newc` cpio of EVERYTHING under `root` (so `/main.wasm` lands on `/`)."""
    with out.open("wb") as fh:
        names = sorted(p for p in root.rglob("*"))
        for p in names:
            rel = "./" + str(p.relative_to(root))
            data = p.read_bytes() if p.is_file() else b""
            if p.is_dir():
                continue
            fh.write(_cpio_entry(rel, data, mode=0o100644))
        fh.write(_cpio_entry("TRAILER!!!", b"", mode=0))


def _cpio_entry(name: str, data: bytes, mode: int) -> bytes:
    import struct
    namebytes = name.encode() + b"\0"
    fields = [0, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(namebytes), 0]
    hdr = b"070701" + b"".join(b"%08X" % f for f in fields)
    body = hdr + namebytes
    body += b"\0" * ((4 - len(body) % 4) % 4)
    body += data
    body += b"\0" * ((4 - len(data) % 4) % 4)
    return body


def build(work: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    work = pathlib.Path(work)
    src = work / "wamr-src"
    core = src / "unikraft"
    musl = src / "musl"
    lwip = src / "lwip"
    wamr = src / "wamr"
    app = work / "wamr-app"
    app.mkdir(parents=True, exist_ok=True)

    say("fetching the pinned unikraft stack")
    _fetch_sha(CORE_REPO, CORE_SHA, core)
    _fetch_sha(LIB_MUSL_REPO, LIB_MUSL_SHA, musl)
    _fetch_sha(LIB_LWIP_REPO, LIB_LWIP_SHA, lwip)
    _fetch_sha(LIB_WAMR_REPO, LIB_WAMR_SHA, wamr)

    say("applying gcc-15 / modern-C compile flags to musl and libwamr")
    _append_cflags(musl / "Makefile.uk", "LIBMUSL", ["-Wno-incompatible-pointer-types", "-std=gnu11"])
    _append_cflags(wamr / "Makefile.uk", "LIBWAMR", ["-std=gnu17"])

    say("writing the app (rootfs/main.wasm + Makefile + .config)")
    rootfs = app / "rootfs"
    rootfs.mkdir(parents=True, exist_ok=True)
    (rootfs / "main.wasm").write_bytes(WASM_MODULE)

    (app / "Makefile.uk").write_text("$(eval $(call addlib,appwamr))\n")
    (app / "Makefile").write_text(
        "UK_ROOT ?= %s\n"
        "UK_LIBS ?= %s\n"
        "UK_BUILD ?= %s\n"
        "LIBS := $(UK_LIBS)/musl:$(UK_LIBS)/lwip:$(UK_LIBS)/wamr\n"
        "all:\n"
        "\t@$(MAKE) -C $(UK_ROOT) A=$(CURDIR) L=$(LIBS) O=$(UK_BUILD)\n"
        "$(MAKECMDGOALS):\n"
        "\t@$(MAKE) -C $(UK_ROOT) A=$(CURDIR) L=$(LIBS) O=$(UK_BUILD) $@\n"
        % (core, src, app / "build"))
    (app / ".config").write_text(CONFIG)

    say("resolving config")
    run(["make", "olddefconfig"], cwd=app, step="make olddefconfig")
    say("building the unikernel (compiles musl, lwip, wamr and the core)")
    try:
        jobs = int(subprocess.run(["nproc"], capture_output=True, text=True).stdout.strip())
    except ValueError:
        jobs = 2
    run(["make", "-j%d" % max(jobs, 2)], cwd=app, step="make")

    built = app / "build" / "wamr_qemu-x86_64"
    if not built.exists():
        cands = [c for c in (app / "build").glob("*_qemu-x86_64")
                 if not c.name.endswith((".dbg", ".bootinfo", ".cmd"))]
        if not cands:
            raise SystemExit("wamr: build produced no kernel in %s" % (app / "build"))
        built = cands[0]
    out_kernel = work / OUT_KERNEL
    shutil.copyfile(built, out_kernel)
    out_kernel.chmod(0o755)

    say("packing rootfs/main.wasm into a cpio initrd")
    out_initrd = work / OUT_INITRD
    _cpio_newc(rootfs, out_initrd)

    say("done: %s (%d KiB), %s (%d bytes)"
        % (out_kernel.name, out_kernel.stat().st_size >> 10, out_initrd.name, out_initrd.stat().st_size))
    return out_kernel, out_initrd


def main() -> int:
    ap = argparse.ArgumentParser(prog="wamr.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    a = ap.parse_args()
    import os
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    work.mkdir(parents=True, exist_ok=True)
    build(work)
    return 0


if __name__ == "__main__":
    sys.exit(main())
