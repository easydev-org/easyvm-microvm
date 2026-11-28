#!/usr/bin/env python3
"""Write one `steps/prepare.py` per microvm distribution, from ITS OWN walk.

= WHAT A PREPARE SCRIPT DOES, AND THE ONE RULE IT FOLLOWS ==============================

    UPSTREAM -> ghcr, and nothing else. It builds the files a microvm boots (with the repository's
    own `-rootfs.sh`: chroot, apk/dnf/zypper, mke2fs) and pushes EACH FILE TO ITS OWN TAG. The
    install leg then reads ghcr and never falls back to a vendor URL, so what a leg boots is what
    this organisation published.

= WHY THE FILE LIST COMES FROM THE WALK ==============================================

    `alpine.qcow2`, `netbsd-MICROVM`, `nixos-rootfs.qcow2` - the names differ per distribution and
    they are what the console script's `NEEDS` holds and what its argv passes to qemu. Reading them
    from the walk means the prepare script and the install script cannot disagree about a filename,
    which would be a `qemu: could not load kernel` after a ten-minute build.

Usage:
    python3 .github/make-prepare.py --all
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys

# THE SCRIPT THAT BUILDS EACH DISTRIBUTION'S FILES, and the seed family its package manager speaks.
BUILDERS = {
    "alpine": ".github/alpine-rootfs.sh",
    "arch": ".github/arch-rootfs.sh",
    "debian": ".github/debian-rootfs.sh",
    "fedora": ".github/fedora-rootfs.sh",
    "leap": ".github/leap-rootfs.sh",
    "netbsd": ".github/netbsd-rootfs.sh",
    "nixos": None,          # built by a nix flake in its own workflow, not a shell script here
    "ubuntu": ".github/ubuntu-rootfs.sh",
}

TEMPLATE = '''#!/usr/bin/env python3
"""{distro} — PREPARE: build the files this microvm boots, and publish each to its own tag.

= WHAT THIS STAGE IS, AND WHAT IT IS NOT ==============================================

    PREPARE TALKS TO UPSTREAM AND PUSHES TO ghcr. It is the only stage that does. The install stage
    pulls from ghcr and NEVER falls back to a vendor URL, so a leg's bytes are what this
    organisation published rather than whatever a mirror served this afternoon.

    IT NEEDS NO MACHINE. The files are assembled with `chroot` and `mke2fs -d` on a DIRECTORY, which
    is why this is a plain `python3 prepare.py` and not an `easyvm-run-async` leg: a daemon that
    started a qemu here would be a machine nothing uses.

    IT DOES NEED THE TOOLCHAIN AND ROOT - e2fsprogs, util-linux, qemu-utils - and in the client
    image both hold: the process is root and those packages are installed for `seed-ssh.sh`.

= THREE FILES, THREE TAGS =============================================================

    {files_lines}

    ONE TAG PER FILE, because they are independent downloads (the disk is the big one) and a re-push
    of an unchanged kernel transfers nothing. A `.tar` was the old shape, and it existed only because
    `oras` was invoked per FILE; the manifest is already a list of layers.
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import subprocess

from easyvm.assets import push_many
from easyvm.oci import Registry

# THE FILES THIS GUEST NEEDS, from its own walk's `needs:`. The name is what the console script's
# argv passes to qemu; the tag is where it lives in the package.
OUTPUTS = {outputs!r}

# THE SCRIPT THAT BUILDS THEM - the repository's own, so this file carries no distro knowledge.
BUILD_SCRIPT = {build_script!r}


def _run_build(work: pathlib.Path) -> None:
    """Run the distribution's rootfs script, which writes the files into `work`.

    IT IS A SUBPROCESS AND NOT A REIMPLEMENTATION. The build is `chroot`, a package manager and
    `mke2fs -d`, each with its own flags; a second copy in Python would be {script_lines} measured
    lines to keep in step for no gain.
    """
    script = work / BUILD_SCRIPT
    if not script.exists():
        raise SystemExit("no %s in %s - the repository's own rootfs script is missing"
                         % (BUILD_SCRIPT, work))
    os.chmod(script, 0o755)
    print("=== building %s (chroot + packages + mke2fs, as root)" % BUILD_SCRIPT)
    r = subprocess.run(["sh", str(script), str(work)], cwd=str(work))
    if r.returncode != 0:
        raise SystemExit("the rootfs build failed (exit %d)" % r.returncode)


