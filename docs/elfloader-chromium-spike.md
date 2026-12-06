# Unikraft ELF-loader (binary-compat) spike: running real Linux ELFs on `-machine microvm`

## Why this route
Our `unikraft-minimal` leg is a bare-metal unikernel (no OS/syscalls) — it cannot run Chromium. The
OFFICIAL Unikraft way to run a real Linux binary (Chromium included) is the **ELF loader / binary
compatibility layer**: `unikraft/app-elfloader` — a Unikraft unikernel with a Linux syscall shim that
loads and executes an unmodified dynamic ELF from an initrd. This is what `unikraft-cloud/examples/
chromium-cdp` uses (a `FROM scratch` image with the Playwright Chromium + ~90 glibc `.so`s).

## PROVEN (this repo, 2026-12-06)
An Unikraft **elfloader** built for **QEMU MULTIBOOT** boots on `-machine microvm` and runs a real
**dynamically-linked glibc** ELF from a cpio initrd, printing `Hello, World!`.

### Build recipe (elfloader on microvm)
- core: `unikraft/unikraft` RELEASE-0.21.0; libs: `lib-libelf`, `lib-lwip`.
- **gcc-12** host compiler (`make CC=gcc-12 CXX=g++-12`) — gcc-15 trips K&R `()`/ctor ABI errors in the core.
- One patch: `lib/ukboot/boot.c` ctor cast `((void (*)(int, char **))*ctorfn)(argc, argv);` (gcc-15 ABI).
- Config deltas over `defconfigs/qemu-x86_64-initrd` (the crucial ones):
  ```
  CONFIG_ARCH_X86_64=y
  CONFIG_KVM_VMM_QEMU=y
  CONFIG_KVM_BOOT_PROTO_MULTIBOOT=y          # microvm accepts multiboot (not lxboot)
  # initrd rootfs extracted to / (the app + its libs live in the cpio):
  CONFIG_LIBUKCPIO=y
  CONFIG_LIBVFSCORE=y
  CONFIG_LIBVFSCORE_AUTOMOUNT_CI=y
  CONFIG_LIBVFSCORE_AUTOMOUNT_CI_INITRD=y
  CONFIG_APPELFLOADER_VFSEXEC=y
  # the two blockers for glibc binaries:
  CONFIG_LIBUKBOOT_MAINTHREAD=y
  CONFIG_LIBPOSIX_PROCESS_MULTITHREADING=y
  CONFIG_LIBPOSIX_PROCESS_ARCH_PRCTL=y       # otherwise glibc: "cannot set %fs base address for TLS"
  # APPELFLOADER_AUTOGEN off (its /etc conffile write fails on the initrd rootfs)
  ```

### Run
```
cpio --null -o -H newc  < rootfs/  > initrd.cpio     # rootfs/ = the ELF + lib/ + lib64/ (+ etc/)
qemu-system-x86_64 -machine microvm -kernel elfloader_qemu-x86_64 -initrd initrd.cpio \
                   -append "/helloworld" -serial stdio
# => "Hello, World!"
```
The app path is the cmdline (`/helloworld`); its shared libs are resolved from the initrd rootfs.

### Syscall coverage for a browser
The shim has clone/clone3, futex, epoll_*, memfd_create, userfaultfd, seccomp, prctl, rseq, getrandom,
eventfd, signalfd, gettid — the classes Chromium needs. Next spike: drop `chrome-headless-shell` + its
`.so`s into the initrd and try `--version` then `--headless --dump-dom`.

## Chrome-headless-shell attempt (2026-12-06)

`chrome-headless-shell` (Playwright, v131) + its 45 host `.so`s + ld.so in the initrd (187 MB):

- `--version`: **the Chromium binary itself executes** — RIP lands inside Chromium's text
  (0x1011e…), ~1.1 s in, then a Unikraft crash on a syscall (`rdi=0xffffffffffffff9c`, a -100 / AT_FDCWD
  style fd). So the loader loads a 178 MB dynamic Chrome and starts it; it faults on a syscall the shim
  does not satisfy for Chrome's exact path.
- Note: the cpio must keep the exec bit (`chmod +x chrome`), else elfloader returns EPERM
  (`VFSEXEC_EXECBIT`).

### Status
- **Proven**: elfloader boots on `-machine microvm` and runs real dynamic glibc ELFs (Hello World).
- **Proven**: it loads and begins executing the full Chrome binary.
- **Not yet**: Chrome completes startup — it crashes on a syscall shortly after entry. Getting
  `--version` then `--headless --dump-dom` working is further syscall-shim work (gdb/strace on the crash
  RIP, then enable/patch the missing syscall), plus software-rendering (no GPU on microvm) for real
  page rendering.

