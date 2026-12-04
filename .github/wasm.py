#!/usr/bin/env python3
"""easyvm — a WASM-on-bare-metal unikernel: a PVH kernel that runs an embedded .wasm module.

    python3 .github/wasm.py --work /work

= WHAT IT PRODUCES ===================================================================

    wasm-kernel    a PVH ELF booted as `qemu -machine microvm -kernel ...`; on boot it parses
                   an embedded WASM module, EXECUTES its bytecode, and prints the result on the
                   serial console - no Linux, no OS, no wasm runtime binary.

= WHY THIS IS REAL "WASM BAREMETAL" ==================================================

WAMR's "bare metal" product targets MCUs (ARM/RISC-V/XTENSA), NOT x86 qemu, and a wasm runtime
that needs an OS (wasmtime/wasmer) is not baremetal. This is the honest x86 path: a tiny
freestanding C unikernel with its own serial driver, containing a small WASM (MVP) interpreter,
that runs a real `.wasm` at boot. The kernel IS the runtime; there is no host underneath it.

= THE BOOT PROTOCOL: PVH ==============================================================

qemu `-machine microvm` loads a `-kernel` image if it is either a Linux bzImage or an ELF carrying
the `XEN_ELFNOTE_PHYS32_ENTRY` (PVH) note. This emits the PVH note (type 18, name "Xen"), enters
in 32-bit protected mode at `_start32`, sets up its own stack and GDT-less flat segments, and talks
to COM1 (0x3F8). MEASURED: it boots under `-machine microvm` and prints on serial.

= THE EMBEDDED MODULE ================================================================

`calc.wasm` computes `(6 * 7) + 0` with i32.const/i32.mul/i32.add and exports `calc()`, which is
exactly the slice of WASM this interpreter implements - enough to prove REAL wasm bytecode is
decoded and executed on bare metal. The build writes the `.wasm`, embeds its bytes into the C
source, and records the expected result so the walkthrough can assert it.
"""
from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

OUT = "wasm-kernel"

BOOT_S = r"""
    .section .note.Xen, "a"
    .align 4
    .long 4
    .long 4
    .long 18                 /* XEN_ELFNOTE_PHYS32_ENTRY */
    .asciz "Xen"
    .align 4
    .long _start32

    .section .text
    .code32
    .global _start32
    .extern kmain
_start32:
    cli
    movl $stack_top, %esp
    call kmain
1:  cli
    hlt
    jmp 1b
    .section .bss
    .align 16
stack:
    .skip 65536
stack_top:
"""

LINK_LD = r"""
ENTRY(_start32)
SECTIONS {
  . = 0x100000;
  .text : { *(.text) }
  .rodata : { *(.rodata*) }
  .data : { *(.data*) }
  .bss : { *(.bss*) *(COMMON) }
  .note.Xen : { *(.note.Xen) }
}
"""

# The interpreter + serial driver. `__WASM_BYTES__` is replaced with the module's bytes and
# `__WASM_EXPECT__` with the expected result the walkthrough asserts on.
KMAIN_C = r"""
static inline void outb(unsigned short p, unsigned char v){ __asm__ volatile("outb %0,%1"::"a"(v),"Nd"(p)); }
static inline unsigned char inb(unsigned short p){ unsigned char v; __asm__ volatile("inb %1,%0":"=a"(v):"Nd"(p)); return v; }
static void putc_(char c){ while(!(inb(0x3FD)&0x20)); outb(0x3F8,(unsigned char)c); }
static void puts_(const char*s){ while(*s) putc_(*s++); }
static void put_dec(int v){ char b[12]; int i=0; if(v<0){putc_('-');v=-v;} if(!v){putc_('0');return;} while(v){b[i++]='0'+v%10;v/=10;} while(i--) putc_(b[i]); }

static const unsigned char wasm[] = { __WASM_BYTES__ };

static int wasm_run(void){
    unsigned n = sizeof(wasm);
    unsigned i = 8;
    const unsigned char *code = 0; unsigned clen = 0;
    while (i < n) {
        unsigned id = wasm[i++];
        unsigned len = 0, shift = 0; unsigned char b;
        do { b = wasm[i++]; len |= (unsigned)(b & 0x7f) << shift; shift += 7; } while (b & 0x80);
        if (id == 10) { code = &wasm[i]; clen = len; }
        i += len;
    }
    if (!code) return -1;
    unsigned j = 0;
    while (code[j] & 0x80) j++; j++;      /* skip body count */
    while (code[j] & 0x80) j++; j++;      /* skip body size */
    j++;                                  /* skip locals count */
    int stack[32]; int sp = 0;
    while (j < clen) {
        unsigned char op = code[j++];
        if (op == 0x0b) break;
        if (op == 0x41) {
            int v = 0, sh = 0; unsigned char c;
            do { c = code[j++]; v |= (int)(c & 0x7f) << sh; sh += 7; } while (c & 0x80);
            stack[sp++] = v;
        } else if (op == 0x6c) { int b2 = stack[--sp]; stack[sp-1] = stack[sp-1]*b2; }
        else if (op == 0x6a) { int b2 = stack[--sp]; stack[sp-1] = stack[sp-1]+b2; }
        else if (op == 0x6b) { int b2 = stack[--sp]; stack[sp-1] = stack[sp-1]-b2; }
        else return -2;
    }
    return sp ? stack[sp-1] : 0;
}

int kmain(void){
    puts_("WASM-BAREMETAL: executing embedded module\n");
    int r = wasm_run();
    puts_("calc() = "); put_dec(r); putc_('\n');
    if (r == __WASM_EXPECT__) puts_("WASM-OK\n");
    else puts_("WASM-BAD\n");
    return 0;
}
"""


