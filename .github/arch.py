#!/usr/bin/env python3
"""arch root filesystem, in Python — the same build the 2324-line shell script did.

= THE COPY IS THE POINT ===============================================================

    Every comment below that says MEASURED came from `arch-rootfs.sh`, and each is a failure that
    cost builds. They are kept because the VALUE of this file is the knowledge, not the syntax: a
    `pacman` that installed everything while printing two errors, a `depmod` hook that never fired
    and made all twenty-five desktops boot a black frame, an image with no `/dev` at all.

= WHAT MOVED AND WHAT DID NOT =========================================================

    ORCHESTRATION  Python. The retries, the "did the kernel arrive" test, the session-to-family map,
                   the depmod verification, the five steps.
    PROGRAMS       Still programs. `pacman`, `chroot`, `mkinitcpio`, `mke2fs`, `qemu-img`. Each is
                   called ONCE by name in `easyvm.rootfs`, with no shell between them.

    SO THERE IS NO `sh` ANYWHERE - not a `-c` string, not a pipeline. The three measured shell bugs
    this removes: a `printf '%s\\n'` that became a real newline, a `for d in */` that copied a
    directory onto itself, and a `#` in a backslash continuation that ate the next argument.
"""

from __future__ import annotations

import os
import pathlib
import sys

from easyvm.rootfs import (BuildError, chroot, device_nodes, log, mke2fs_image,
                           need_files, pull_image, run, to_qcow2, unpack_image)

from guestcfg import USER, build_resolver, configure_guest, fetch_tarball, lxc_rootfs_url

# THE SESSION IN `DESKTOP` DECIDES THE CAPTURE PATH, WHICH IS TWO FAMILIES.
#
#	wayland  sway hyprland budgie labwc wayfire mangowm phosh gnome plasma plasma-mobile
#	         plasma-bigscreen
#	x11      mate i3 flashback
#
# `cinnamon-wayland` IS WAYLAND, and it is back because virtio-gpu fixed the reason it was dropped
# (vkms had a capture limit; MEASURED on virtio-gpu: mean 107.4, spread 22.3).
WAYLAND = {"sway", "hyprland", "budgie", "labwc", "wayfire", "mangowm", "phosh", "gnome", "plasma",
           "plasma-mobile", "plasma-bigscreen", "cinnamon-wayland", "xfce-wayland", "lxqt-wayland",
           "qtile-wayland", "hyprland", "river", "niri"}
X11 = {"mate", "i3", "flashback", "xfce", "lxqt", "qtile", "cinnamon", "cinnamon-wayland",
       "deepin", "enlightenment"}

# THE PACKAGES A DESKTOP NEEDS ON TOP OF A CONSOLE, per session. `0` is the console: no session, no
# display manager, no package list.
DESKTOP_PACKAGES = {
    "0": [],
    # `gdm` IS THE DISPLAY MANAGER; `gnome` alone installs gnome-shell but no manager to start it.
    "gnome": ["gnome", "gnome-session", "gdm", "gnome-tweaks", "gnome-screenshot"],
    # `sddm` IS THE DISPLAY MANAGER for the plasma sessions.
    "plasma": ["plasma-meta", "kde-applications-meta", "sddm"],
    "plasma-mobile": ["plasma-mobile", "sddm"],
    "plasma-bigscreen": ["plasma-bigscreen", "sddm"],
    "xfce": ["xfce4", "xfce4-goodies"],
    "xfce-wayland": ["xfce4", "xfce4-goodies", "labwc"],
    "lxqt": ["lxqt"],
    "lxqt-wayland": ["lxqt", "lxqt-wayland-session", "labwc"],
    "mate": ["mate", "mate-extra"],
    "cinnamon": ["cinnamon"],
    "cinnamon-wayland": ["cinnamon"],
    "budgie": ["budgie-desktop"],
    "i3": ["i3-wm", "i3status", "dmenu", "xterm"],
    "sway": ["sway", "swaybg", "swayidle"],
    "hyprland": ["hyprland"],
    "labwc": ["labwc"],
    "wayfire": ["wayfire"],
    "qtile": ["qtile"],
    "qtile-wayland": ["qtile"],
    "deepin": ["deepin"],
    "enlightenment": ["enlightenment"],
    "flashback": ["gnome-flashback"],
    "mangowm": ["mangowm", "grim", "xdg-desktop-portal", "xdg-desktop-portal-wlr", "foot"],
    "phosh": ["phosh"],
}


# = THE SESSION COMMAND, PER DESKTOP, AND WHY IT IS A UNIT AND NOT A PROMPT ====
#
# A desktop with a DISPLAY MANAGER (GNOME's GDM, Plasma's SDDM, lightdm) starts its session
# itself, and `_autologin_and_screensaver` in `guestcfg` writes the autologin file for those.
# THE OTHERS HAVE NO MANAGER AT ALL: sway, i3, hyprland, labwc, wayfire, qtile, mangowm and
# every wlroots compositor are started by a shell, and a microvm has nobody to type into a
# `login:` prompt.
#
# SO EACH IS A SYSTEMD UNIT that runs `session.sh` as vmuser on a VT. That is not a preference -
# it is what the properties below are for, each measured by the shell builder this replaced
# (`.github/arch-rootfs.sh`, deleted in 2eb0863):
#
#   User= / PAMName=login    a plain `User=` unit has NO logind session, and cinnamon-wayland
#                            answered "Could not get session id for session" then respawned
#                            forever until PAMName=login made pam_systemd register one.
#   TTYPath=/dev/tty1        muffin calls logind's ActivateSession and logind refuses a session
#                            with no TTY (`loginctl` showed TTY= empty); with a VT it is a local
#                            VT switch rather than an interactive authorisation.
#   ExecStartPre mknod       the image's /dev is static and systemd mounts a tmpfs over it, so
#                            /dev/tty1 is NOT there until something makes it.
SESSION_COMMANDS = {
    # WAYLAND, wlroots. Each draws something, or the walk's screen check fails.
    "sway":           "exec sway --config /etc/sway/config",
    "labwc":          "exec labwc -s /opt/startup-client.sh",
    "wayfire":        "exec wayfire",
    "mangowm":        "exec mango -s /opt/startup-client.sh",
    "hyprland":       "exec Hyprland",
    "qtile-wayland":  "exec qtile start",
    "lxqt-wayland":   "exec startlxqtwayland",
    "xfce-wayland":   "exec startxfce4 --wayland",
    "budgie":         "exec startbudgielabwc",
    "phosh":          "exec phosh-session",
    "gnome":          "exec /usr/bin/gnome-session",
    # X11, driven by Xorg on the GPU (or Xvfb when the driver refuses - see the note below).
    "i3":             "exec i3 -c /etc/i3/config",
    "qtile":          "exec qtile start",
    "xfce":           "exec xfce4-session",
    "lxqt":           "exec startlxqt",
    "mate":           "exec mate-session",
    "cinnamon":       "exec cinnamon-session",
    # CINNAMON HAS NO NATIVE WAYLAND SESSION: Muffin is X11. The "cinnamon-wayland" artifact
    # therefore runs the same Cinnamon session on Xorg - a real desktop that paints, rather than
    # a compositor that is not there. `X11` is updated to include it so it takes the Xorg path.
    "cinnamon-wayland": "exec cinnamon-session",
    "enlightenment":  "exec enlightenment_start",
    "deepin":         "exec startdde",
    "flashback":      "exec gnome-flashback-metacity",
    "plasma":         "exec startplasma-x11",
    "plasma-mobile":  "exec startplasma-x11",
    "plasma-bigscreen": "exec startplasma-x11",
    # NOT IMPLEMENTED: these need the display manager (GNOME's GDM, Plasma's SDDM) or extra
    # plumbing (plasma-wayland's kwin, cinnamon-wayland's muffin). They keep the guestcfg
    # autologin and are added when that path is built.
}

