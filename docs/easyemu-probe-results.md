# easyemu probe results (measured)

easyemu = easydev-org/easyemu, static binary from its build.yml artifact
(`easyemu-0.0.1-x86_64-linux-master`, built from master @ 5a3f16f), run on a GitHub
Actions ubuntu-24.04 runner with /dev/kvm (api v12). Never modified easyemu.

## Can it replace the easyvm daemon (daemon + qemu path)?  **No, not as a drop-in.**

easyemu is a Rust rust-vmm VMM whose design doc targets a drop-in for the Go easyvm daemon,
but the CURRENT binary has **no HTTP control plane**: no `/api/command`, no `/api/state`,
no `serve`. Its only entry points are:
  - `easyemu run --config machine.toml`  (one-shot; runs the vCPU until halt)
  - `easyemu agent --host <ip> exec|get|put|ls|rm|shutdown|health`  (client to the in-guest agent)
plus a per-VM built-in VNC server and a host HTTP file share. Our daemon/client/CI speak
`/api/command` and expect a long-lived daemon with slots — easyemu does not provide that yet.

So this probe tests the VMM directly (does it boot our guests?), not a daemon swap.

## Guest boot results (easyemu `run`, our published artifacts)

| guest | format | result | evidence |
|---|---|---|---|
| Linux (alpine) | bzImage + ext4 virtio-blk | **PASS** | console reaches userspace, `Starting easyvm-agent ... [ ok ]`, root shell |
| Linux desktop | bzImage + virtio-gpu + VNC + input | **PASS** | same guest + VNC server binds |
| NetBSD | ELF/PVH | **PASS** | `login:` reached (3652 bytes serial), run 47315754159 |
| FreeBSD | ELF/PVH | **FAIL** | PVH entry + GSI4 wired, but 0 bytes serial for 90 s → issue #1 |
| Unikraft | multiboot ELF | **FAIL** | `Elf::load: Elf(InvalidProgramHeaderSize)` — no multiboot loader → issue #2 |

## Issues filed on easydev-org/easyemu (per instruction: report, do not patch)

- #1 FreeBSD microvm does not boot (PVH loads kernel + GSI4, serial 0 bytes; qemu boots same image to login:)
- #2 No multiboot loader: Unikraft fails with Elf(InvalidProgramHeaderSize)
- #3 disk overlay fallback (FICLONE fails) does a NON-sparse std::io::copy: 128 GiB sparse disk hangs/fills host

## Probe bugs I fixed (not easyemu faults)

- `overlay = true` hung on the 128 GiB sparse disk (led to #3); probe now uses `overlay = false`.
- 0-byte serial on BSD was first read as "no boot", but FreeBSD's default console is `vidconsole`
  (no VGA on microvm) → fixed the probe cmdline to `console=comconsole ...` (FreeBSD now loads/runs,
  still 0 bytes → real bug #1) and `root=ld0a console=com rw` for NetBSD (now PASSES).
- plain `zstd -d` filled the runner; the disks are `zstd --sparse` streams → use `zstd -d --sparse`.

## Bottom line

easyemu today boots Linux (headless + desktop) and NetBSD microvms from our artifacts on KVM.
It does NOT boot FreeBSD (bug) or Unikraft (no multiboot). And it cannot replace the easyvm
daemon because the HTTP control plane is not implemented — that is the gating item for a swap.
