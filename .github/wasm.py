#!/usr/bin/env python3
"""easyvm — a WASM-on-bare-metal unikernel: the **wasm3** engine, running an embedded .wasm.

    python3 .github/wasm.py --work /work

Produces `wasm-kernel`, a PVH ELF booted by `qemu -machine microvm -kernel ...`. On boot it runs a
REAL wasm3 engine (the full interpreter, not a toy) over an embedded WASM module, executes the
module's export, and prints the result on the serial console. No Linux, no OS, no host wasm runtime
binary - the kernel IS the runtime.

= WHY wasm3, AND WHY FREESTANDING ====================================================

wasm3 is a small, dependency-light WASM interpreter that can be compiled without an OS. This builds
its core (parse/compile/exec) against a tiny in-repo libc (`wasm-unikernel/include` + `src/libc.c`)
and a one-function WASI shim (`fd_write`), so a WASI module can print. MEASURED: the engine boots on
`-machine microvm` and executes a module with function calls, a loop and linear-memory access to the
correct value.

= THE MODULE ========================================================================

By default the builder embeds a non-trivial module that calls functions, loops with `br_if`, and
reads/writes linear memory (export `run`, result 127); `--wasm <file>` embeds ANY real `.wasm` and
runs its export instead (the engine handles the full instruction set; only the WASI import surface is
limited to fd_write).

= PINNED =============================================================================

wasm3 is pinned to a release tag, cloned at build time into the work dir (not vendored), so the
repository carries only the unikernel glue (libc + kmain + boot).
"""
from __future__ import annotations

import argparse
import pathlib
import shutil
import subprocess
import sys

WASM3_REPO = "https://github.com/wasm3/wasm3"
WASM3_TAG = "28ecb9af6d2040e474a70f7cb7f43666740141fb"
OUT = "wasm-kernel"

# The wasm3 core translation units (host-api files like m3_api_wasi.c need POSIX and are excluded;
# we provide our own fd_write shim).
WASM3_SRCS = [
    "m3_core.c", "m3_env.c", "m3_parse.c", "m3_compile.c", "m3_exec.c", "m3_module.c",
    "m3_function.c", "m3_code.c", "m3_info.c", "m3_bind.c", "m3_validate.c", "m3_xxh64.c",
]

# d_m3HasTypedRefs=0 turns off wasm3's GC/continuation ("stack switching") support: those paths are
# dead weight for a classic interpreter and, in a freestanding build with no thread-local storage,
# they corrupt the runtime's operand-stack accounting (numStackSlots came up wrong), which traps.
#
# d_m3MaxNativeStack is wasm3's guard against blowing the *native* C stack (it is checked at exactly
# op_Call / op_Loop / op_EnterFrame). Its default budget is ~8 MiB - larger than this unikernel's
# 1 MiB boot stack - and a freestanding build (m3_host_none.h) cannot measure the real stack to clamp
# that down, so every `call`/`loop` tripped the guard as "[trap] stack overflow". Set it below the
# real stack (boot.S reserves 1 MiB) so the guard stays active but correct.
CFLAGS = ["-m32", "-D__wasi__", "-Dd_m3HasTypedRefs=0", "-Dd_m3MaxNativeStack=524288",
          "-ffreestanding", "-fno-pic", "-fno-stack-protector",
          "-fno-asynchronous-unwind-tables", "-O2", "-nostdlib", "-nostdinc"]


def say(msg: str) -> None:
    print("wasm: %s" % msg, flush=True)


def run(argv, *, cwd=None, step=""):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join((r.stdout + r.stderr).splitlines()[-30:])
        raise SystemExit("wasm: %s failed (exit %d):\n%s" % (step or argv[0], r.returncode, tail))
    return r


def default_module() -> tuple[bytes, str, int]:
    """A real, non-trivial .wasm that exercises the parts a toy interpreter skips.

    The WAT (generated once with `wasm-tools parse`, embedded here as bytes so the build needs no
    wasm toolchain):

        (module
          (memory 1)
          (func $add (param i32 i32) (result i32) local.get 0 local.get 1 i32.add)
          (func $fac (param i32) (result i32) (local i32)       ;; loop + br_if + br
            i32.const 1 local.set 1
            block $out
              loop $L
                local.get 0 i32.const 1 i32.le_s br_if $out
                local.get 1 local.get 0 i32.mul local.set 1
                local.get 0 i32.const 1 i32.sub local.set 0
                br $L
              end
            end
            local.get 1)
          (func $run (result i32)                               ;; call + memory load/store
            i32.const 0 i32.const 3 i32.const 4 call $add i32.store
            i32.const 0 i32.load
            i32.const 5 call $fac
            i32.add)
          (export "run" (func $run)))

    run() = add(3,4) [stored to/loaded from linear memory] + fac(5) = 7 + 120 = 127.
    """
    mod = bytes((
        0x00, 0x61, 0x73, 0x6d, 0x01, 0x00, 0x00, 0x00, 0x01, 0x10, 0x03, 0x60, 0x02, 0x7f, 0x7f, 0x01,
        0x7f, 0x60, 0x01, 0x7f, 0x01, 0x7f, 0x60, 0x00, 0x01, 0x7f, 0x03, 0x04, 0x03, 0x00, 0x01, 0x02,
        0x05, 0x03, 0x01, 0x00, 0x01, 0x07, 0x07, 0x01, 0x03, 0x72, 0x75, 0x6e, 0x00, 0x02, 0x0a, 0x49,
        0x03, 0x07, 0x00, 0x20, 0x00, 0x20, 0x01, 0x6a, 0x0b, 0x27, 0x01, 0x01, 0x7f, 0x41, 0x01, 0x21,
        0x01, 0x02, 0x40, 0x03, 0x40, 0x20, 0x00, 0x41, 0x01, 0x4c, 0x0d, 0x01, 0x20, 0x01, 0x20, 0x00,
        0x6c, 0x21, 0x01, 0x20, 0x00, 0x41, 0x01, 0x6b, 0x21, 0x00, 0x0c, 0x00, 0x0b, 0x0b, 0x20, 0x01,
        0x0b, 0x17, 0x00, 0x41, 0x00, 0x41, 0x03, 0x41, 0x04, 0x10, 0x00, 0x36, 0x02, 0x00, 0x41, 0x00,
        0x28, 0x02, 0x00, 0x41, 0x05, 0x10, 0x01, 0x6a, 0x0b, 0x00, 0x24, 0x04, 0x6e, 0x61, 0x6d, 0x65,
        0x01, 0x10, 0x03, 0x00, 0x03, 0x61, 0x64, 0x64, 0x01, 0x03, 0x66, 0x61, 0x63, 0x02, 0x03, 0x72,
        0x75, 0x6e, 0x03, 0x0b, 0x01, 0x01, 0x02, 0x00, 0x03, 0x6f, 0x75, 0x74, 0x01, 0x01, 0x4c,
    ))
    return mod, "run", 127


