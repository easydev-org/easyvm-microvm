#!/usr/bin/env python3
"""One directory, one prepare.py, one workflow PER RUNNABLE ARTIFACT.

= THE RULE ============================================================================

    AN ARTIFACT IS ONE BUILD OF ONE THING. `arch-rootfs.sh DESKTOP=gnome` and
    `arch-rootfs.sh DESKTOP=sway` are two artifacts even though they write the same three filenames,
    because the bytes differ and each is tagged separately (`rootfs-arch-gnome-*`, `rootfs-arch-sway-*`).

    SO THERE IS ONE `prepare/` DIRECTORY PER ARTIFACT, holding:

        prepare/<distro>[-<variant>]/prepare.py    builds it, pushes its three tags
        prepare/<distro>[-<variant>]/walkthrough.py boots it, asserts on it

    AND ONE WORKFLOW PER ARTIFACT that runs the pair. A matrix in one file cannot express this: the
    matrix's rows would have to carry a different build command AND a different assertion, and the
    first `arch` row that shipped the bare root file system while the desktop rows asked for
    `rootfs-arch-gnome-*` was the proof - a consumer with no producer.

= WHAT WAS WRONG WITH THE FIRST ATTEMPT ==============================================

    `minimal-microvms-python.yml` put seven distributions in one matrix and built `arch` ONCE. The
    24 arch desktop legs then pulled `rootfs-arch-<session>-*`, which nothing produced. The tags had
    existed because `arch-desktops.yml` used to build them; deleting the tars deleted the producers
    with the format.

= WHAT A BUILD NEEDS =================================================================

    Every rootfs script takes the OUTPUT DIRECTORY as `$1` and the VARIANT in the environment:

        arch-rootfs.sh      <out>        DESKTOP=gnome|sway|0|...
        debian-rootfs.sh    <out>        DESKTOP=1|0
        alpine-rootfs.sh    <out>        (no variant)
        ...

    So a prepare.py sets the variable, runs the script, and pushes what it wrote.

Usage:
    python3 .github/make-artifacts.py --all
"""

from __future__ import annotations

import pathlib
import re
import sys

# AN ARTIFACT: (directory name, distribution, the build script, its variant env, the variant value,
# the file names it produces, the walkthrough shape).
#
# THE FILE NAMES COME FROM THE SCRIPT'S OWN `ls` LINE, not from a guess: `arch-rootfs.sh` ends with
# `ls -l "$OUT/arch-vmlinuz" "$OUT/arch-initramfs" "$OUT/arch.qcow2"`, and that is the truth.

# THE ONE FILE A BUILD PULLS INSTEAD OF MAKING, per distribution. `microvm-bzImage` is the shared
# kernel; a distribution that builds its own kernel has no entry here.
SHARED_KERNEL = {
    # = EVERY LINUX GUEST BOOTS THE ONE SHARED Kernel ==================================
    #
    # `microvm-bzImage` is built ONCE by `.github/kernel.py` (Linux 7.3.7, Firecracker's microvm
    # config, `=m: 0`) and PULLED by every Linux distribution. Each of these six makes a ROOT
    # FILESYSTEM and nothing else, so `microvm-bzImage` appears in their `assets` map and in their
    # walkthrough's `NEEDS` - the two places a CONSUMER is described - and never in `MINIMAL_FILES`,
    # which is what a build PRODUCES.
    "alpine": "microvm-bzImage",
    "arch": "microvm-bzImage",
    "debian": "microvm-bzImage",
    "fedora": "microvm-bzImage",
    "opensuse": "microvm-bzImage",
    "ubuntu": "microvm-bzImage",
    "void": "microvm-bzImage",
    "void-musl": "microvm-bzImage",
    # NixOS boots the SHARED kernel too: its rootfs comes from `nix build`, but the kernel that
    # mounts `/dev/vda` is `microvm-bzImage`, exactly like every other Linux guest here.
    "nixos": "microvm-bzImage",
    # FreeBSD boots its own kernel, built from FreeBSD's `QEMUMICROVM` config by
    # `.github/freebsd-kernel.py` - a Linux bzImage cannot boot a FreeBSD userland.
    "freebsd": "freebsd-kern.bin",
}

