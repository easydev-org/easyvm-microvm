# easyemu probe results (measured)

Three rounds against easydev-org/easyemu static binaries from its build.yml artifact, on a GitHub
Actions KVM runner, **never modifying easyemu**. Round 3 is against master `5e9d2e3`.

## Round 3 (master 5e9d2e3) — everything we reported is fixed

| guest | format | result |
|---|---|---|
| Linux (alpine) | bzImage + ext4 virtio-blk | **PASS** (`easyvm-agent`, 18029 B) |
| FreeBSD | ELF/PVH + UFS | **PASS** (`login:`, 4757 B)  ← issue #1 fixed |
| NetBSD | ELF/PVH | **PASS** (`login:`, 3652 B) |
| Unikraft | multiboot ELF | **PASS** (`HELLO-FROM-UNIKRAFT`, 3566 B) ← issue #2 fixed |
| Linux desktop | bzImage + virtio-gpu + VNC + input | **PASS** |
| **daemon** (`serve` + HTTP API) | control plane | **PASS** — `launch` now boots a guest, `stop` works |

Daemon proof (real easyvm-style per-request launch):
```
GET  /api/state -> {"status":"running","qemu":{"running":true},...}
POST ping       -> {"ok":true,"pong":true,...}
POST launch {kernel,disk,cmdline,work_dir,serial_log} -> {"ok":true,"launched":true}
   launch guest booted: YES (serial 18318 bytes, reached 'easyvm-agent')
POST stop       -> {"ok":true}
```

## History

| round | easyemu | result |
|---|---|---|
| 1 | `5a3f16f` | Linux/desktop/NetBSD PASS; FreeBSD FAIL; Unikraft FAIL (no multiboot); no daemon |
| 2 | `f9bc0c3` | + Unikraft PASS (multiboot added), + daemon serve/ping PASS; FreeBSD still FAIL; launch missing |
| 3 | `5e9d2e3` | **all PASS**: FreeBSD fixed (raw %rbx start_info), daemon `launch` implemented |

## Issues on easydev-org/easyemu (all resolved by upstream)

- #1 FreeBSD microvm does not boot — **FIXED** (`5e9d2e3`), confirmed by us.
- #2 No multiboot loader: Unikraft — **FIXED** (`a7598a5`), confirmed by us.
- #3 disk overlay non-sparse copy of 128 GiB sparse disk — **CLOSED** upstream.
- #4 daemon `launch` documented but unimplemented — **FIXED** (`c099654`), confirmed by us.

## Bottom line

On master `5e9d2e3`, easyemu boots **all four kernel families** we publish — Linux (headless +
desktop), FreeBSD, NetBSD, and Unikraft (multiboot) — from our artifacts on KVM, and its `easyemu
serve` daemon now does **per-request `launch`/`stop`** with an easyvm-shaped API (`/api/command`,
`/api/state`, `/api/screen.png`). The path to replacing `easyvm daemon + qemu` is now functionally
open; remaining work is integration (point our walkthroughs at `serve` instead of the qemu argv) and
verifying the exact command/response shapes our client uses.

## Round 4 (master 8ff221a) — full replacement PoC on one leg PASSES