def _c_array(data: bytes) -> str:
    return ",".join("0x%02x" % b for b in data)


def build(work: pathlib.Path, wasm_file: str | None) -> pathlib.Path:
    work = pathlib.Path(work)
    here = pathlib.Path(__file__).resolve().parent.parent
    uk = here / "wasm-unikernel"

    # ---- the module to embed -------------------------------------------------------
    if wasm_file:
        mod = pathlib.Path(wasm_file).read_bytes()
        export, expect = "run", 0    # caller's module is expected to export `run`; adapt if not
        # Best-effort: if the module exports `_start` (WASI), call that instead.
        if b"_start" in mod:
            export, expect = "_start", 0
    else:
        mod, export, expect = default_module()

    # ---- fetch wasm3 ---------------------------------------------------------------
    w3 = work / "wasm3"
    if not (w3 / "source" / "wasm3.h").exists():
        if w3.exists():
            shutil.rmtree(w3)
        say("cloning wasm3 @ %s" % WASM3_TAG)
        # A COMMIT SHA CANNOT BE `--branch`; clone the repo then check the pinned commit out.
        run(["git", "clone", WASM3_REPO, str(w3)], step="git clone wasm3")
        run(["git", "-C", str(w3), "checkout", WASM3_TAG], step="git checkout wasm3")

    # ---- generated module header ---------------------------------------------------
    gen = work / "gen"
    gen.mkdir(parents=True, exist_ok=True)
    (gen / "wasm_module.h").write_text(
        "#ifndef WASM_MODULE_H\n#define WASM_MODULE_H\n#include <stdint.h>\n"
        "static const uint8_t wasm_bytes[] = { %s };\n"
        "static const unsigned wasm_len = sizeof(wasm_bytes);\n"
        "#define WASM_EXPORT \"%s\"\n#define WASM_EXPECT (%d)\n#endif\n"
        % (_c_array(mod), export, expect))

    obj = work / "wasm-build"
    obj.mkdir(parents=True, exist_ok=True)
    gcc_inc = subprocess.run(["gcc", "-m32", "-print-file-name=include"],
                             capture_output=True, text=True).stdout.strip()
    inc = [*CFLAGS, "-I" + str(uk / "include"), "-isystem", gcc_inc,
           "-I" + str(w3 / "source"), "-I" + str(gen)]

    objs = []
    def cc(src, out):
        run(["gcc", *inc, "-c", str(src), "-o", str(out)], step="cc %s" % pathlib.Path(src).name)
        objs.append(out)

    cc(uk / "src" / "libc.c", obj / "libc.o")
    cc(uk / "src" / "wasi_shim.c", obj / "wasi_shim.o")
    cc(uk / "src" / "kmain.c", obj / "kmain.o")
    for s in WASM3_SRCS:
        cc(w3 / "source" / s, obj / (s.replace(".c", ".o")))
    run(["gcc", "-m32", "-ffreestanding", "-nostdlib", "-c", str(uk / "boot.S"),
         "-o", str(obj / "boot.o")], step="cc boot.S")
    objs.insert(0, obj / "boot.o")

    out = work / OUT
    run(["ld", "-m", "elf_i386", "-T", str(uk / "link.ld"), "-o", str(out)] + [str(o) for o in objs],
        step="ld")
    out.chmod(0o755)
    say("done: %s (%d KiB), module=%d bytes, export=%s expect=%d"
        % (out.name, out.stat().st_size >> 10, len(mod), export, expect))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="wasm.py")
    ap.add_argument("work_pos", nargs="?", default=None)
    ap.add_argument("--work", default=None)
    ap.add_argument("--wasm", default=None, help="embed this .wasm (default: a built-in complex module)")
    a = ap.parse_args()
    import os
    work = pathlib.Path(a.work or a.work_pos or os.environ.get("EASYVM_WORK", "/work"))
    work.mkdir(parents=True, exist_ok=True)
    build(work, a.wasm)
    return 0


if __name__ == "__main__":
    sys.exit(main())