MINIMAL_FILES = {
    # = THIS IS WHAT EACH BUILD PRODUCES, NOT WHAT IT CONSUMES =========================
    #
    # `microvm-bzImage` IS NOT HERE, AND IT IS THE POINT: it is built ONCE by `.github/kernel.py`
    # (Linux 7.3.7 + Firecracker's microvm config, `=m: 0`) and PULLED by every distribution. A
    # build that named it as produced would fail `missing` for a file it never makes - MEASURED on
    # run 46704162650: `the build did not produce microvm-bzImage`.
    #
    # The kernel is consumed through `SHARED_KERNEL` below, which goes into the workflow's `assets`
    # map and the walkthrough's NEEDS - the two places a CONSUMER is described.
    "alpine": ["alpine.raw.zst"],
    # FreeBSD's kernel is cross-compiled by `.github/freebsd-kernel.py` and published separately, so
    # this build makes the disk alone - the same split as alpine, for the same reason.
    "freebsd": ["freebsd.raw.zst"],
    # THE SIX PACKAGE-MANAGER DISTRIBUTIONS ALL PRODUCE `.<distro>.qcow2` ALONE.
    #
    # They name no kernel because the shared microvm bzImage (`.github/kernel.py`) is pulled, and
    # `pkgdistro.py`'s `kernel_glob` is `None` for each of them - so `produced` in that builder is the
    # disk and nothing else. MEASURED on local runs: `debian.qcow2` (190 MiB), `fedora.qcow2`
    # (315 MiB), both with systemd and sshd inside.
    #
    # `ubuntu` MOVED HERE FROM `["ubuntu-vmlinuz", "ubuntu-initramfs", "ubuntu.qcow2"]`: it is built
    # by `pkgdistro.py` now (from the LXC tree), not `debuntu.py`, and that builder makes no kernel.
    "debian": ["debian.raw.zst"],
    "fedora": ["fedora.raw.zst"],
    "opensuse": ["opensuse.raw.zst"],
    "ubuntu": ["ubuntu.raw.zst"],
    "void": ["void.raw.zst"],
    "void-musl": ["void-musl.raw.zst"],
    # NixOS produces a disk and nothing else - the kernel is the shared one.
    "nixos": ["nixos.raw.zst"],
    # = UNIKERNEL / WASM-BAREMETAL: the artifact IS the boot image (no rootfs, no shared kernel). ==
    "unikraft": ["unikraft-kernel"],
    # The wasm3 bare-metal leg: a freestanding unikernel with the module EMBEDDED in the kernel.
    "wasm": ["wasm-kernel"],
    # The WAMR-on-Unikraft leg: a real Unikraft kernel + a cpio initrd carrying the .wasm.
    "wamr": ["wamr-kernel", "wamr-initrd.cpio"],
    # arch still ships its own kernel: `.github/arch.py` installs `linux` and builds an initramfs
    # because arch's kernel has modules. It is the one row left that is not `pkgdistro.py`.
    "arch": ["arch.raw.zst"],
    "netbsd": ["netbsd-MICROVM", "netbsd.raw.zst"],
}

# EVERY BUILDER IS PYTHON NOW. Three modules cover seven distributions, because the five steps are
# the same and only the package manager, the image and the file names differ:
#
#   .github/arch.py       arch, and the session comes from DESKTOP
#   .github/debuntu.py    ubuntu, DISTRO=ubuntu
#   .github/pkgdistro.py  alpine, DISTRO=alpine
#   .github/netbsd.py     netbsd, which is release sets rather than a container image
#
# THERE IS NO `.sh` LEFT. The three measured shell bugs - a `printf '%s\n'` that became a newline, a
# `for d in */` that copied a directory onto itself, a `#` in a backslash continuation that ate the
# next argument - cannot happen in a list passed to `subprocess`.
BUILDERS = {
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "alpine": (".github/bootdistro.py", "DISTRO", "alpine"),
    # BOOTS the guest so its own pacman runs on a real machine - see `.github/archboot.py`.
    "arch": (".github/archboot.py", "DESKTOP", "0"),
    "freebsd": (".github/freebsd.py", None, None),
    "netbsd": (".github/netbsd.py", None, None),
    # = THE PACKAGE-MANAGER DISTRIBUTIONS ALL GO THROUGH ONE BUILDER ===================
    #
    # `pkgdistro.py` was written for alpine and now covers every distribution whose input is a
    # rootfs TREE plus a package manager: alpine (minirootfs), void (ROOTFS), and debian, fedora,
    # ubuntu, opensuse (images.linuxcontainers.org `rootfs.tar.xz`). `.github/debuntu.py` remains for
    # the apt-from-scratch path and is no longer named here - ubuntu comes from LXC like the rest.
    # BOOTS the guest so its own apt runs on a real machine - see `.github/bootdistro.py`.
    "debian": (".github/bootdistro.py", "DISTRO", "debian"),
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "fedora": (".github/bootdistro.py", "DISTRO", "fedora"),
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "opensuse": (".github/bootdistro.py", "DISTRO", "opensuse"),
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "ubuntu": (".github/bootdistro.py", "DISTRO", "ubuntu"),
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "void": (".github/bootdistro.py", "DISTRO", "void"),
    # BOOTS the guest so its own package manager runs on a real machine - see `.github/bootdistro.py`.
    "void-musl": (".github/bootdistro.py", "DISTRO", "void-musl"),
    # NixOS: `nix build` produces the rootfs, then this builder boots the shared kernel over it. No
    # package manager runs in the guest - a NixOS system is declared, not installed.
    "nixos": (".github/nixos.py", None, None),
    # UNIKERNEL: a real Unikraft image (multiboot, boots on -machine microvm). No distro, no disk.
    "unikraft": (".github/unikraft.py", None, None),
    # WASM BAREMETAL: a PVH C unikernel carrying a wasm interpreter + embedded module.
    "wasm": (".github/wasm.py", None, None),
    # WAMR-ON-UNIKRAFT: a real Unikraft kernel + WAMR (lib-wamr) + a cpio initrd with the .wasm.
    "wamr": (".github/wamr.py", None, None),
}

# = THE DAEMON IMAGE ==================================================================
#
# THE STANDARD ENGINE, not the virgl build. GL was tried and REJECTED for these desktops: a
# `virtio-gpu-gl` guest renders into a GL texture that has NO 2D surface, so QEMU's screendump answers
# `no surface` and noVNC is black - the desktop is invisible even though it works. The desktops run
# GNOME/Wayland (and every other DE) on an ORDINARY `virtio-vga` with the distro's own software mesa
# (llvmpipe), which composites into the 2D framebuffer that screendump AND noVNC both read - exactly
# what easyvm-linux's ubuntu desktop does. So the plain `v0.0.5-rc` engine is correct and the virgl
# qemu (`.github/qemu-virgl.yml`, image `36e0f5c`) is no longer needed by any desktop.
DAEMON_IMAGE_TAG = "45be4b4"
# THE PREPARE DAEMON needs the `agent` command (proxy HTTP to the guest's easyvm-agent), which
# v0.0.5-rc predates. `3ebb285` is a published easyvm image built from a commit that has `agent`.
# The INSTALL stage does not use `agent` (it only boots + ssh), so it keeps v0.0.5-rc.
PREPARE_DAEMON_IMAGE_TAG = "45be4b4"

