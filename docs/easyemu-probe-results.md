# easyemu probe results (measured, newest)

Two rounds against easydev-org/easyemu static binaries from its build.yml artifact, on a GitHub
Actions KVM runner, **never modifying easyemu**. Round 2 is against master `f9bc0c3` (build 47327384903).

## Round 2 (master f9bc0c3) — after upstream added multiboot + a control plane

easyemu advanced past the first artifact: it gained a **multiboot loader**, a **sparse overlay fix**,
and an **HTTP control plane** (`easyemu serve`: POST /api/command, GET /api/state, /api/screen.png),
plus qcow2, snapshot/restore, hotplug, balloon, /metrics.

| guest | format | round 1 (5a3f16f) | **round 2 (f9bc0c3)** |
|---|---|---|---|
| Linux (alpine) | bzImage + ext4 | PASS | **PASS** (userspace, `Starting easyvm-agent`) |
| NetBSD | ELF/PVH | PASS | **PASS** (`login:`, 3660 B) |
| Unikraft | multiboot ELF | FAIL (no multiboot) | **PASS** (`HELLO-FROM-UNIKRAFT`, 3566 B) ← issue #2 fixed |
| Linux desktop | bzImage + virtio-gpu + VNC | PASS | **PASS** |
| **daemon (serve + /api)** | HTTP control plane | n/a (didn't exist) | **PASS** — `/api/state`, `ping` work |
| FreeBSD | ELF/PVH | FAIL | **FAIL** (still 0-byte serial) ← issue #1 open |

## Daemon / drop-in status

`easyemu serve` now answers the easyvm-shaped API for **state/ping/stop/screenshot/key/click/agent/
hotplug/snapshot/balloon**, and `state` returns `{"status":"running","qemu":{"running":true},...}`.

But **`launch` is NOT implemented** even though the module doc lists it:

```
POST /api/command {"command":"launch","disk":"x"}
-> {"ok":false,"error":"unknown command \"launch\""}
```

`serve` takes ONE machine from `--config machine.toml` at startup; it cannot launch a different guest
per request, and it has no easyvm argv (`-kernel/-drive/-append`) parser — it uses its own TOML
`MachineConfig`. So it is **not yet a drop-in for the easyvm daemon** (which is long-lived and takes
`launch{disk,args}` per call). Filed as issue #4.

## Issues on easydev-org/easyemu

- #1 **FreeBSD microvm does not boot** (PVH loads kernel + GSI4, serial 0 bytes; qemu boots same image
  to `login:`). OPEN — still reproduces on f9bc0c3.
- #2 No multiboot loader: Unikraft `Elf(InvalidProgramHeaderSize)`. **FIXED** — confirmed by us,
  commented for closure.
- #3 disk overlay fallback non-sparse `std::io::copy` on a 128 GiB sparse disk. **CLOSED** upstream.
- #4 daemon `launch` documented but not implemented — blocks drop-in for per-request launch. NEW.

## Bottom line

easyemu now boots **Linux (headless + desktop), NetBSD, and Unikraft** microvms from our artifacts on
KVM, and exposes an HTTP control plane. Remaining to replace `easyvm daemon + qemu` wholesale:
**FreeBSD boot (bug #1)** and **per-request `launch` (gap #4)**. Everything else we exercised works.
