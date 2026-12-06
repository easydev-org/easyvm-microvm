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