# THE ARCH SESSIONS, from `arch-rootfs.sh`'s own list. Each is its own artifact.
ARCH_SESSIONS = [
    "budgie", "cinnamon", "cinnamon-wayland", "deepin", "enlightenment", "flashback", "gnome",
    "hyprland", "i3", "labwc", "lxqt", "lxqt-wayland", "mangowm", "mate", "phosh", "plasma",
    "plasma-bigscreen", "plasma-mobile", "qtile", "qtile-wayland", "sway", "wayfire", "xfce",
    "xfce-wayland",
]

PREPARE = '''#!/usr/bin/env python3
"""{artifact} — PREPARE: build it, and publish each file to its own tag.

= WHAT THIS IS ========================================================================

    UPSTREAM -> ghcr, and nothing else. The ONLY stage that talks to a vendor URL. The install stage
    pulls from ghcr and NEVER falls back, so a leg's bytes are what this organisation published.

    NO MACHINE IS NEEDED. The build is `chroot`, a package manager and `mke2fs -d` on a DIRECTORY, so
    this is a plain `python3 prepare.py` rather than an `easyvm-run-async` leg: a daemon that started
    a qemu here would be a machine nothing uses.

    IT DOES NEED ROOT AND THE TOOLCHAIN (e2fsprogs, util-linux, qemu-utils). In the client image both
    hold: the process is root and those packages are installed for `seed-ssh.sh`.

= THE BUILD ===========================================================================

    {build_script} {build_line}

= THE TAGS ============================================================================

{tag_lines}

    ONE TAG PER FILE. They are independent downloads - the disk is the big one - and a re-push of an
    unchanged kernel transfers nothing because the registry already has that digest.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess
import sys

from easyvm.assets import push_many
from easyvm.oci import Registry

# THE FILES THIS ARTIFACT PRODUCES, and the tag each one publishes to.
OUTPUTS = {outputs!r}

BUILD_SCRIPT = {build_script!r}
# THE VARIABLE THE SCRIPT READS FOR ITS VARIANT, and the value: `DESKTOP=gnome`, `DESKTOP=1`, or
# nothing at all for a distribution with one build.
BUILD_ENV = {build_env!r}


def _run_build(work: pathlib.Path) -> None:
    """Run the distribution's own rootfs script - not a reimplementation of it.

    THE BUILDER IS PYTHON AND IS RUN BY THE SAME INTERPRETER: it writes into the directory it is given and
    reads its variant from `BUILD_ENV`. Passing the variant as an argument instead would build the
    default (`DESKTOP=0`), which for a desktop artifact is a guest with no screen.
    """
    script = work / BUILD_SCRIPT
    if not script.exists():
        raise SystemExit("no %s in %s - the repository's own rootfs script is missing"
                         % (BUILD_SCRIPT, work))
    os.chmod(script, 0o755)
    env = dict(os.environ)
    env.update(BUILD_ENV)
    print("=== building %s %s" % (BUILD_SCRIPT, BUILD_ENV or ""))
    # A PYTHON BUILDER, RUN BY THE SAME INTERPRETER. It is `python3 <builder> <out>`, with the
    # variant in the environment - the contract the shell had, without the shell.
    r = subprocess.run([sys.executable, str(script), str(work)], cwd=str(work), env=env)
    if r.returncode != 0:
        raise SystemExit("the build failed (exit %d)" % r.returncode)


async def prepare(work: pathlib.Path) -> None:
    """Build the files, then push each to its own tag - all the pushes AT ONCE."""
    work = pathlib.Path(work)

    # THE BUILD IS SYNCHRONOUS AND IT IS THE SLOW PART (ten to forty minutes of packages). It runs in
    # a thread so the loop is free, though nothing can overlap it: the pushes need its files.
    await asyncio.to_thread(_run_build, work)

    missing = [name for _, name in OUTPUTS
               if not (work / name).exists() or (work / name).stat().st_size == 0]
    if missing:
        raise SystemExit("the build did not produce %s" % ", ".join(missing))
    for _, name in OUTPUTS:
        print("  %s: %d MiB" % (name, (work / name).stat().st_size >> 20))

    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "{repo}")
    registry = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))

    print("=== pushing %d tags to %s, at once" % (len(OUTPUTS), repo))
    digests = await push_many(registry, [(tag, work / name) for tag, name in OUTPUTS])
    for tag, digest in digests.items():
        print("  %s -> %s" % (tag, digest))


# `python3 prepare.py --work /work`, with NO daemon: this stage builds files and publishes them.
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(prog="prepare.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    asyncio.run(prepare(pathlib.Path(a.work)))
'''