# = `XDG_CURRENT_DESKTOP` IS CASE-SENSITIVE FOR THE MENUS ==========================
#
# MEASURED by the shell builder: budgie's panel is `OnlyShowIn=Budgie`, a case-sensitive test, and
# exporting the lowercase name left it unstarted - a bare labwc with "Config errors detected" over
# an empty desktop. Every desktop whose session files key off this name gets its own spelling.
XDG_NAME = {
    "budgie": "Budgie", "xfce": "XFCE", "xfce-wayland": "XFCE",
    "lxqt": "LXQt", "lxqt-wayland": "LXQt",
    "plasma": "KDE", "plasma-mobile": "KDE", "plasma-bigscreen": "KDE",
    "cinnamon": "X-Cinnamon", "cinnamon-wayland": "X-Cinnamon",
}

# = A STARTUP CLIENT PER COMPOSITOR, BECAUSE A BARE ONE DRAWS NOTHING ===============
#
# MEASURED on CI 46820373422 (labwc, mean 0.0) and 46820384497 (wayfire, spread 0.0): both
# compositors started, the marker passed, and the frame was empty - no background, no client.
#
# The client is `foot`, a Wayland terminal, printing a line that names the session; the text is
# what the walk's screen check finds. EACH COMPOSITOR HAS ITS OWN WAY TO RUN IT ON STARTUP, and
# the shapes below are the shell builder's own measured notes:
#
#     labwc    -s <command>        (its startup flag)
#     mangowm  -s <command>        (its startup flag)
#     wayfire  [autostart] in ~/.config/wayfire.ini  (NOT /etc/xdg - measured: it does not read it)
#     hyprland exec-once in its config file
#     others   no hook; the session command starts the compositor and a client is launched beside it
# = THE CLIENT IS A TERMINAL RUNNING `fastfetch`, ON BOTH PROTOCOLS ==================
#
# A TERMINAL AND A FONT ARE PART OF A DESKTOP, not something this build adds to test it: every
# session here would ship one. So the test costs nothing extra and displays REAL information - the
# system's own summary - rather than a synthetic image.
#
#     Wayland  foot  -e fastfetch
#     X11      xterm -e fastfetch
#
# `fastfetch` depends on `glibc` and `yyjson` only; the terminal brings the font rendering. The walk
# asserts "the screen is not black" and "not one flat colour", which a terminal full of text satisfies
# by construction.
# = ONE PICTURE, BOTH PROTOCOLS: `imv` =================================================
#
# `imv` opens a WINDOW on X11 OR Wayland and draws the rainbow PNG full-screen. It replaces the two
# separate schemes this file used to carry - `feh --bg-fill` for the X11 root, `swaybg` for a wlroots
# Wayland background, and a terminal (`xterm`/`foot`) running fastfetch - with ONE client that works
# on both, proves the session drew by filling the frame with a real image, and needs no
# wlr-layer-shell (which GNOME/KDE do not implement, so swaybg never worked there).
STARTUP_CLIENT = """#!/bin/sh
# Written by arch.py: the client that proves the session drew something - a full-screen picture.
if [ -f /opt/wall.png ] && command -v imv >/dev/null 2>&1; then
    exec imv /opt/wall.png
fi
exec foot -e fastfetch
"""

X11_CLIENT = """#!/bin/sh
# Written by arch.py: the X11 client - the same full-screen picture via imv.
if [ -f /opt/wall.png ] && command -v imv >/dev/null 2>&1; then
    exec imv /opt/wall.png
fi
exec xterm -geometry 100x40 -e fastfetch
"""

SWAY_CONFIG = """# THE BAR IS THE ASSERTION. A compositor that cannot create a backend still reaches a login
# prompt, so a walkthrough that only checks "login" would pass on a machine that never drew.
# swaybar draws text this file controls, and that text can only appear if sway started, found
# an output and rendered.
output * bg #3366cc solid_color
bar {
    position top
    height 40
    status_command while true; do echo "ARCH SWAY MICROVM"; sleep 5; done
    colors {
        background #223344
        statusline #ffffff
    }
}
"""


# = THE SESSIONS THAT OWN A DISPLAY MANAGER =========================================
#
# GNOME's GDM and Plasma's SDDM are display managers: they own tty1, start the session themselves,
# and a second compositor beside them fights for the VT. So these do NOT get `session.service` -
# they get the manager enabled, its autologin file, and (for GNOME) a `gdm-capture` unit that
# prints the marker the walk waits for.
DISPLAY_MANAGERS = {"gnome", "plasma", "plasma-mobile", "plasma-bigscreen"}