easyemu added `serve --agent-listen <bridge-ip>:47590` (commit `8ff221a`, fixes #5): a reverse-accept
listener so the connect-only `easyvm-agent` (v0.0.8) can dial out. That closes the last transport gap.

`.github/easyemu_poc.py` (workflow `easyemu-poc.yml`, run 47341311930) proves the **whole path** for the
alpine leg, no qemu, no easyvm daemon:

```
host: bridge 172.30.0.1/24 + TAP; guest bakes static 172.30.0.2/24 + easyvm-agent -connect 172.30.0.1:47590
easyemu serve --config alpine.toml --listen 127.0.0.1:18080 --agent-listen 172.30.0.1:47590
  state   -> {"status":"running","qemu":{"running":true}}
  console -> reached userspace (easyvm-agent started)
  STRONG CHECK (POST /api/command {command:agent, agent_path:/exec, agent_body:{sh:"id -un; uname -srm"}})
          -> status=0 output='root\nLinux 7.3.7 x86_64\n'
RESULT: PASS
```

So easyemu now replaces `qemu + easyvm daemon` for this leg end to end, including the "agent is
communicable" strong check over the reverse channel (no ssh, no qga, no guest listener).

## Migration step 1: the UNCHANGED alpine walkthrough runs on easyemu (run 47347992636)

`.github/easyemu_run.py` injects `EasyemuVM` (from `easyemu_launch.py`) in place of the easyvm client's
`AsyncEasyVM`, so `prepare/alpine-minimal/walkthrough.py` runs **unmodified** against `easyemu serve`:

```
=== unpacked the disk (alpine.raw.zst -> alpine.raw)
=== boot the microvm
=== console said 'vda'
=== agent (status=0 output='root\nLinux 7.3.7 x86_64')
```

No qemu, no easyvm daemon. The only guest-facing change was `_agent_exec` sending both `text` and
`agent_path` (easyemu reads `agent_path`; filed as #6). This is the seam the batch migration reuses.

## Migration step 2: Linux family passes on easyemu (guest-easyemu.yml)

`guest-easyemu.yml` boots each published leg with its **unchanged walkthrough** via `easyemu_run.py`
+ `EasyemuVM` + `easyemu serve --agent-listen`. Matrix (master 8ff221a + walk_filename puller fix):

| leg | result |
|---|---|
| alpine-minimal | PASS (`agent status=0 root\nLinux 7.3.7 x86_64`) |
| debian-minimal | PASS |
| fedora-minimal | PASS |
| opensuse-minimal | PASS |
| ubuntu-minimal | PASS |
| void-minimal | PASS |
| void-musl-minimal | PASS |
| unikraft-minimal | PASS (console `HELLO-FROM-UNIKRAFT`) |
| nixos-minimal | boots to Linux, agent never connects (600s) — needs per-leg net/agent work |
| freebsd-minimal | blocked: virtio-net hang → easyemu#7 |
| netbsd-minimal | blocked: virtio-net hang → easyemu#7 |
| wasm-minimal | blocked: 32-bit PVH ELF rejected `Elf(InvalidProgramHeaderSize)` |
| wamr-minimal | boots (multiboot) but init fails `-1` — initrd/cpio not delivered to the multiboot kernel |

So **7 Linux distributions + unikraft** boot end-to-end on easyemu with the reverse-agent strong check,
no qemu, no easyvm daemon. Remaining: BSD/nixos (net/agent), wasm (32-bit ELF), wamr (multiboot initrd).

## Migration step 1 COMPLETE: the formal workflows boot on easyemu

`make-artifacts.py` now emits an **easyemu install job** (self-contained: client container with
NET_ADMIN + /dev/kvm + /dev/net/tun, fetch easyemu, pull assets, run `easyemu_run.py` on the leg's
unchanged walkthrough) for the 8 MEASURED-green legs — `alpine, debian, fedora, opensuse, ubuntu, void,
void-musl, unikraft`. The rest (arch desktops, freebsd, netbsd, nixos, wasm, wamr) keep the legacy
`uses: easyvm/stage-python.yml` until their issues close.

Proof: `alpine-minimal.yml` (only=install) run 47446569668 —
`console said 'vda'`, `agent (status=0 output='root\nLinux 7.3.7 x86_64')`. Prepare unchanged; install
is easyemu. No qemu, no easyvm daemon.

## Migration status (final for this pass)

**On easyemu (formal workflows, easyemu install job):** alpine, debian, fedora, opensuse, ubuntu, void,
void-musl, unikraft — 8 legs. Proven end-to-end: `alpine-minimal.yml` run 47446569668 and others show
`agent (status=0 output='root\nLinux 7.3.7 x86_64')` with no qemu and no easyvm daemon.

**Still on the legacy easyvm stage (blocked / not shipped):**
- nixos — boots on easyemu and its agent starts (guest-easyemu run 47451174479 PASSED in 2:34), but a
  formal run hit the 600 s agent budget (47451937016): intermittent boot/agent timing. Kept on the
  legacy stage until tightened. NOTE: its earlier "failure" was largely the reverted `agent_path`; that
  is fixed now.
- freebsd, netbsd — easyemu#7 (virtio-net freezes BSD net probe).
- wasm — easyemu rejects the 32-bit PVH ELF.
- wamr — multiboot init fails (initrd/cpio not delivered to the multiboot kernel).

Key infra fixes this pass:
- repo `.git/config` had a STALE per-host proxy (`http.https://github.com/.proxy=172.18.249.215`) that
  hung every git push/fetch; corrected to the mihomo IP — git push works again (no more API workaround).
- the API-based commits had used a stale base_tree and REVERTED the walk `agent_path`; re-applied to all
  11 walks via git. easyemu reads `agent_path` (issue #6).
- easyemu_launch starts dnsmasq DHCP on the bridge when available (helps DHCP guests; static guests
  unaffected).

## CORRECTION + nixos migrated (root cause: prepare/ is generated)

The repeated "agent does not serve /" and nixos "600s" failures had ONE root cause misdiagnosed twice:
`prepare/<artifact>/walkthrough.py` is **COPIED from `<distro>-microvm/steps/console.py`** by
`make-artifacts.py` on every run. Editing `prepare/` was silently wiped by each regen (and the earlier
"re-apply" loop skipped nixos). The fix is in the 10 SOURCE `console.py` templates (commit 6a758a0):
`_agent_exec` sends `agent_path` (easyemu reads it; #6).

With that in place, **nixos boots on easyemu in the formal workflow** too:
`nixos-minimal.yml` (only=install) run 47455713690 — `agent (status=0 output='root\nLinux 7.3.7 x86_64')`.
alpine re-confirmed after the regeneration (run 47456349686).

### easyemu legs now (formal workflows, 9 total)
alpine, debian, fedora, opensuse, ubuntu, void, void-musl, **nixos**, unikraft — all PASS on easyemu.
Remaining on legacy stage: freebsd, netbsd (easyemu#7), wasm (32-bit ELF), wamr (multiboot initrd).

## Remaining easyemu issues filed (with evidence)

- **#7** virtio-net on virtio-mmio freezes BSD guests at net probe (FreeBSD at LAPIC, NetBSD at
  "virtio1: network device"). Linux fine, no-net fine. Blocks freebsd/netbsd migration.
- **#8** PVH path rejects 32-bit (ELFCLASS32) PVH kernels: `Elf(InvalidProgramHeaderSize)`; qemu boots
  them. Blocks the wasm leg (our freestanding wasm3 unikernel is `-m32` + Xen PVH note).
- **#9** Multiboot loader drops the initrd (no `mods[]`): Unikraft with a `.cpio` module fails init
  (`-1`); qemu `-initrd` works. Blocks the wamr leg.
- **#6** (open) `agent` command should also read the easyvm client's `text` field (we work around it by
  sending `agent_path`).

## Final state
9 legs on easyemu (8 Linux-ish + nixos + unikraft... = alpine/debian/fedora/opensuse/ubuntu/void/
void-musl/nixos/unikraft). Legacy stage: freebsd, netbsd (#7), wasm (#8), wamr (#9).

## Round with easyemu 9444fb7 (split irqchip default + #6/#8/#9 fixes)

Re-ran all 13 guests on master `9444fb7`:

| leg | result |
|---|---|
| alpine, debian, fedora, opensuse, ubuntu, void, void-musl, nixos | PASS (`agent status=0 root\nLinux 7.3.7 x86_64`) |
| unikraft | PASS |
| **wasm** | **PASS now** (`WASM3-OK`) — #8 (ELFCLASS32 PVH) fixed |
| wamr | FAIL — initrd now works (#9 fixed), but WAMR gets **no argv** → iwasm prints usage (cmdline→argv gap); commented on #9 |
| freebsd, netbsd | FAIL — #7 still; NetBSD now shows `virtio1: interrupting on -1` (virtio-net has NO GSI) then stalls; commented on #7 |

So on the newest easyemu: **10 legs pass on easyemu** (8 Linux-family + nixos + unikraft + wasm = 11
actually: alpine,debian,fedora,opensuse,ubuntu,void,void-musl,nixos,unikraft,wasm). Only wamr (argv)
and the two BSDs (virtio-net IRQ -1) remain, both with precise upstream comments.

## Round easyemu cc8c036 (PIT + 2nd IOAPIC fixes) — BSDs now boot with two workarounds

All 13 re-run on master `cc8c036`:

| leg | result | note |
|---|---|---|
| alpine, debian, fedora, opensuse, ubuntu, void, void-musl, nixos | PASS | |
| unikraft | PASS | |
| wasm | PASS | (#8 fixed) |
| **freebsd** | **PASS** | with `-smp 1` (vcpus=2 panics "AP #1 failed!" → easyemu#10) |
| **netbsd** | **PASS** | with `-smp 1` + cmdline `virtio_mmio.device=512@0xfeb00000:24 …@0xfeb00200:25` |
| wamr | FAIL | WAMR gets no argv (cmdline→argv), issue #9 comment |

FreeBSD strong check: `agent (status=0 output='root\nFreeBSD 15.1-RELEASE amd64')`.
NetBSD: `agent (status=0 output='root\nNetBSD 11.1 amd64')`.

So **12/13 legs boot on easyemu cc8c036**. The BSD workarounds are host-side (our shim/walk):
- **vcpus=1** for BSD legs on easyemu (2-vCPU AP bring-up panics — easyemu#10).
- **hand-written `virtio_mmio.device=` hint with GSI 24/25** for NetBSD (its `intr_establish` rejects
  ISA IRQs 5..10; the hint puts virtio on the 2nd IOAPIC's GSIs). `interrupting on -1` still prints but
  the guest reaches login and the agent answers.

## Round easyemu abfcdae (#9 argv + #10 AMD-SMP fixes) — 11/13 native, 13/13 with 2 workarounds

Re-ran all 13 on master `abfcdae`:

| leg | native | note |
|---|---|---|
| alpine/debian/fedora/opensuse/ubuntu/void/void-musl/nixos | PASS | |
| unikraft | PASS | |
| wasm | PASS | |
| **wamr** | **PASS** | `WAMR-COMPLEX-OK 127` — #9 (cmdline→argv[0]) fixed |
| freebsd (`-smp 2`) | FAIL | `AP #1 (PHY# 1) failed!` — #10 fix was AMD-gated; our Intel host still panics; `-smp 1` PASSes |
| netbsd (no hint) | FAIL | `virtio0/virtio1: interrupting on -1` — #7; `-smp 1` + `virtio_mmio...:24/25` hint PASSes |

So **11/13 boot on easyemu abfcdae with the plain argv**; the two BSDs need `-smp 1` (+ NetBSD the
GSI24/25 hint) — both reported upstream (#10 Intel SMP AP, #7 NetBSD IRQ -1). wamr — the last holdout —
now works.