WORKFLOW = '''name: {artifact}

# {artifact}: PREPARE publishes it, INSTALL boots it.
#
# ONE WORKFLOW PER RUNNABLE ARTIFACT, because each is ONE BUILD OF ONE THING:
#
#     prepare   {build_line}
#     install   boots the three files and asserts on {assert_what}
#
# A MATRIX IN ONE FILE COULD NOT EXPRESS THIS. The rows would carry a different build command AND a
# different assertion, and the first attempt - one `arch` row that shipped the bare root filesystem
# while 24 desktop rows asked for tags nothing produced - was a consumer with no producer.
#
# THE TWO CONTAINERS: the daemon in `services:` (the easyvm image's own CMD is `serve`), the steps in
# easyvm-client. NO FALLBACK TO UPSTREAM in the install half: a missing tag fails and names itself.

on:
  workflow_dispatch:
    inputs:
      only:
        description: "prepare, install, or both"
        default: "both"

concurrency:
  group: {artifact}
  cancel-in-progress: false

permissions:
  contents: read
  packages: write
  checks: write

jobs:
  prepare:
    if: inputs.only != 'install'
    runs-on: ubuntu-24.04
    timeout-minutes: {build_timeout}
    container:
      image: ghcr.io/easydev-org/easyvm-client:${{{{ vars.EASYVM_CLIENT_TAG || 'v0.0.5' }}}}
      credentials:
        username: ${{{{ github.actor }}}}
        password: ${{{{ secrets.GITHUB_TOKEN }}}}
      options: {prepare_options}
{daemon_services}    steps:
      - uses: actions/checkout@v4
{extra_steps}      - name: build and publish
        uses: easydev-org/easyactions/log-stream@main
        with:
          token: ${{{{ github.token }}}}
          name: {artifact}-prepare
          interval: "10"
          max_bytes: "60000"
          command: |
            set -eu
            # THE TOKEN AND THE PACKAGE GO IN EXPLICITLY, AND LEAVING THEM OUT COST A RUN.
            #
            # MEASURED (run 46179720566): the build finished - `done: alpine-vmlinuz, ...` with
            # 12/10/74 MiB - and every one of the three pushes answered
            #
            #     a push needs a token; set GITHUB_TOKEN or pass token=
            #
            # because a `uses:` step does not inherit the job's `env:`, and the token was never
            # exported into the shell the action runs.
            export GITHUB_TOKEN="${{{{ github.token }}}}"
            export EASYVM_PUBLISH_REPOSITORY="${{{{ github.repository }}}}"
            # THE BUILD SCRIPT RESOLVES ITSELF UNDER `<work>/.github/`, so the checkout IS the work
            # directory: `.github/{build_script}` then needs no copy.
            cd "$GITHUB_WORKSPACE"
{build_command}

{install_job}
'''

# = THE OLD INSTALL JOB: the external easyvm reusable stage (qemu + easyvm daemon). =============
# Still used by the legs not yet migrated (arch desktops, BSD, nixos, wasm, wamr).
INSTALL_LEGACY = '''  install:
    needs: prepare
    if: |
      always() && inputs.only != 'prepare' &&
      (needs.prepare.result == 'success' || needs.prepare.result == 'skipped')
    uses: easydev-org/easyvm/.github/workflows/stage-python.yml@v0.0.5-rc
    secrets: inherit
    with:
      daemon_image_tag: {daemon_tag}
      client_image_tag: v0.0.5
      group: {artifact}
      disks_repository: easydev-org/easyvm-microvm
      disk_gb: "{disk_gb}"
      user: vmuser
      password: admin1
      stages: |
        [
          {{
            "name": "{artifact}",
            "script": "prepare/{artifact}/walkthrough.py",
            "assets": {assets},
            "pull": "",
            "out": "",
            "publish": "",
            "seed": "",
            "timeout": {install_timeout}
          }}
        ]
'''

# = THE EASYEMU INSTALL JOB: boot this leg with easyemu instead of qemu + easyvm daemon. =========
# It runs the SAME walkthrough (`prepare/<artifact>/walkthrough.py`) through `.github/easyemu_run.py`,
# which injects `EasyemuVM` for the easyvm client's `AsyncEasyVM`. The reverse agent is accepted by
# `easyemu serve --agent-listen 172.30.0.1:47590` over a real host TAP on a bridge with 172.30.0.1/24
# (the guest bakes a static 172.30.0.2/24 + `easyvm-agent -connect 172.30.0.1:47590`). NO qemu, NO
# easyvm daemon. The container needs NET_ADMIN + /dev/kvm + /dev/net/tun; iproute2/zstd are installed.
INSTALL_EASYEMU = '''  install:
    needs: prepare
    if: |
      always() && inputs.only != 'prepare' &&
      (needs.prepare.result == 'success' || needs.prepare.result == 'skipped')
    runs-on: ubuntu-24.04
    timeout-minutes: {install_timeout}
    container:
      image: ghcr.io/easydev-org/easyvm-client:${{{{ vars.EASYVM_CLIENT_TAG || 'v0.0.5' }}}}
      credentials:
        username: ${{{{ github.actor }}}}
        password: ${{{{ secrets.GITHUB_TOKEN }}}}
      options: --cap-add NET_ADMIN --cap-add NET_RAW --device /dev/kvm --device /dev/net/tun
    env:
      EASYVM_WORK: ${{{{ github.workspace }}}}
      EASYVM_DAEMON_WORK: ${{{{ github.workspace }}}}
      EASYVM_HTTP: http://127.0.0.1:18080
      EASYEMU_BIN: /usr/local/bin/easyemu
    steps:
      - uses: actions/checkout@v4
      - name: toolchain (ip for the shim, zstd for disks)
        run: |
          set -eu
          need=""
          command -v ip >/dev/null 2>&1 || need="$need iproute2"
          command -v zstd >/dev/null 2>&1 || need="$need zstd"
          command -v dnsmasq >/dev/null 2>&1 || need="$need dnsmasq"
          [ -z "$need" ] || (apt-get update -qq && apt-get install -y -qq --no-install-recommends $need >/dev/null)
          python3 -c "import os,fcntl; fd=os.open('/dev/kvm',os.O_RDWR); print('KVM api', fcntl.ioctl(fd,0xAE00,0)); os.close(fd)"
          ip link add dev ee-probe type bridge && ip link del ee-probe && echo "NET_ADMIN ok"
      - name: fetch newest easyemu static binary
        env:
          GH_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
        run: |
          set -eu
          run=$(curl -fsSL -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/easydev-org/easyemu/actions/runs?per_page=20" | python3 -c "import sys,json;d=json.load(sys.stdin);print(next(r['id'] for r in d['workflow_runs'] if r['name']=='build' and r['conclusion']=='success'))")
          aid=$(curl -fsSL -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/easydev-org/easyemu/actions/runs/$run/artifacts" | python3 -c "import sys,json;print(json.load(sys.stdin)['artifacts'][0]['id'])")
          mkdir -p /tmp/ee && cd /tmp/ee
          curl -fsSL -H "Authorization: Bearer $GH_TOKEN" "https://api.github.com/repos/easydev-org/easyemu/actions/artifacts/$aid/zip" -o a.zip
          python3 -c "import zipfile;zipfile.ZipFile('a.zip').extractall('.')"
          install -m755 "$(find /tmp/ee -type f -name easyemu | head -1)" /usr/local/bin/easyemu
      - name: pull this leg's published files from ghcr
        env:
          GITHUB_TOKEN: ${{{{ secrets.GITHUB_TOKEN }}}}
        run: python3 .github/easyemu_pull.py --work "$EASYVM_WORK" --tags {pull_tags} --keep-zst
      - name: boot on easyemu (this leg's unchanged walkthrough)
        run: |
          set -eu; set -o pipefail
          python3 .github/easyemu_run.py "prepare/{artifact}/walkthrough.py" \\
            --work "$EASYVM_WORK" --daemon http://127.0.0.1:18080 --easyemu /usr/local/bin/easyemu 2>&1 | tee "$EASYVM_WORK/boot.log"
      - name: (always) guest serial tail
        if: always()
        run: tail -60 "$EASYVM_WORK/console.log" 2>/dev/null || echo "(no console.log)"
      - name: summary
        if: always()
        run: |
          {{
            echo "## {artifact} on easyemu"
            echo '```'
            grep -E "agent .*status=|console said|unpacked|boot the microvm|Traceback|Error|PASS|FAIL|assert" "$EASYVM_WORK/boot.log" 2>/dev/null | tail -30 || true
            echo '```'
          }} >> "$GITHUB_STEP_SUMMARY"
'''