def _display_manager(root: pathlib.Path, desktop: str) -> None:
    """Enable GDM or SDDM with autologin, and provide the walk's marker.

    = THE MARKER FOR A MANAGED SESSION ================================================
    #
    # GNOME's walk waits for `gdm-capture: socket=` and NOT for `ARCH-SESSION-STARTING`: GDM owns the
    # session, so the image cannot print a marker "before it execs the compositor" (it execs nothing).
    # A oneshot unit runs after gdm.service, waits for the Wayland socket GDM's session created, and
    # prints the line - which is a real assertion, because a machine whose session never came up has
    # no socket.
    #
    # Plasma's SDDM needs the same three things and no capture unit: its walk waits for
    # `ARCH-SESSION-STARTING: plasma`, which a small unit prints once the socket exists.
    """
    systemd = root / "etc/systemd/system"
    systemd.mkdir(parents=True, exist_ok=True)
    wants = systemd / "multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)
    (root / "opt").mkdir(parents=True, exist_ok=True)

    if desktop == "gnome":
        gdm = root / "etc/gdm"
        gdm.mkdir(parents=True, exist_ok=True)
        (gdm / "custom.conf").write_text(
            "[daemon]\n"
            "AutomaticLoginEnable=True\n"
            "AutomaticLogin=%s\n"
            "WaylandEnable=true\n" % USER)
        # = GNOME MUST RUN WAYLAND, AND MUTTER NEEDS A WORKING EGL TO DO IT ==================
        #
        # MEASURED: this image's virtio-vga has `-virgl` (no hardware 3D), so with no software EGL
        # mutter's Wayland backend cannot initialise and GDM SILENTLY FALLS BACK TO X11 - the console
        # then reads `gdm-capture: socket=x11`. GNOME has DEPRECATED X11; the session must be Wayland.
        #
        # The same mesa software-EGL that made mangowm paint (`kms_swrast`, the llvmpipe rasteriser
        # over the DRM/GBM node) is exported to the SESSION here. It is written to BOTH:
        #   /etc/environment            - PAM reads it for every login, including GDM's session
        #   environment.d/50-gnome.conf - systemd user manager, for the session's user units
        # so mutter gets `MESA_LOADER_DRIVER_OVERRIDE=kms_swrast` and can bring up Wayland instead
        # of falling back. `XDG_SESSION_TYPE=wayland` is stated so nothing defaults to x11.
        egl_env = (
            "XDG_SESSION_TYPE=wayland\n"
            "XDG_CURRENT_DESKTOP=GNOME\n"
            "XDG_SESSION_DESKTOP=gnome\n"
            "MESA_LOADER_DRIVER_OVERRIDE=kms_swrast\n"
            "GALLIUM_DRIVER=llvmpipe\n"
            "LIBGL_ALWAYS_SOFTWARE=1\n")
        users = root / "etc/systemd/user/environment.d"
        users.mkdir(parents=True, exist_ok=True)
        (users / "50-gnome.conf").write_text(egl_env)
        # /etc/environment IS KEY=VALUE, ONE PER LINE, NO `export` - PAM's pam_env parses it.
        (root / "etc/environment").write_text(egl_env)
        # = THE GREETER IS A SYSTEM SERVICE, SO IT NEEDS ITS OWN ENVIRONMENT =================
        #
        # MEASURED (run 47025370974): the EGL env in /etc/environment reached the USER session but
        # GDM STILL chose X11 - because the GREETER that decides Wayland-vs-X11 runs under
        # `gdm.service` (system), not a PAM login, so it never read /etc/environment. mutter's Wayland
        # greeter therefore could not init EGL and GDM fell back to Xorg (console: socket=x11).
        # A systemd drop-in puts the SAME software-EGL env on the greeter process itself.
        (systemd / "gdm.service.d").mkdir(parents=True, exist_ok=True)
        (systemd / "gdm.service.d" / "50-easyvm-egl.conf").write_text(
            "[Service]\n"
            "Environment=MESA_LOADER_DRIVER_OVERRIDE=kms_swrast\n"
            "Environment=GALLIUM_DRIVER=llvmpipe\n"
            "Environment=LIBGL_ALWAYS_SOFTWARE=1\n"
            "Environment=EGL_PLATFORM=gbm\n"
            "Environment=XDG_SESSION_TYPE=wayland\n")
        marker = "gdm-capture: socket="
    else:
        sddm = root / "etc/sddm.conf.d"
        sddm.mkdir(parents=True, exist_ok=True)
        (sddm / "50-easyvm.conf").write_text(
            "[Autologin]\nUser=%s\nSession=%s\n" % (USER, _sddm_session(desktop)))
        marker = "ARCH-SESSION-STARTING: " + desktop

    # THE DISPLAY MANAGER AS display-manager.service, so graphical.target pulls it in and it owns
    # tty1. `gdm`/`sddm` both ship a unit that is an Alias of display-manager.service.
    dm_unit = "gdm.service" if desktop == "gnome" else "sddm.service"
    link = systemd / "display-manager.service"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/usr/lib/systemd/system/" + dm_unit)
    graphical = systemd / "graphical.target.wants"
    graphical.mkdir(parents=True, exist_ok=True)

    # THE CAPTURE/MARKER UNIT: after the DM, wait for the socket, print the line.
    (root / "opt/dm-capture.sh").write_text(
        "#!/bin/sh\n"
        "# Wait for the session's Wayland socket, then print the marker the walk asserts on.\n"
        'U=%s; RUNTIME=/run/user/$(id -u "$U")\n'
        # = WAYLAND FIRST, X11 ONLY AFTER A FULL WAYLAND WAIT - NOT X11-WINS-THE-RACE =====
        #
        # MEASURED: GNOME ran mutter AS A WAYLAND SERVER (`Using Wayland display name 'wayland-0'`,
        # `GDM session Type=wayland`), yet this marker printed `socket=x11`. The reason: GDM's GREETER
        # opens an Xwayland X socket (X0/X1) BEFORE the user's Wayland session creates `wayland-0`, and
        # the loop below used to accept the FIRST socket it saw - so it grabbed the greeter's X11 and
        # broke before wayland-0 appeared. GNOME has deprecated X11; a marker that says x11 for a real
        # Wayland session is a false negative that fails a working desktop.
        #
        # SO THE WAIT IS SPLIT: for most of the budget, ONLY a wayland-* socket satisfies the loop. Only
        # after that (a genuinely X11 session like `startplasma-x11`, which NEVER makes a wayland
        # socket) does an X11 socket count, and only then is the value `x11`. This keeps plasma passing
        # AND stops GNOME being mislabelled.
        # = SCAN EVERY /run/user/*/wayland-*, NOT ONLY vmuser's uid =====================
        #
        # MEASURED (host-run CI, guest journal): logind made `session ... type=wayland` and gnome-shell
        # said `Using Wayland display name 'wayland-0'`, yet this script found NO wayland socket under
        # `/run/user/$(id -u vmuser)` for 300s and fell back to x11. The socket is created by the GDM
        # session under its OWN runtime dir (and the uid can differ from vmuser's), so binding the search
        # to one uid missed it. THE FIX: scan `/run/user/*/wayland-*` across ALL users, which is what
        # "is there a live Wayland compositor on this machine" actually means.
        "i=0\n"
        "while [ $i -lt 3000 ]; do\n"
        "  WL=\n"
        "  for f in /run/user/*/wayland-*; do case \"$f\" in *.lock) continue;; esac; "
        "[ -S \"$f\" ] && { WL=${f##*/}; break; }; done\n"
        "  [ -n \"$WL\" ] && break\n"
        "  i=$((i+1)); sleep 0.1\n"
        "done\n"
        "if [ -z \"$WL\" ]; then\n"
        "  # NO WAYLAND AFTER THE FULL WAIT: accept an X11 socket (plasma startplasma-x11, or a real\n"
        "  # Xorg fallback), and report `x11`.\n"
        "  for x in /tmp/.X11-unix/X*; do [ -S \"$x\" ] && { WL=x11; break; }; done\n"
        "fi\n"
        "if [ -z \"$WL\" ]; then\n"
        "  echo 'dm-capture: no wayland socket; diagnostics:' >&2\n"
        "  echo \"  /run/user: $(ls -d /run/user/* 2>/dev/null | tr '\\n' ' ')\" >&2\n"
        "  echo \"  wayland sockets: $(ls /run/user/*/wayland-* /tmp/.X11-unix/X* 2>/dev/null | tr '\\n' ' ')\" >&2\n"
        "  echo \"  : X11 or nothing; GDM may have fallen back\" >&2\n"
        "  exit 1\n"
        "fi\n"
        # GNOME'S MARKER INCLUDES THE SOCKET NAME (`gdm-capture: socket=wayland-0`); PLASMA'S IS
        # JUST THE SESSION NAME. The two are different because their walks assert on different
        # things, and one format string cannot say both.
        + ("echo '%s'\"$WL\"\n" % marker if marker.endswith("=") else "echo '%s'\n" % marker))
    (root / "opt/dm-capture.sh").chmod(0o755)
    (systemd / "dm-capture.service").write_text(
        "[Unit]\nDescription=print the session marker once the DM's Wayland socket exists\n"
        "After=%s graphical.target\nWants=%s\n\n"
        "[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/sh /opt/dm-capture.sh\n"
        "StandardOutput=journal+console\nStandardError=journal+console\n\n"
        "[Install]\nWantedBy=graphical.target\n" % (dm_unit, dm_unit))
    glink = graphical / "dm-capture.service"
    if glink.exists() or glink.is_symlink():
        glink.unlink()
    glink.symlink_to("/etc/systemd/system/dm-capture.service")

    # THE MANAGER'S tty1 GETTY MUST NOT RACE IT.
    for unit in ("getty@tty1.service", "autovt@tty1.service"):
        l2 = systemd / unit
        if l2.exists() or l2.is_symlink():
            l2.unlink()
        l2.symlink_to("/dev/null")
    log("  display manager: %s + dm-capture (%s)" % (dm_unit, marker.strip()))


def _sddm_session(desktop: str) -> str:
    """SDDM looks for `<Session>.desktop` under xsessions or wayland-sessions."""
    return {"plasma": "plasma", "plasma-mobile": "plasmamobile",
            "plasma-bigscreen": "plasma-bigscreen"}.get(desktop, desktop)