async def prepare(work: pathlib.Path) -> None:
    """Build the files, then push each to its own tag - all the pushes AT ONCE."""
    work = pathlib.Path(work)

    # THE BUILD IS SYNCHRONOUS AND IT IS THE SLOW PART. It runs in a thread so the loop is free,
    # though there is nothing to overlap it with: the pushes need its files.
    await asyncio.to_thread(_run_build, work)

    missing = [name for _, name in OUTPUTS
               if not (work / name).exists() or (work / name).stat().st_size == 0]
    if missing:
        raise SystemExit("the build did not produce %s" % ", ".join(missing))
    for _, name in OUTPUTS:
        print("  %s: %d MiB" % (name, (work / name).stat().st_size >> 20))

    repo = os.environ.get("EASYVM_PUBLISH_REPOSITORY", "easydev-org/easyvm-microvm")
    registry = Registry("ghcr.io", repo, token=os.environ.get("GITHUB_TOKEN", ""))

    print("=== pushing %d tags to %s, at once" % (len(OUTPUTS), repo))
    digests = await push_many(registry, [(tag, work / name) for tag, name in OUTPUTS])
    for tag, digest in digests.items():
        print("  %s -> %s" % (tag, digest))


# `python3 prepare.py --work /work`, with NO daemon: this stage builds files and publishes them.
if __name__ == "__main__":
    import sys

    ap = argparse.ArgumentParser(prog="prepare.py")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    a = ap.parse_args()
    asyncio.run(prepare(pathlib.Path(a.work)))
'''


def needs_of(walk: pathlib.Path) -> list[str]:
    m = re.search(r'^step "needs ([^"]+)"', walk.read_text(), re.M)
    if not m:
        raise SystemExit("%s has no `needs:`" % walk)
    return m.group(1).split()


def tag_for(distro: str, filename: str) -> str:
    """`alpine-vmlinuz` -> `rootfs-alpine-vmlinuz`; `alpine.qcow2` -> `rootfs-alpine-disk`.

    THE DISK GETS `-disk` RATHER THAN ITS SUFFIX, because a tag has no extension and
    `rootfs-alpine-qcow2` reads like a format rather than a thing. Every other name is already the
    kind of file it is.
    """
    if filename.endswith(".qcow2"):
        return "rootfs-%s-disk" % distro
    suffix = filename[len(distro) + 1:] if filename.startswith(distro + "-") else filename
    return "rootfs-%s-%s" % (distro, suffix)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--all", action="store_true")
    ap.add_argument("walks", nargs="*")
    a = ap.parse_args()

    walks = (sorted(pathlib.Path(".").glob("*-microvm/steps/console.walk"))
             if a.all else [pathlib.Path(w) for w in a.walks])
    if not walks:
        print("nothing to do")
        return 1

    for walk in walks:
        distro = walk.parent.parent.name.replace("-microvm", "")
        builder = BUILDERS.get(distro)
        if not builder:
            print("SKIP %-46s no builder script for %r" % (walk, distro))
            continue
        needs = needs_of(walk)
        outputs = [(tag_for(distro, n), n) for n in needs]
        script = pathlib.Path(builder)
        body = TEMPLATE.format(
            distro=distro,
            outputs=outputs,
            build_script=builder,
            files_lines="\n    ".join("%-24s -> %s" % (n, t) for t, n in outputs),
            script_lines=len(script.read_text().splitlines()) if script.exists() else 0,
        )
        out = walk.parent / "prepare.py"
        out.write_text(body)
        import ast
        ast.parse(body)
        print("WROTE %-46s %d tag(s)" % (out, len(outputs)))
    return 0


if __name__ == "__main__":
    sys.exit(main())