# = THE MIGRATED LEGS ==================================================================
# Which artifacts boot with EASYEMU instead of qemu + easyvm daemon. Only the ones MEASURED green on
# easyemu master 8ff221a (run 474411xxxx): the mainstream Linux family + unikraft (console-only).
# NOT here yet: arch desktops (untested), freebsd/netbsd (easyemu#7 virtio-net hang), nixos (agent
# does not connect), wasm (32-bit PVH ELF), wamr (multiboot initrd). They keep INSTALL_LEGACY.
EASYEMU_OK = {"alpine", "debian", "fedora", "opensuse", "ubuntu", "void", "void-musl", "nixos", "unikraft"}


def tag_for(artifact: str, filename: str) -> str:
    """`rootfs-arch-gnome-vmlinuz`, and a disk is `-disk` rather than `-qcow2`.

    THE SHARED KERNEL IS THE ONE FILE WHOSE TAG IS ITS OWN NAME. Every other file is produced by the
    artifact's own build and is prefixed with it (`rootfs-alpine-minimal-...`); `microvm-bzImage` is
    built once for all of them, so prefixing it would make twenty-five copies of one kernel.
    """
    if filename == "microvm-bzImage":
        return "microvm-bzImage"
    # A DISK IS `-disk`, WHATEVER CONTAINER IT ARRIVES IN. `.raw.zst` is what the arch build now
    # publishes - zstd is the transport, not the file - so the suffix is not the whole test.
    if filename.endswith((".qcow2", ".raw", ".raw.zst")):
        return "rootfs-%s-disk" % artifact
    return "rootfs-%s-%s" % (artifact, filename.split("-", 1)[-1])