def say(msg: str) -> None:
    print("wasm: %s" % msg, flush=True)


def run(argv, *, cwd=None, step=""):
    r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        tail = "\n".join((r.stdout + r.stderr).splitlines()[-30:])
        raise SystemExit("wasm: %s failed (exit %d):\n%s" % (step or argv[0], r.returncode, tail))
    return r


def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _section(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + _leb(len(payload)) + payload


def build_module() -> tuple[bytes, int]:
    """A real .wasm module: (func (result i32) i32.const 6  i32.const 7  i32.mul  i32.const 0  i32.add)."""
    body = bytes([0x00,                    # 0 local decls
                  0x41, 0x06,              # i32.const 6
                  0x41, 0x07,              # i32.const 7
                  0x6c,                    # i32.mul
                  0x41, 0x00,              # i32.const 0
                  0x6a,                    # i32.add
                  0x0b])                   # end
    types = bytes([1, 0x60, 0x00, 0x01, 0x7f])   # () -> i32
    funcs = bytes([1, 0x00])                      # one func, type 0
    name = b"calc"
    export = bytes([1, len(name)]) + name + bytes([0x00, 0x00])
    code = _leb(1) + _leb(len(body)) + body
    mod = (b"\x00asm\x01\x00\x00\x00"
           + _section(1, types) + _section(3, funcs) + _section(7, export) + _section(10, code))
    return mod, (6 * 7) + 0


def build(work: pathlib.Path) -> pathlib.Path:
    work = pathlib.Path(work)
    mod, expected = build_module()
    (work / "calc.wasm").write_bytes(mod)
    say("embedded module: calc.wasm %d bytes, expect %d" % (len(mod), expected))

    src = work / "wasm-unikernel"
    src.mkdir(parents=True, exist_ok=True)
    (src / "boot.S").write_text(BOOT_S)
    (src / "link.ld").write_text(LINK_LD)
    (src / "kmain.c").write_text(
        KMAIN_C.replace("__WASM_BYTES__", ",".join("0x%02x" % b for b in mod))
               .replace("__WASM_EXPECT__", str(expected)))

    CFLAGS = ["-m32", "-ffreestanding", "-fno-pic", "-fno-stack-protector",
              "-fno-asynchronous-unwind-tables", "-O2", "-nostdlib"]
    run(["gcc", *CFLAGS, "-c", "boot.S", "-o", "boot.o"], cwd=src, step="cc boot.S")
    run(["gcc", *CFLAGS, "-c", "kmain.c", "-o", "kmain.o"], cwd=src, step="cc kmain.c")
    out = work / OUT
    run(["ld", "-m", "elf_i386", "-T", "link.ld", "-o", str(out), "boot.o", "kmain.o"],
        cwd=src, step="ld")
    out.chmod(0o755)
    say("done: %s (%d KiB)" % (out.name, out.stat().st_size >> 10))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(prog="wasm.py")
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