This is a real, bounded engineering effort on the elfloader/syscall-shim — not a config toggle.

## Chrome headless on elfloader: how far it got (2026-12-06)

With the fixes below, `chrome-headless-shell` runs a long way into headless startup. Each gap was a
real Unikraft syscall-shim/config item; all but the last are now solved:

| # | syscall / need | fix |
|---|---|---|
| 1 | `getrandom` ENOSYS, `/dev/urandom` ENOENT | `CONFIG_LIBUKRANDOM_GETRANDOM=y` + `LIBUKRANDOM_DEVFS` |
| 2 | `/proc/self/exe` ENOENT (Chromium reads its own path) | add symlink `/proc/self/exe -> /chrome` in the initrd |
| 3 | `/icudtl.dat`, `/etc/localtime`, `locales/*.pak` | ship them at `/` + `/etc` in the initrd (from the Playwright pkg) |
| 4 | `socketpair(AF_UNIX,SOCK_SEQPACKET)` EAFNOSUPPORT | `CONFIG_LIBPOSIX_UNIXSOCKET=y` |
| 5 | IPC credential check killed the zygote | run `--single-process --no-zygote` (skips the SO_PASSCRED path) |
| 6 | `/dev/shm` missing | do NOT automount devfs; put `/dev/shm` (1777) + `/dev/null` in the initrd |
| 7 | `eventfd2` ENOSYS (message pump FATAL) | `CONFIG_LIBPOSIX_EVENTFD=y` |
| 8 | EGL/ANGLE init | `--headless=new --disable-gpu --disable-software-rasterizer --ozone-platform=headless` |

With all of the above it reaches **GPU/Ozone init, page setup, fontconfig, /dev/shm shm files created**,
and then hits the LAST blocker:

```
mmap(NULL, 8, PROT_READ|PROT_WRITE, MAP_SHARED, fd:28, 0) = Operation not supported (-95)
```

That fd is a **shared-memory file** (/dev/shm). Unikraft's `libposix-mmap`/`mmap.c` **explicitly returns
ENOTSUP for file-backed `MAP_SHARED`** ("Not supported yet"). Chromium's shared-memory regions require it.

### Honest status
- **`chrome --version` runs to completion** on the Unikraft elfloader on `-machine microvm` (proven).
- **`--headless --dump-dom` gets through startup to shared-memory mmap**, then stops because Unikraft
  cannot `mmap(MAP_SHARED)` a shm file. That is an upstream `libposix-mmap`/`ukvmem` feature, not a flag.
- So "run headless Chromium" needs **shared file-backed mmap** implemented in Unikraft (or Chromium built
  to avoid it — not practical). Bounded, but real upstream work.

The build/run recipe + all 8 fixes are reproducible (this doc). The elfloader boot itself, running real
dynamic ELFs (and even Chrome's CLI), is solid.

## Why does the "official verified" route have this problem? (answered)

The official Unikraft Cloud **`chromium-cdp` example runs on `base-compat`**, which is Unikraft Cloud's
own **binary-compat guest kernel** — `appelfloader` on the **`Telesto 0.16.x`** release line, built and
maintained by Unikraft GmbH, not the stock open-source `app-elfloader` on `RELEASE-0.21.0` we cloned.
Their kernel image already carries the fixes a browser needs; ours does not. The **open-source
`unikraft/unikraft` still says (even on `staging`) "Writable shared mappings are not supported"** in
`lib/vfscore/vma_file.c`. So the gap is real in OSS and closed in the Cloud runtime.

We reproduced the gap and closed most of it LOCALLY (no upstream change, no issue), single-process mode:
1. writable `MAP_SHARED` file region (4/8 bytes of shared state): map it PRIVATE when single-process —
   patch `vma_file.c` to drop `UK_VMA_FILE_SHARED` for writable mappings.
2. `prlimit64(RLIMIT_NPROC…)` returned EINVAL → return RLIM_INFINITY for unknown resources.
After (1), the ENOTSUP mmap is GONE and Chromium runs ~2900 syscalls / 3.5 s into startup. It then
faults inside the elfloader syscall path (rip in kernel text) — the next shim item to chase.

So: the route IS real and works on the Cloud `base-compat`; on stock OSS elfloader it needs these local
patches, of which we landed the two biggest. Remaining: one more elfloader fault (needs gdb), plus
software rendering. Bounded, real work — not a config toggle.