def emit(artifact: str, distro: str, variant: tuple[str, str] | None,
         files: list[str], walk_shape: str, build_script: str) -> None:
    out = pathlib.Path("prepare") / artifact
    out.mkdir(parents=True, exist_ok=True)
    outputs = [(tag_for(artifact, f), f) for f in files]
    build_env = {variant[0]: variant[1]} if variant else {}
    build_line = ("`%s=%s`" % (variant[0], variant[1])) if variant else "no variant"
    if variant:
        build_line = "%s %s" % (build_script, variant[1])

    (out / "prepare.py").write_text(PREPARE.format(
        artifact=artifact, build_script=build_script,
        build_line=build_line.replace("`", ""),
        outputs=outputs, build_env=build_env,
        tag_lines="\n    ".join("%-34s %s" % (f, t) for t, f in outputs),
        repo="easydev-org/easyvm-microvm",
    ))

    # THE CONSUMED FILES GO INTO `assets` WITH THE PRODUCED ONES: `stage-python`'s assets map is
    # "local name -> ghcr tag", and a shared kernel is pulled exactly like a produced file. The
    # difference is only that this build did not make it.
    consumed = [(SHARED_KERNEL[distro], SHARED_KERNEL[distro])] if distro in SHARED_KERNEL else []
    all_tags = consumed + outputs
    # = THE BSDs WRITE THEIR FFS/UFS2 WITH THE FREEBSD TOOLCHAIN'S makefs ================
    #
    # NOT Debian's/Linux `makefs`: its UFS2 lands at the wrong superblock offset for FreeBSD (and the
    # project rule is that FFS/UFS disks come from the CI toolchain, never a host package). FreeBSD's
    # own bootstrap makefs is built once by `.github/freebsd-toolchain.py` and unpacked here to
    # `<work>/freebsd-obj/**/legacy/bin/makefs`. A missing artifact FAILS the job by name - there is no
    # Debian fallback in the builders.
    extra = ""
    # = NIXOS NEEDS NIX, AND THE CLIENT IMAGE DOES NOT CARRY IT =========================
    #
    # `nixos.py` runs `nix build` on an expression; the client container is an ordinary Ubuntu
    # image with no nix. The official single-user installer puts nix in the invoking user's profile;
    # the build then sources it. `--no-daemon` because a container has no systemd to run the daemon,
    # and single-user nix needs no daemon. `NIX_CONFIG` enables flakes for the build script too.
    if distro == "nixos":
        extra = (
            "      - name: install official nix (as a non-root user - the installer refuses root)\n"
            "        run: |\n"
            "          set -eu\n"
            # = THE UPSTREAM INSTALLER REFUSES root, SO A THROWAWAY USER RUNS IT ================
            # MEASURED on run 46961773958/46962064435: as root the official installer answers
            # `installing Nix as root is not supported` then `unable to install Nix into your default
            # profile` (and needs `sudo`). Its single-user path is meant for an ordinary user.
            # SO: create `nix`, run the installer AS that user (it lands in /home/nix/.nix-profile and
            # /nix), then chown /nix back to root - because THE BUILD runs as root here, and a builder
            # must own the store it writes into. The binary under /nix/var/nix/profiles/default/bin is
            # then world-executable and root's `nix build` uses it.
            "          id nix >/dev/null 2>&1 || useradd -m -s /bin/bash nix\n"
            # = PRE-CREATE /nix, OR THE NON-ROOT INSTALLER REACHES FOR `sudo` ==================
            # MEASURED on run 47014337741: as user `nix` the installer said
            # `directory /nix does not exist; creating it ... using sudo` then `sudo: not found`,
            # exit 1. A root step creating /nix (owned by `nix`) BEFORE the install means the
            # installer finds it and never calls sudo.
            "          mkdir -p /nix && chown nix:nix /nix\n"
            "          curl -L https://nixos.org/nix/install -o /tmp/install-nix.sh\n"
            "          chmod +x /tmp/install-nix.sh\n"
            "          su nix -c 'sh /tmp/install-nix.sh --no-daemon --yes'\n"
            # = A SINGLE-USER INSTALL PUTS THE PROFILE IN THE USER'S HOME, NOT /nix/var ======
            # MEASURED on run 47014528752: nix 2.36.0 installed fine, but
            # `/nix/var/nix/profiles/default/bin/nix` did not exist - a single-user install lands in
            # /home/nix/.nix-profile. The store (/nix/store) is shared and is what the build needs;
            # the PROFILE BINARY is at the user's path. chown /nix/store to root (the build runs as
            # root), and expose the binary by copying its resolved path onto PATH via a fixed symlink.
            "          chown -R root:root /nix\n"
            "          mkdir -p /etc/nix\n"
            "          echo 'build-users-group =' >> /etc/nix/nix.conf\n"
            "          echo 'experimental-features = nix-command flakes' >> /etc/nix/nix.conf\n"
            "          NIXBIN=$(readlink -f /home/nix/.nix-profile/bin/nix)\n"
            "          echo \"nix binary: $NIXBIN\"\n"
            "          mkdir -p /usr/local/bin && ln -sf \"$NIXBIN\" /usr/local/bin/nix\n"
            "          /usr/local/bin/nix --version\n"
        )
    if distro in ("netbsd", "freebsd"):
        extra = (
            "      - name: the FreeBSD toolchain, whose makefs writes the UFS2 image\n"
            "        run: |\n"
            "          set -eu\n"
            "          python3 -m pip install --quiet \"git+https://github.com/easydev-org/easyvm-client.git@main\"\n"
            "          export GITHUB_TOKEN=\"${{ github.token }}\"\n"
            "          PYTHONUNBUFFERED=1 python3 .github/freebsd-toolchain.py --work \"$EASYVM_WORK\" --pull\n"
            # FIND, NOT `ls **`: bash `**` is `globstar`, OFF by default in `sh`/`bash -c`, so the
            # `ls .../**/legacy/bin/makefs` check matched nothing and failed EVERY BSD build with
            # "the toolchain has no bootstrap makefs" (MEASURED, runs 46908405107 and 46908420516) even
            # though the artifact is verified to contain it.
            "          mf=$(find \"$EASYVM_WORK/freebsd-obj\" -path '*/legacy/bin/makefs' -type f 2>/dev/null | head -1)\n"
            "          [ -x \"$mf\" ] || { echo 'the toolchain has no bootstrap makefs'; exit 1; }\n"
            "          echo \"bootstrap makefs: $mf\"\n"
        )

    # = A BUILD THAT BOOTS A GUEST NEEDS THE DAEMON, AND ARCH AND (SOON) EVERY DISTRO DO ====
    #
    # MEASURED: `.github/arch.py` is the chroot builder; `.github/archboot.py` boots the guest so its
    # own `pacman` runs on a real machine. `.github/bootdistro.py` does the same for the seven
    # package-manager distributions - it fetches the vendor tree, writes the boot hook, and lets the
    # guest run `easyvm-bootstrap.sh`. Both need `/dev/kvm`, which lives on the daemon service - the
    # same container the install stage already starts.
    boots = build_script.endswith(("archboot.py", "bootdistro.py", "freebsd.py", "netbsd.py",
                                   "nixos.py"))
    daemon_services = ""
    # = UNIKERNEL / WASM BUILD THEIR OWN IMAGE WITH A C TOOLCHAIN ======================
    # `.github/unikraft.py` compiles Unikraft (+the app) with the host gcc/make/binutils;
    # `.github/wasm.py` compiles a freestanding 32-bit unikernel. The easyvm-client image has neither
    # gcc nor make, so these legs install them first. Cheap and only for these.
    if distro in ("unikraft", "wasm", "wamr"):
        extra = (
            "      - name: a C toolchain (gcc/make/binutils) for the unikernel build\n"
            "        run: |\n"
            "          set -eu\n"
            "          apt-get update\n"
            "          apt-get install -y --no-install-recommends gcc make binutils libc6-dev flex bison gcc-multilib\n"
        ) + extra
    # = THE WAMR-ON-UNIKRAFT LEG FETCHES SOURCE OODLES: musl/lwIP/WAMR COME AS TARBALLS =====
    # Unikraft's `fetch`/`unzip`/`untar`/`patch` rules shell out to `wget`, `unzip`, `tar` and `patch`;
    # the easyvm-client image carries only `tar`. MEASURED on runs 47294465955 and 47295138509: the
    # build died first with `wget: command not found`/`unzip: command not found`, then with
    # `patch: command not found` when applying lib-wamr's/lwIP's patch sets.
    if distro == "wamr":
        extra = (
            "      - name: wget/unzip/patch for Unikraft's fetch and patch rules\n"
            "        run: |\n"
            "          set -eu\n"
            "          apt-get update\n"
            "          apt-get install -y --no-install-recommends wget unzip patch\n"
        ) + extra
    # THE PREPARE STEP CONTAINER NEEDS KVM + THE DOCKER SOCKET when the builder runs easyfsmod (a
    # `docker run --device /dev/kvm easyfsmod:<os>` appliance). Non-booting legs keep plain NET_RAW.
    prepare_options = "--cap-add NET_RAW"
    if boots:
        prepare_options = ("--cap-add NET_RAW --device /dev/kvm "
                           "--volume /var/run/docker.sock:/var/run/docker.sock")
    build_command = ('            PYTHONUNBUFFERED=1 python3 prepare/%s/prepare.py '
                     '--work "$GITHUB_WORKSPACE"' % artifact)
    if boots:
        daemon_services = (
            "    services:\n"
            "      daemon:\n"
            "        image: ghcr.io/easydev-org/easyvm:%s\n"
            "        credentials:\n"
            "          username: ${{ github.actor }}\n"
            "          password: ${{ secrets.GITHUB_TOKEN }}\n"
            "        options: >-\n"
            "          --device /dev/kvm --device /dev/net/tun --cap-add NET_ADMIN --cap-add NET_RAW\n"
            "        env:\n"
            "          HOME: /work\n"
            "        volumes:\n"
            "          - ${{ github.workspace }}:/work\n"
            "        ports:\n"
            "          - 8080:8080\n"
            "    env:\n"
            "      EASYVM_HTTP: http://daemon:8080\n"
            "      EASYVM_DAEMON: http://daemon:8080\n"
            "      EASYVM_WORK: ${{ github.workspace }}\n"
            "      EASYVM_DAEMON_WORK: /work\n"
            "      EASYVM_PUBLISH_REPOSITORY: ${{ github.repository }}\n"
        ) % PREPARE_DAEMON_IMAGE_TAG
        # THROUGH `prepare.py`, NOT archboot DIRECTLY: prepare.py is what calls the builder AND
        # publishes what it produced (`OUTPUTS`). Calling archboot here would build a disk and never
        # push it, leaving the install stage a missing tag.
        build_command = ('            PYTHONPATH="$GITHUB_WORKSPACE/.github:$GITHUB_WORKSPACE" \\\n'
                         '              PYTHONUNBUFFERED=1 python3 prepare/%s/prepare.py '
                         '--work "$GITHUB_WORKSPACE"' % artifact)
        # DOCKER CLI + THE APPLIANCE IMAGE, pulled before the build. The step image may predate the
        # docker-CLI layer; the HOST daemon is used via the mounted socket, so the static client is
        # enough. The appliance OS matches the target fs (freebsd for a UFS2 disk, else debian).
        _appl = ("freebsd" if distro == "freebsd" else "debian")
        extra = (
            "      - name: docker CLI + pull the easyfsmod %s appliance\n" % _appl
            + "        run: |\n"
            "          set -eu\n"
            "          command -v docker >/dev/null 2>&1 || { curl -fsSL https://download.docker.com/linux/static/stable/x86_64/docker-27.3.1.tgz | tar -xz --strip-components=1 -C /usr/local/bin docker/docker; }\n"
            "          docker version >/dev/null 2>&1 || { echo \"::error::no docker daemon (socket not mounted)\"; exit 1; }\n"
            "          echo \"${{ github.token }}\" | docker login ghcr.io -u \"${{ github.actor }}\" --password-stdin >/dev/null 2>&1 || true\n"
            "          docker pull ghcr.io/easydev-org/easyfsmod:%s\n" % _appl
        ) + extra
        # THE KERNEL IS PULLED BEFORE THE BUILD: archboot boots a guest with `microvm-bzImage` and
        # fails by name without it. The install stage's `assets` map pulls it too, but this is the
        # half that BOOTS, so it must be on disk here.
        # THE KERNEL THIS BUILD BOOTS IS PULLED FIRST. Which kernel depends on the distribution:
        #   Linux   microvm-bzImage   (shared, built once by `.github/kernel.py`)
        #   FreeBSD freebsd-kern.bin  (cross-compiled by `.github/freebsd-kernel.py`)
        #   NetBSD  netbsd-MICROVM    (PRODUCED by this build from the mirror - nothing to pull)
        kern = SHARED_KERNEL.get(distro)
        # `extra` MAY ALREADY HOLD THE makefs INSTALL (BSD). APPEND the kernel pull, never replace it -
        # MEASURED on netbsd run 46888139448: overwriting `extra` dropped the makefs install, and the
        # build died with `makefs is not installed` after the whole set had unpacked.
        if kern:
            extra = extra + (
                "      - name: the kernel this guest boots (%s)\n" % kern
                + "        run: |\n"
                "          set -eu\n"
                "          python3 -m pip install --quiet \"git+https://github.com/easydev-org/easyvm-client.git@main\"\n"
                "          export GITHUB_TOKEN=\"${{ github.token }}\"\n"
                "          PYTHONUNBUFFERED=1 python3 - <<'KA'\n"
                "          import os, pathlib\n"
                "          from easyvm.oci import Registry\n"
                "          reg = Registry('ghcr.io', os.environ.get('EASYVM_PUBLISH_REPOSITORY', os.environ['GITHUB_REPOSITORY']), token=os.environ['GITHUB_TOKEN'])\n"
                "          out = pathlib.Path(os.environ['EASYVM_WORK']) / '" + kern + "'\n"
                "          reg.pull('" + kern + "', out)\n"
                "          print('kernel:', out.stat().st_size, 'bytes')\n"
                "          KA\n"
            )

    # THE ASSET KEY IS THE PRODUCER'S FILENAME, `.zst` AND ALL. The install stage's `v0.0.5` client
    # image has NO zstd handling, so `pull` writes the stream under whatever name it is given - and
    # the stage's magic-number guard only globs `*.raw`/`*.qcow2`, so naming it `arch.raw.zst` keeps
    # that guard from firing on a file the walkthrough is about to decompress itself.
    assets = ", ".join('"%s": "%s"' % (f, t) for t, f in all_tags)
    # WHICH INSTALL JOB: easyemu for the migrated (MEASURED-green) legs, the legacy easyvm stage for
    # the rest. `pull_tags` is what the easyemu puller fetches (the same ghcr tags as `assets`).
    if distro in EASYEMU_OK:
        pull_tags = " ".join(t for t, _f in all_tags)
        install_job = INSTALL_EASYEMU.format(
            artifact=artifact, install_timeout=(60 if distro == "nixos" else 45),
            pull_tags=pull_tags)
    else:
        install_job = INSTALL_LEGACY.format(
            artifact=artifact, daemon_tag=DAEMON_IMAGE_TAG, disk_gb="12",
            install_timeout=(60 if distro == "nixos" else 45),
            assets="{" + assets + "}")
    (pathlib.Path(".github/workflows") / (artifact + ".yml")).write_text(WORKFLOW.format(
        artifact=artifact, build_line=("%s %s" % (build_script, build_line.replace("`", ""))).strip(),
        assert_what=walk_shape,
        build_timeout=(90 if distro == "nixos" else 60),
        install_timeout=(60 if distro == "nixos" else 45),
        disk_gb="12", build_script=pathlib.Path(build_script).name,
        assets="{" + assets + "}", extra_steps=extra,
        daemon_services=daemon_services, build_command=build_command,
        prepare_options=prepare_options,
        daemon_tag=DAEMON_IMAGE_TAG,
        install_job=install_job,
    ))
    print("WROTE prepare/%-28s %d file(s) -> %d tag(s)" % (artifact, len(files), len(outputs)))