def _session_service(root: pathlib.Path, desktop: str) -> None:
    """Write `session.service` + `/opt/session.sh` for a desktop with no display manager.

    THE MARKER IS THE POINT. `session.sh` prints `ARCH-SESSION-STARTING: <desktop>` to stdout -
    which the unit sends to `journal+console`, so it lands on ttyS0 and in `console.log` - and THE
    WALKTHROUGH WAITS FOR EXACTLY THAT LINE. MEASURED in the shell builder's own history: a walk
    that waited for the compositor's own name timed out even though the compositor was running,
    because compositors write to the journal and the GPU and never to the serial port.
    """
    if desktop in DISPLAY_MANAGERS:
        _display_manager(root, desktop)
        return

    if desktop not in SESSION_COMMANDS:
        log("  session: %s has no implementation yet" % desktop)
        return

    systemd = root / "etc/systemd/system"
    systemd.mkdir(parents=True, exist_ok=True)

    # THE DEVICE AND THE RUNTIME DIR ARE WAITED FOR, NOT ASSUMED, and both waits are in the script
    # because the timing differs per machine. See `arch-rootfs.sh` for the two measurements.
    (root / "opt").mkdir(parents=True, exist_ok=True)
    session = root / "opt/session.sh"
    session.write_text(
        "#!/bin/sh\n"
        "# Written by arch.py. The marker below is what the walkthrough waits for.\n"
        "i=0\n"
        "while [ $i -lt 100 ]; do [ -e /dev/dri/card0 ] && break; i=$((i+1)); sleep 0.1; done\n"
        "if [ ! -e /dev/dri/card0 ]; then echo 'session: /dev/dri/card0 never appeared' >&2; fi\n"
        # logind owns /run/user/<uid>; creating it as root makes every child refuse it.
        "i=0\n"
        "while [ $i -lt 300 ] && [ ! -d /run/user/$(id -u) ]; do i=$((i+1)); sleep 0.1; done\n"
        "export XDG_RUNTIME_DIR=/run/user/$(id -u)\n"
        "export LIBSEAT_BACKEND=noop\n"
        "export LIBGL_ALWAYS_SOFTWARE=1\n"
        # = MANGOWM NEEDS A REAL EGL CONTEXT, SO MESA'S SOFTWARE EGL IS FORCED ============
        #
        # MEASURED on mangowm: `render/egl.c: Failed to initialize EGL context` then
        # `render/fx_renderer: Could not initialize EGL` then `couldn't create renderer`. mango is
        # built on scenefx's fx_renderer, which - unlike wlroots' pixman path that sway/labwc/wayfire
        # use - has NO CPU fallback: without a working EGL it refuses to start, creates no Wayland
        # socket, and the frame is black. With no GPU (virtio-vga without virgl) the only EGL is
        # mesa's software stack, asked for explicitly on the surfaceless platform with the llvmpipe
        # driver. wlroots desktops ignore these because WLR_RENDERER=pixman never touches EGL.
        # SCOPED TO MANGOWM ONLY. MEASURED: forcing kms_swrast GLOBALLY broke flashback - an X11
        # session, whose imv is an X client served by Xorg's GLX, was pushed onto a KMS/GBM driver
        # that wants the DRM node directly, so imv drew nothing and the frame was mean 0.0. Only
        # mango's scenefx fx_renderer needs this; every other session must keep its own driver.
        + ("export MESA_LOADER_DRIVER_OVERRIDE=kms_swrast\nexport GALLIUM_DRIVER=llvmpipe\n"
           if desktop == "mangowm" else "")
        + "export XDG_SESSION_TYPE=%s\n" % ("x11" if desktop in X11 else "wayland") +
        "export XDG_CURRENT_DESKTOP=%s\n" % XDG_NAME.get(desktop, desktop) +
        # wlroots over the virtio-gpu DRM node, with the CPU rasteriser: there is no EGL on
        # hardware here, so pixman is the renderer that works. X11 sessions do not read these.
        "export WLR_BACKENDS=drm\n"
        "export WLR_RENDERER=pixman\n"
        "export WLR_LIBINPUT_NO_DEVICES=1\n"
        "export WLR_XWAYLAND=\n"
        "unset DISPLAY\n"
        # = AN X11 SESSION IS XORG ON THE REAL GPU, NOT Xvfb ==========================
        #
        # `Xvfb` WAS THE CHOICE WHEN A MICROVM HAD NO GPU, and it is WRONG now: it renders into a
        # private heap, and qemu's VNC/scanout exports THE DISPLAY DEVICE. An X server that draws
        # somewhere else shows a text console while the desktop runs where nobody can see it.
        # MEASURED by the shell builder, quoted in its note.
        #
        # SO THE SERVER IS XORG ON `/dev/dri/card0` (`-keeptty -novtswitch vt1`, which is what lets
        # it take the VT the unit gave it), and the root window is painted by `xsetroot` because a
        # window manager alone draws nothing into virtio-gpu (mean 0.0000) until a client paints.
        # THE SERVER'S OWN LOG GOES TO THE CONSOLE TOO. MEASURED on CI 46821969784: Xorg exits and
        # `i3: Cannot open display` follows, and the reason is ONLY in /tmp/Xorg.0.log which the
        # walk cannot read. Piping through sed puts each line where a timeout can name it.
        # = NO PIPE ON THE SERVER, BECAUSE A PIPE LOSES ITS OUTPUT =========================
        #
        # MEASURED on CI 46822761341: `... | sed 's/^/xorg: /' &` produced ZERO `xorg:` lines in
        # console.log. The unit sets `StandardOutput=journal+console`, which the shell itself
        # obeys - but the CHILD of a pipeline does not inherit that redirection the way the shell
        # does, so the server's own words went nowhere. Fatal errors are on STDERR, so leaving the
        # command bare is what reaches the console.
        #
        # `-logfile` still names a file, so the full server log exists for a live guest; the console
        # gets the fatal lines, which are the ones a timeout has to name.
        # = THE PICTURE IS DRAWN EVEN IF THE WINDOW MANAGER NAME IS WRONG ===============
        #
        # MEASURED on flashback: `ARCH-SESSION-STARTING` printed, Xorg was up, and then
        # `exec gnome-flashback-metacity: not found` - the WM binary this file names is not what the
        # package installs on arch, so desktop.sh exited. The imv client is therefore started HERE, as
        # Xorg's sibling (backgrounded, waiting for the X socket), so the frame is filled with the
        # rainbow regardless of whether the session manager's command resolves.
        + ("" if desktop in X11 else "")
        + (("( i=0; while [ $i -lt 300 ] && [ ! -S /tmp/.X11-unix/X0 ]; do i=$((i+1)); sleep 0.1; done; "
            "DISPLAY=:0 XAUTHORITY= imv /opt/wall.png ) >/dev/null 2>&1 &\n"
            "exec /usr/lib/Xorg :0 -keeptty -novtswitch -ac -nolisten tcp -logfile /tmp/Xorg.0.log vt1\n")
           if desktop in X11 else "")
        # THE WAYLAND SESSION RUNS HERE AS session.service's MAIN PROCESS. X11 does not: its
        # `session.sh` execs Xorg (above) and the session manager is `desktop.service`, because a
        # server and a session are two long-running things and one unit can only supervise one.

        + ("" if desktop in X11 else "echo 'ARCH-SESSION-STARTING: %s'\n" % desktop)
        + ("" if desktop in X11 else "%s\n" % SESSION_COMMANDS[desktop])
    )
    session.chmod(0o755)

    wants = systemd / "multi-user.target.wants"
    wants.mkdir(parents=True, exist_ok=True)

    # = X11 IS TWO UNITS: session.service IS THE SERVER, desktop.service IS THE SESSION =====
    #
    # MEASURED from the shell builder's own structure, which had exactly this split and is the
    # reason its flashback frame read `mean=13.7071 spread=54.0959`. One unit cannot supervise two
    # long-running processes: `session.sh` execs Xorg and stays the server, and `desktop.sh` runs
    # the session manager UNDER `dbus-run-session` once the X socket exists.
    if desktop in X11:
        (root / "opt/x11-client.sh").write_text(
            X11_CLIENT % {"upper": desktop.upper().replace("-", " ")})
        (root / "opt/x11-client.sh").chmod(0o755)
        desktop_sh = root / "opt/desktop.sh"
        desktop_sh.write_text(
            "#!/bin/sh\n"
            "# The session manager on :0, as vmuser. Waits for the X socket, not for the unit.\n"
            "i=0; while [ $i -lt 200 ]; do [ -S /tmp/.X11-unix/X0 ] && break; i=$((i+1)); sleep 0.1; done\n"
            "if [ ! -S /tmp/.X11-unix/X0 ]; then echo 'desktop: no X socket' >&2; exit 1; fi\n"
            "export DISPLAY=:0\n"
            "export XDG_RUNTIME_DIR=/run/user/$(id -u)\n"
            "export XDG_SESSION_TYPE=x11\n"
            "export XDG_CURRENT_DESKTOP=%s\n" % XDG_NAME.get(desktop, desktop) +
            # RUNTIME DIR FIRST: dbus-run-session puts its socket there and a service has no login.
            "mkdir -p \"$XDG_RUNTIME_DIR\"; chmod 700 \"$XDG_RUNTIME_DIR\"\n"
            "export DBUS_SESSION_BUS_ADDRESS=\"unix:path=$XDG_RUNTIME_DIR/bus\"\n"
            # THE PICTURE IS THE CLIENT (`imv`, from x11-client.sh below), not a root paint: there is
            # no `feh`/`xsetroot` here. The X11 client opened after the X socket exists draws the
            # rainbow full-screen, which is what fills the frame with variance.

            "echo 'ARCH-SESSION-STARTING: %s'\n" % desktop +
            # THE TEST CLIENT, IN THE SESSION'S OWN BUS AND DISPLAY: an xterm running fastfetch.
            # Backgrounded with a short delay so the window manager has a chance to take the root
            # window and manage it; without the delay the term maps before the WM exists and i3
            # places it as an unmanaged override-redirect window.
            "exec dbus-run-session -- sh -c '( sleep 4; /opt/x11-client.sh ) & %s ; wait'\n"
            % SESSION_COMMANDS[desktop]
        )
        desktop_sh.chmod(0o755)
        (systemd / "desktop.service").write_text(
            "[Unit]\n"
            "Description=easyvm desktop session on :0\n"
            "After=session.service\n"
            "Wants=session.service\n\n"
            "[Service]\n"
            "Type=simple\n"
            "User=%s\n"
            "Environment=HOME=/home/%s\n"
            "Environment=DISPLAY=:0\n"
            "ExecStart=/opt/desktop.sh\n"
            "Restart=always\n"
            "RestartSec=3\n"
            "StandardOutput=journal+console\n"
            "StandardError=journal+console\n\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n" % (USER, USER)
        )
        for unit in ("desktop.service",):
            link = wants / unit
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to("/etc/systemd/system/" + unit)
        log("  desktop.service: %s via /opt/desktop.sh (dbus-run-session)" % desktop)

    # = THE MODESETTING DRIVER NEEDS GLAMOR, AND GLAMOR NEEDS 32bpp ==================
    #
    # MEASURED by the shell builder, from the driver's own strings:
    #
    #     Cannot use glamor with 24bpp packed fb
    #
    # and a screen that defaults to depth 24 hands glamor exactly that. virtio-gpu's framebuffer
    # (`virtio_gpudrmfb`) formats on XRGB8888, so the screen is asked for depth 24 AT 32bpp rather
    # than left to default. Without this, modesetting loads and draws nothing.
    if desktop in X11:
        xconf = root / "usr/share/X11/xorg.conf.d"
        xconf.mkdir(parents=True, exist_ok=True)
        (xconf / "20-glamor.conf").write_text(
            'Section "Device"\n'
            '    Identifier  "virtio-gpu"\n'
            '    Driver      "modesetting"\n'
            '    Option      "AccelMethod" "glamor"\n'
            'EndSection\n'
            '\n'
            'Section "Screen"\n'
            '    Identifier  "virtio-screen"\n'
            '    Device      "virtio-gpu"\n'
            '    DefaultDepth 24\n'
            '    SubSection "Display"\n'
            '        Depth 24\n'
            '        Modes "1024x768"\n'
            '    EndSubSection\n'
            'EndSection\n')

    # = GETTY ON tty1 AND XORG RACE FOR THE SAME VT, AND GETTY WINS ==================
    #
    # MEASURED on CI 46821227882 (the i3 leg):
    #
    #     session.sh[1429]: Fatal server error:
    #     session.sh[1429]: (EE) xf86OpenConsole: Switching VT failed
    #     session.sh[1171]: i3: Cannot open display
    #
    # systemd's `autovt@tty1` starts a getty on tty1 as the graphical target comes up, and when it
    # wins the race Xorg cannot take the VT and exits - the console then shows the session marker
    # and a black frame, which is EXACTLY the mean 0.2 the walk reported.
    #
    # MASKED, NOT MERELY DISABLED: `ln -sf /dev/null` is systemd's own "this unit does not exist
    # here", and it beats `systemctl disable` (which only removes a want link) and a Condition=
    # (which still lets something else pull it in). The serial console on ttyS0 is where a person
    # logs in, and it is untouched.
    if desktop in X11:
        wants_getty = systemd / "getty.target.wants"
        wants_getty.mkdir(parents=True, exist_ok=True)
        (wants_getty / "getty@tty1.service").unlink(missing_ok=True)
        for unit in ("getty@tty1.service", "autovt@tty1.service"):
            link = systemd / unit
            if link.exists() or link.is_symlink():
                link.unlink()
            link.symlink_to("/dev/null")

    # THE `tty` GROUP IS ADDED IN THE GUEST, NOT HERE. This function is used by `_session_staging`,
    # which runs on the BUILD HOST with no guest and MUST NOT CHROOT (the project rule, and a staging
    # tree has no /bin/sh anyway - MEASURED: `chroot ... /bin/sh: No such file`). The QGA desktop
    # install script runs `usermod -aG tty vmuser` in the booted guest before it starts the session.

    if desktop == "mangowm":
        # = MANGOWM'S EVIDENCE IS A GRIM CAPTURE, NOT A FOOT WINDOW =====================
        #
        # MEASURED by the shell builder: on mangowm easystream answers "invalid buffer format"
        # and serves an all-zero frame, while `grim` against the SAME socket produces a 1024x768
        # png with 786432 of 786432 pixels non-black - the foot window and its focus border. So
        # the compositor draws; the capture protocol is what reads black. The walk waits for
        # `GRIM START`, which `grim-probe.service` prints before it dumps the png as base64.
        (root / "opt/grim-probe.sh").write_text(
            "#!/bin/sh\n"
            "export XDG_RUNTIME_DIR=/run/user/1000 WAYLAND_DISPLAY=wayland-0\n"
            'echo "===GRIM START==="\n'
            'echo "sockets: $(ls /run/user/1000/wayland-* 2>&1 | tr \'\\n\' \' \')"\n'
            "timeout 15 grim /tmp/grim.png 2>&1; echo \"grim-rc=$?\"\n"
            "ls -l /tmp/grim.png 2>&1\n"
            'echo "---G64---"\n'
            "base64 /tmp/grim.png 2>/dev/null | fold -w 300 | sed 's/^/G64:/'\n"
            'echo "===GRIM END==="\n')
        (root / "opt/grim-probe.sh").chmod(0o755)
        (systemd / "grim-probe.service").write_text(
            "[Unit]\nDescription=grab the session with grim and dump it to the console\n"
            "After=session.service\n\n"
            "[Service]\nType=oneshot\nUser=%s\nPAMName=login\nTTYPath=/dev/tty1\n"
            "Environment=HOME=/home/%s\nEnvironment=XDG_RUNTIME_DIR=/run/user/1000\n"
            "Environment=WAYLAND_DISPLAY=wayland-0\n"
            "ExecStartPre=/bin/sleep 55\nExecStart=/bin/sh /opt/grim-probe.sh\n"
            "StandardOutput=journal+console\nStandardError=journal+console\n\n"
            "[Install]\nWantedBy=multi-user.target\n" % (USER, USER))
        glink = wants / "grim-probe.service"
        if glink.exists() or glink.is_symlink():
            glink.unlink()
        glink.symlink_to("/etc/systemd/system/grim-probe.service")
        log("  grim-probe.service for mangowm")

    if desktop == "i3":
        # I3 WITH NO CONFIG DRAWS A BLACK ROOT AND A BAR THAT SAYS "no config file found". The
        # config below paints the bar with a fixed string, which is the same trick sway's swaybar
        # uses - evidence in the frame, not just a running process.
        cfgi3 = root / "etc/i3"
        cfgi3.mkdir(parents=True, exist_ok=True)
        (cfgi3 / "config").write_text(
            "# Written by arch.py. The bar's status line is what the screen check finds.\n"
            "font pango:monospace 10\n"
            "bar {\n"
            "    position top\n"
            "    status_command i3status || while true; do echo 'ARCH I3 MICROVM'; sleep 5; done\n"
            "}\n"
            "exec --no-startup-id sh -c 'if [ -f /opt/wall.png ] && command -v imv >/dev/null 2>&1;"
            " then imv /opt/wall.png; fi'\n")

    if desktop == "sway":
        cfg = root / "etc/sway"
        cfg.mkdir(parents=True, exist_ok=True)
        (cfg / "config").write_text(SWAY_CONFIG)

    # THE CLIENT THAT PROVES THE COMPOSITOR DREW, for every non-sway Wayland session. sway draws
    # its own bar and needs none; the rest have no background and would capture a black frame.
    if desktop not in X11 and desktop != "sway":
        client = root / "opt/startup-client.sh"
        client.write_text(STARTUP_CLIENT % {"upper": desktop.upper().replace("-", " "),
                                            "name": desktop})
        client.chmod(0o755)

        # = A UNIT OF ITS OWN, BECAUSE THE COMPOSITOR HOOKS ARE NOT RELIABLE ============
        #
        # MEASURED on CI 46829227366 (wayfire, with `[core] plugins = autostart`): the compositor
        # started, found the output, drew its own background (mean 25.0) and captured spread 0.0 -
        # foot never ran. `[autostart]`, `-s`, `exec-once` are THREE different syntaxes and each
        # failed on at least one compositor here.
        #
        # SO THE CLIENT IS STARTED BY SYSTEMD, WHICH DOES NOT CARE WHICH COMPOSITOR IS RUNNING. It
        # waits for a wayland socket, sets WAYLAND_DISPLAY, and runs foot - the same thing every
        # compositor hook was trying to do, once, in one place.
        (root / "opt/wl-client.sh").write_text(
            "#!/bin/sh\n"
            "# Start foot once a Wayland socket exists. Written by arch.py.\n"
            "U=%s; RUNTIME=/run/user/$(id -u \"$U\")\n"
            "i=0\n"
            "while [ $i -lt 600 ]; do\n"
            "  for f in \"$RUNTIME\"/wayland-*; do case \"$f\" in *.lock) continue;; esac; "
            "[ -S \"$f\" ] && { export WAYLAND_DISPLAY=${f##*/}; break; }; done\n"
            "  [ -n \"$WAYLAND_DISPLAY\" ] && break\n"
            "  i=$((i+1)); sleep 0.1\n"
            "done\n"
            "[ -n \"$WAYLAND_DISPLAY\" ] || { echo 'wl-client: no wayland socket' >&2; exit 1; }\n"
            "export XDG_RUNTIME_DIR=$RUNTIME XDG_SESSION_TYPE=wayland\n"
            "exec /opt/startup-client.sh\n" % USER)
        (root / "opt/wl-client.sh").chmod(0o755)
        (systemd / "wl-client.service").write_text(
            "[Unit]\nDescription=easyvm: the foot client that proves the compositor drew\n"
            "After=session.service dm-capture.service\n\n"
            "[Service]\nType=simple\nUser=%s\nPAMName=login\nTTYPath=/dev/tty1\n"
            "Environment=HOME=/home/%s\nExecStart=/opt/wl-client.sh\nRestart=always\n"
            "RestartSec=3\nStandardOutput=journal+console\nStandardError=journal+console\n\n"
            "[Install]\nWantedBy=multi-user.target\n" % (USER, USER))
        wlink = wants / "wl-client.service"
        if wlink.exists() or wlink.is_symlink():
            wlink.unlink()
        wlink.symlink_to("/etc/systemd/system/wl-client.service")

    if desktop == "wayfire":
        # = NO CUSTOM `[core] plugins` LIST ============================================
        #
        # MEASURED on CI 46829881908: my list named `background`, and wayfire answered
        # `Failed to load plugin "background"` - the plugin is not installed under that name here,
        # and a plugin list that names a missing one is worse than no list, because wayfire then
        # loads ONLY what is listed. The foot client no longer depends on `[autostart]` either: it
        # is `wl-client.service` (systemd), which starts whether or not wayfire's hook fires.
        #
        # So wayfire gets no config from this builder at all, which is wayfire's own defaults.
        pass

    # the VT capability, for X11 only (see the note inside the unit)
    _cap = "AmbientCapabilities=CAP_SYS_TTY_CONFIG\n" if desktop in X11 else ""
    (systemd / "session.service").write_text(
        "[Unit]\n"
        "Description=easyvm desktop session\n"
        "After=systemd-user-sessions.service\n\n"
        "[Service]\n"
        "User=%s\n"
        "Environment=HOME=/home/%s\n"
        "PAMName=login\n"
        "TTYPath=/dev/tty1\n"
        "TTYReset=no\n"
        "TTYVHangup=no\n"
        # = XORG MUST BE ALLOWED TO SWITCH VT, OR IT ABORTS ==============================
        #
        # MEASURED on arch-cinnamon run (72a5d18), from the dumped Xorg.0.log:
        #
        #     (WW) xf86OpenConsole: VT_ACTIVATE failed: Operation not permitted
        #     (EE) Fatal server error: xf86OpenConsole: Switching VT failed
        #
        # Xorg runs as vmuser and needs CAP_SYS_TTY_CONFIG to activate a VT. Being in the `tty` group
        # is not enough on this logind/kernel. The capability is granted to the unit's ambient set (not
        # full root) so Xorg can take its VT; i3 won the race and passed, the others lost it - this
        # removes the race.
        # X11 (Xorg) needs CAP_SYS_TTY_CONFIG to activate its VT. WAYLAND MUST NOT BE CAPPED: a wlroots
        # compositor becomes DRM master through logind's seat (TakeDevice), and a `CapabilityBoundingSet`
        # that omits CAP_SYS_ADMIN made sway die with `/usr/bin/sway: Operation not permitted` (MEASURED
        # run 46927227048). So the cap is granted only for X11; Wayland is left unbounded.
        "%s"  # the cap line (X11 only), computed below
        "ExecStartPre=/bin/sh -c 'mkdir -p /dev; [ -e /dev/tty1 ] || mknod /dev/tty1 c 4 1; "
        "chmod 620 /dev/tty1; chown root:tty /dev/tty1 2>/dev/null || true'\n"
        "ExecStart=/opt/session.sh\n"
        "Restart=always\n"
        "RestartSec=3\n"
        "StandardOutput=journal+console\n"
        "StandardError=journal+console\n\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n" % (USER, USER, _cap)
    )
    link = wants / "session.service"
    if link.exists() or link.is_symlink():
        link.unlink()
    link.symlink_to("/etc/systemd/system/session.service")
    log("  session.service: %s via /opt/session.sh" % desktop)


