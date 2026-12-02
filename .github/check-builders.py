#!/usr/bin/env python3
"""Every builder must be WIRED: it imports `configure_guest` and calls it.

= MEASURED, AND IT COST A FORTY-MINUTE BUILD ==========================================

`configure_guest` was added to four builders. In three the import landed; in `pkgdistro.py` the
`str.replace` meant to add it did not match, and nothing noticed until the END of a real CI build:

    NameError: name 'configure_guest' is not defined

after the minirootfs was fetched, apk had installed the kernel, mkinitfs had run, and
`_alpine_guest_config` had already configured the guest. The disk was never written.

THE LOCAL TESTS DID NOT CATCH IT because they drove `guestcfg` DIRECTLY - they never imported a
builder, and the name is used inside a function, so nothing resolves it until that line runs.

= WHAT THIS CHECKS, AND WHAT IT DELIBERATELY DOES NOT =================================

It checks THREE facts per builder, all of which are about the WIRING rather than about Python:

    1  the file parses
    2  it imports `configure_guest` by name
    3  it CALLS `configure_guest` somewhere in the file

IT DOES NOT TRY TO FIND UNDEFINED NAMES. An earlier version of this script did, and it reported
`e`, `out`, `k` and `v` - every `except ... as e`, every `for k, v in`, every comprehension variable -
because deciding whether a name is a local needs the full scope chain, not one `ast.walk`. A check
that cries wolf is turned off, and then it catches nothing at all.

THE REAL FIX FOR THE CLASS OF BUG IS IN THE WORKFLOW: `check-builders.py` runs BEFORE the build, so a
builder that cannot even load costs seconds. This file is that check, made small enough to be right.
"""
from __future__ import annotations

import ast
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
BUILDERS = ["arch.py", "debuntu.py", "pkgdistro.py", "netbsd.py", "archboot.py"]
# BUILDERS THAT CONFIGURE BY BOOTING, NOT BY CHROOT: they do not call `configure_guest` (it
# chroots internally, the thing they exist to avoid). They must instead import the boot
# mechanism (`seedboot`) and, for the generic one, the spec source (`pkgdistro.DISTRIBUTIONS`).
BOOT_BUILDERS = {"archboot.py": ("seedboot", None), "bootdistro.py": ("seedboot", "pkgdistro"),
                 # nixos writes its own expression and boots the shared kernel; it has no vendor
                 # spec (no `pkgdistro.DISTRIBUTIONS` row), only the boot mechanism.
                 "nixos.py": ("seedboot", None)}


def main() -> int:
    problems: list[str] = []
    for name in BUILDERS + list(BOOT_BUILDERS):
        path = HERE / name
        if not path.exists():
            problems.append("%s: missing" % name)
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError as e:
            problems.append("%s: does not parse: %s" % (name, e))
            continue

        imported = False
        called = False
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "guestcfg":
                if any((a.asname or a.name) == "configure_guest" for a in node.names):
                    imported = True
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "configure_guest"):
                called = True

        if name in BOOT_BUILDERS:
            # A BOOT BUILDER CONFIGURES THE GUEST BY RUNNING IT. It must import the mechanism that
            # writes the boot hook and scripts the guest, and (for the generic one) the spec it reads.
            need_seedboot, need_spec = BOOT_BUILDERS[name]
            mods = set()
            for node in tree.body:
                if isinstance(node, ast.Import):
                    mods.update(a.name for a in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    mods.add(node.module)
            if need_seedboot not in mods:
                problems.append("%s: does not import %s (the boot mechanism)" % (name, need_seedboot))
            if need_spec and need_spec not in mods:
                problems.append("%s: does not import %s (its spec source)" % (name, need_spec))
        else:
            if not imported:
                problems.append("%s: does not import configure_guest from guestcfg" % name)
            if not called:
                problems.append("%s: never calls configure_guest, so its guest is unconfigured" % name)

    if problems:
        for p in problems:
            print("::error::" + p, file=sys.stderr)
        return 1
    print("all %d builders parse and are wired (%d configure-by-chroot, %d configure-by-boot)"
          % (len(BUILDERS) + len(BOOT_BUILDERS), len(BUILDERS), len(BOOT_BUILDERS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