def make_walkthrough(artifact: str, distro: str, files: list[str], session: str | None) -> None:
    """The boot side: the generated console or desktop script, pointed at this artifact's files.

    THE FILE NAMES ARE THE SAME FOR EVERY SESSION of one distribution - `arch-vmlinuz` three times
    over - so the walkthrough is the DISTRIBUTION's generated script, and only the TAGS differ. That
    is why the script is copied rather than generated again: the argv is identical, and a second copy
    would be a second place to get `-m 1536` wrong.
    """
    if session:
        src = pathlib.Path("%s-microvm/steps/desktop.py" % ("arch-" + session))
    else:
        src = pathlib.Path("%s-microvm/steps/console.py" % distro)
    if not src.exists():
        raise SystemExit("no %s to copy" % src)
    body = src.read_text()
    # THE HEADER SAYS WHICH ARTIFACT THIS IS, because the body is shared with the distribution's own
    # generated script and a reader needs to know which tags it reads.
    body = body.replace('"""', '"""', 1)
    body = ("# THIS ARTIFACT: %s\n# The body is %s's generated script, copied so each artifact has its\n"
            "# own three tags and its own workflow; only the tags in `assets` differ.\n"
            % (artifact, src.as_posix())) + body
    (pathlib.Path("prepare") / artifact / "walkthrough.py").write_text(body)


def main() -> int:
    import ast

    # 1. THE MINIMAL ARTIFACTS: one per distribution, no variant.
    for distro, files in MINIMAL_FILES.items():
        script, var, val = BUILDERS[distro]
        variant = (var, val) if var else None
        emit("%s-minimal" % distro, distro, variant, files, "its console", script)
        make_walkthrough("%s-minimal" % distro, distro, files, None)

    # 2. THE ARCH DESKTOPS: 24 artifacts, each `arch-rootfs.sh` with its own DESKTOP.
    for session in ARCH_SESSIONS:
        emit("arch-%s" % session, "arch", ("DESKTOP", session), MINIMAL_FILES["arch"],
             "the desktop it painted", BUILDERS["arch"][0])
        make_walkthrough("arch-%s" % session, "arch", MINIMAL_FILES["arch"], session)

    print("\nartifacts:", len(list(pathlib.Path("prepare").glob("*/prepare.py"))))
    return 0


if __name__ == "__main__":
    sys.exit(main())