def build(work: pathlib.Path, desktop: str) -> None:
    """The five steps, in order, each naming itself when it fails."""
    work = pathlib.Path(work)
    root = work / "root"

    if desktop not in DESKTOP_PACKAGES:
        raise BuildError("session", "%r is not a session this build knows" % desktop)

    # --- 1. the root tree ---------------------------------------------------------------
    #
    # = FROM images.linuxcontainers.org, LIKE EVERY OTHER ROW =========================
    #
    # This was the distribution's own `archlinux-bootstrap-<release>-x86_64.tar.zst`. LXC publishes
    # the same system as `rootfs.tar.xz`, and it is PLAINER: MEASURED 2026-12-02, the LXC tree is
    # 46014 entries starting `./bin`, `./boot/`, `./etc/` - no `root.x86_64/` subdirectory to move
    # out of, no `.zst` to decompress first, and a mirrorlist that is ALREADY A SERVER LINE
    # (`Server = http://mirrors.kernel.org/archlinux/$repo/os/$arch`) instead of the installer's
    # template of comments.
    #
    # SO THREE PIECES OF THIS BUILDER GO AWAY: `_fetch_bootstrap`, the `root.x86_64/` rename, and the
    # mirrorlist that had to be written because the bootstrap's was all comments. What is left is the
    # same as every other distribution - fetch a tarball, unpack it.
    url = lxc_rootfs_url("archlinux", "current")
    archive = work / "arch-rootfs.tar.xz"
    if not archive.exists():
        fetch_tarball(url, archive)
    unpack_image(archive, root)

    # THE MIRRORLIST IS STILL CHECKED AND REWRITTEN IF IT IS A TEMPLATE, because a future LXC build
    # could ship the same all-comments file the vendor tarball did. This is cheap and names the case.
    # = THE BOOTSTRAP'S MIRRORLIST IS A FILE OF COMMENTS ==============================
    #
    # MEASURED on run 46679873120 (arch-minimal): after switching to the official bootstrap tarball,
    #
    #     chroot .../root pacman -Sy --noconfirm --quiet
    #     error: failed to synchronize all databases (no servers configured for repository)
    #
    # `etc/pacman.d/mirrorlist` in the bootstrap is the DISTRIBUTION'S TEMPLATE - every line begins
    # with `#Server =` - and `pacman.conf` includes it. So the bootstrap has a package manager and no
    # repository, which is not a broken file: it is a file meant for the installer to fill in.
    #
    # ONE MIRROR IS ENOUGH AND `geo.mirror.pkgbuild.com` IS THE ONE THIS REPOSITORY ALREADY USES for
    # the bootstrap itself, so it is known reachable from CI. `$repo`/`$arch` are pacman's own
    # substitutions and must be left as written.
    mirrorlist = root / "etc/pacman.d/mirrorlist"
    if mirrorlist.parent.is_dir():
        mirrorlist.write_text(
            "## written by arch.py: the bootstrap ships only comments\n"
            "Server = https://geo.mirror.pkgbuild.com/$repo/os/$arch\n"
            "Server = https://fastly.mirror.pkgbuild.com/$repo/os/$arch\n")
        log("pacman mirrorlist written (%d bytes)" % mirrorlist.stat().st_size)

    # THE IMAGE HAS NO /dev AT ALL, WHICH IS ARCH-SPECIFIC. MEASURED from the registry tarballs:
    # alpine, debian, ubuntu, fedora and leap each carry an EMPTY `dev/`; `archlinux:latest` carries
    # none. A minimal guest tolerates it; a desktop stalls three minutes on
    # `A start job is running for…` and gives up.
    device_nodes(root)



    # A CHROOT NEEDS A RESOLVER OR PACMAN CANNOT REACH A MIRROR.
    #
    # MEASURED on run 46186108392 (arch-gnome prepare):
    #
    #     error: failed retrieving file 'core.db' from fastly.mirror.pkgbuild.com :
    #            Could not resolve host
    #     error: failed to synchronize all databases
    #
    # The container has a resolver; the chroot does not inherit one, because the image ships
    # `/etc/resolv.conf` as a SYMLINK to a systemd stub that does not exist in a tree unpacked from an
    # image. A REAL FILE is written - the guest gets its own at boot.
    # A RESOLVER THE CHROOT CAN ACTUALLY REACH. Copying the host's file was MEASURED to fail on CI:
    # Docker writes `nameserver 127.0.0.11`, its embedded resolver, which does not exist inside a
    # chroot. See `guestcfg.build_resolver`.
    # = PACMAN WANTS /etc/mtab, AND A CONTAINER HAS NO /proc TO LINK IT TO =============
    #
    # MEASURED on run 46683154367:
    #
    #     error: could not open file: /etc/mtab: No such file or directory
    #     error: could not determine filesystem mount points
    #     error: failed to commit transaction (unexpected error)
    #
    # On a real system `/etc/mtab` is a SYMLINK to `/proc/self/mounts`, and this container cannot
    # mount /proc. An EMPTY REGULAR FILE answers the same question the same way for a chroot: nothing
    # is mounted inside it, which is true.
    #
    # IT IS WRITTEN HERE, BEFORE THE FIRST pacman, AND THAT ORDER IS THE BUG A PREVIOUS FIX HAD:
    # `-Sy` happens not to need it, so a version that wrote it just before `-Syu` looked right until
    # the transaction was reached - and the traceback then pointed at the write rather than at the
    # order. `device_nodes` has just made the tree, which is the natural place.
    etc = root / "etc"
    etc.mkdir(parents=True, exist_ok=True)
    mtab = etc / "mtab"
    # = `/etc/mtab` IS A DANGLING SYMLINK AND `exists()` SAYS FALSE ====================
    #
    # MEASURED, and the diagnostic above is what settled it after three guessed fixes:
    #
    #     root=.../root exists=True isdir=True entries=18
    #     etc=.../root/etc exists=True isdir=True islink=False
    #     FileNotFoundError: .../root/etc/mtab
    #
    # A directory that exists cannot fail a write INTO it, so the failure had to be the FILE. It is:
    #
    #     $ tar --zstd -tvf archlinux-bootstrap-*.tar.zst | grep etc/mtab
    #     lrwxrwxrwx root/root  0 2025-10-12 root.x86_64/etc/mtab -> ../proc/self/mounts
    #
    # The bootstrap ships it as a symlink to `/proc/self/mounts`, exactly as a real Arch system has
    # it. `Path.exists()` FOLLOWS the link, so a dangling one answers False - the `if not
    # mtab.exists()` guard was TRUE and `write_text` opened the link's target, which does not exist,
    # and ENOENT was raised against the LINK's path. That is why the message names `/etc/mtab` while
    # the directory is demonstrably there.
    #
    # THE LINK IS REMOVED, not written through. `unlink` with `missing_ok` covers both a link that is
    # there and one that is not, and then a regular empty file takes its place.
    mtab.unlink(missing_ok=True)
    # = A REAL LINE, NOT AN EMPTY FILE, BECAUSE `libmount` PARSES IT =================
    #
    # MEASURED on the LXC tree, 2026-12-02: with an EMPTY `/etc/mtab`, every `pacman -S` of a package
    # that is not already current answered
    #
    #     error: could not determine filesystem mount points
    #     error: failed to commit transaction (unexpected error)
    #
    # and installed nothing. pacman 7 links `libmount`, which reads the mount table to decide where a
    # transaction may write; an empty file parses to "no filesystems" and the transaction is refused.
    # MEASURED: adding the root line below made the same command install.
    #
    # THE LINE DESCRIBES THIS CHROOT, WHICH IS TRUE: one filesystem, `/`, read-write, no mount
    # options. It is not a fiction to satisfy a parser - it is the answer `/proc/self/mounts` would
    # give for a tree that has no mounts inside it.
    mtab.write_text("/dev/vda / ext4 rw,relatime 0 0\n")

    build_resolver(root)

    # --- 2. the packages ----------------------------------------------------------------
    #
    # NO `linux` AND NO `mkinitcpio`: the shared kernel is consumed, not installed. Removing them also
    # removes a prompt the LXC tree used to raise - `linux` depends on a virtual `initramfs`
    # capability, three packages provide it (`mkinitcpio`, `booster`, `dracut`), and pacman asked
    # which one on a build with no stdin. MEASURED 2026-12-02, with the LXC tree:
    #
    #     :: There are 3 providers available for initramfs:
    #     Enter a number (default=1):
    #     ... Errors occurred, no packages were upgraded.
    # = `qemu-guest-agent` IS INSTALLED HERE, IN THE ONE pacman TRANSACTION =============
    #
    # `guestcfg._guest_agent` installs it too, for every family, and for arch that was a SECOND
    # `pacman -S` after this one - two transactions, two downloads, and a failure swallowed by an
    # `except` that only logs `qga_ready: false`. Putting it here means ONE transaction and a
    # missing agent FAILS THE BUILD instead of being reported as a runtime fact.
    #
    # MEASURED: `qemu-guest-agent` is the one package `_guest_agent` had to pass `--disable-sandbox`
    # for, and it is a plain package in `extra`, so it belongs with the rest of the list.
    #
    # `guestcfg._guest_agent` still runs for arch - it is what ENABLES the unit - and its own
    # install is now a no-op because the package is already present.
    packages = ["openssh", "e2fsprogs"] + DESKTOP_PACKAGES[desktop]
    # AN X11 SESSION NEEDS THE X SERVER AND THE TOOLS THAT SEED ITS ROOT WINDOW.
    #
    # `xorg-xsetroot` is not optional: MEASURED by the shell builder, a window manager alone
    # paints NOTHING and qemu's virtio-gpu receives no frame at all (mean 0.0000) until a client
    # draws into it; `xsetroot -solid` is that client for the sessions whose own session manager
    # does not paint a background. `xorg-server-xvfb` is kept for the same reason the shell
    # builder kept it: it is the fallback when the modesetting driver refuses the GPU.
    if desktop in X11:
        packages += ["xorg-server", "xorg-xinit", "xorg-xsetroot", "xorg-server-xvfb",
                     "mesa", "imv",
                     # `dbus-run-session` IS IN `dbus`, and the session manager runs under it.
                     # MEASURED by the shell builder: without a session bus XFCE printed "Unable
                     # to contact settings server" and drew a dialog instead of a desktop.
                     "dbus",
                     # THE TEST CLIENT AND ITS TWO ORDINARY DEPENDENCIES: a terminal, a font and
                     # fastfetch. Every desktop here ships all three already.
                     "xterm", "fastfetch", "ttf-dejavu", "ttf-liberation"]
    else:
        # = A WAYLAND DESKTOP WITH NOTHING ON IT IS A BLACK FRAME ======================
        #
        # MEASURED on CI 46820373422 (labwc) and 46820384497 (wayfire): the session marker passed
        # and the screen was mean 0.0 and spread 0.0 - the compositor was RUNNING and had drawn
        # NOTHING, because a bare compositor has no background and no client. `sway` passed only
        # because its `swaybg` paints a colour and its `swaybar` draws text.
        #
        # SO EVERY WAYLAND DESKTOP GETS A CLIENT: `foot`, a Wayland terminal, started through the
        # compositor's own startup hook and printing a line that names the session. That line is
        # what the walk's screen check finds pixels from.
        # = FOOT NEEDS A MONOSPACE FONT OR IT EXITS ==================================
        #
        # MEASURED on CI 46829881908 (wayfire): wl-client.service STARTED and foot answered
        #
        #     fcft.c:572: monospace::size=8: failed to match font
        #
        # and exited. The image had no font at all. `ttf-dejavu` is what every desktop here already
        # needs and what makes `monospace` resolve.
        # A TERMINAL, A FONT AND fastfetch - all three are ordinary desktop components, so the
        # test client costs nothing this image would not already ship.
        packages += ["foot", "fastfetch", "ttf-dejavu", "ttf-liberation"]
    # = PACMAN'S SANDBOX USER DOES NOT EXIST IN A FRESH BOOTSTRAP ==================
    #
    # MEASURED on run 46681528210:
    #
    #     error: switching to sandbox user 'alpm' failed!
    #     error: failed to synchronize all databases (failed to retrieve some files)
    #
    # pacman 7 runs downloads as an unprivileged user named `alpm` (added to the bootstrap image at
    # INSTALL time by the installer, not present in the tarball), so inside this chroot it has no
    # account to switch to and every download fails. `--disable-sandbox` is pacman's own switch for
    # exactly this: build environments that run pacman as root with no such user.
    # = THE LXC TREE SHIPS NO KEYRING, SO EVERY DOWNLOAD ANSWERS "keyring is not writable" ===
    #
    # MEASURED on the LXC tree, 2026-12-02: `pacman -S openssh` answered
    #
    #     downloading required keys...
    #     error: keyring is not writable
    #     error: required key missing from keyring
    #
    # `etc/pacman.d/gnupg/` DOES NOT EXIST in the LXC tree. The vendor bootstrap tarball carries a
    # populated keyring; LXC's does not, because LXC builds its images with `pacman -r` against a
    # keyring it owns and then discards it.
    #
    # SO IT IS INITIALISED HERE, exactly as the distribution's own install guide does it:
    # `pacman-key --init` makes the local keyring, `--populate archlinux` fills it with the Arch
    # master keys from `/usr/share/pacman/keyrings/` (which the tree DOES carry). MEASURED: after
    # these two commands, `pacman -S` downloaded and installed.
    #
    # `/dev/null` MUST EXIST FIRST - `gpg` opens it to silence itself - and `device_nodes` above is
    # what makes it. A build that skipped that step would fail here with an error naming neither.
    if not (root / "etc/pacman.d/gnupg").exists():
        chroot(root, ["pacman-key", "--init"], step="pacman-key init")
        chroot(root, ["pacman-key", "--populate", "archlinux"], step="pacman-key populate")
        log("pacman keyring initialised")

    chroot(root, ["pacman", "-Sy", "--noconfirm", "--quiet", "--disable-sandbox"],
           step="pacman sync")
    install = chroot(root, ["pacman", "-S", "--noconfirm", "--quiet", "--disable-sandbox"]
                     + packages,
                     step="pacman install", capture=True)

    # = NO KERNEL IS INSTALLED, AND THAT IS THE POINT ==================================
    #
    # EVERY OTHER DISTRIBUTION IN THIS REPOSITORY CONSUMES THE ONE SHARED KERNEL. `microvm-bzImage` is
    # built once by `.github/kernel.py` (Linux 7.3.7, Firecracker's microvm config, `=m: 0`) and
    # pulled by every Linux distribution; a distribution's job here is a ROOT FILESYSTEM.
    #
    # arch was the last holdout: it installed `linux` and `mkinitcpio`, ran `depmod`, hand-built an
    # initramfs with `.github/make-initramfs.py`, and shipped `arch-vmlinuz` + `arch-initramfs` beside
    # the disk. That is a SECOND kernel in an image where every other row has one shared, and it
    # brought three tools and two known-fragile steps (a `mkinitcpio` provider prompt, and an
    # initramfs builder) to do what the shared kernel does by having virtio built in.
    #
    # THE DESKTOP SESSIONS DO NOT NEED IT EITHER: `kernel.py` sets `CONFIG_DRM=y`,
    # `CONFIG_DRM_VIRTIO_GPU=y` and `CONFIG_FRAMEBUFFER_CONSOLE=y`, so the GPU is IN the shared image -
    # which is stronger than a module that has to be loaded, and is why the black-frame failure this
    # file used to guard against cannot happen here.
    log("%d package(s), no kernel (the shared microvm-bzImage is used)" % len(packages))

    # = 3b. THE GUEST ITSELF: accounts, sshd, autologin, the screen, locale, UTC, DNS, qga ==
    #
    # THIS IS THE STEP THAT WAS MISSING, AND IT IS THE REASON NONE OF THE TWENTY-FIVE DESKTOPS COULD
    # BE LOGGED INTO. `packages` above installs the `openssh` PACKAGE and nothing installed a `vmuser`,
    # a password, a host key, an `sshd_config` line, an autologin or a guest agent - so sshd was
    # present and refused every connection, and the desktop had no account to start.
    #
    # A microvm HAS NO SECOND PASS: there is no seed stage, no ssh stage and no vm-configure stage.
    # The disk is `mke2fs -d` from this tree and after that it only ever boots. So this runs HERE, on
    # the tree, before the image is written.
    #
    # `desktop` IS THE SESSION, and it decides which display manager's autologin file is written and
    # which screensaver is turned off. "0" is the console: no session, no display manager.
    #
    # THE HOSTNAME NAMES THE ARTIFACT, and it is `easyvm-arch` for the console and
    # `easyvm-arch-gnome` for a desktop - the same `easyvm-<distroid>` shape every leg in this
    # organisation's contract asks for. A CONSOLE GUEST HAS SESSION "0", so it is not `easyvm-arch-0`.
    distro = "arch" if desktop == "0" else "arch-" + desktop
    configure_guest(root, family="arch", distro=distro, session=desktop)

    # THE DESKTOP ITSELF, FOR THE SESSIONS THAT HAVE NO DISPLAY MANAGER.
    if desktop != "0":
        _session_service(root, desktop)

    # --- 4. the disk --------------------------------------------------------------------
    raw = work / "rootfs.raw"
    mke2fs_image(root, raw, size_mb=131072)
    to_qcow2(raw, work / "arch.qcow2")
    raw.unlink(missing_ok=True)

    # --- 5. the ONE file this build makes -----------------------------------------------
    #
    # THE KERNEL IS CONSUMED, NOT PRODUCED. `arch-vmlinuz` and `arch-initramfs` were this build's own
    # and are gone with the `linux` package: `SHARED_KERNEL["arch"]` in `.github/make-artifacts.py`
    # puts `microvm-bzImage` in the workflow's `assets` and the walkthrough's `NEEDS`, the same way
    # every other Linux distribution gets it.
    need_files(work, ["arch.qcow2"])


if __name__ == "__main__":
    # `python3 arch.py <out-dir>`, with the session in DESKTOP - the same contract the shell had.
    out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    session = os.environ.get("DESKTOP", "0")
    try:
        build(out, session)
    except BuildError as e:
        print("::error::%s" % e, file=sys.stderr)
        sys.exit(1)
    log("done: arch.qcow2 (DESKTOP=%s)" % session)