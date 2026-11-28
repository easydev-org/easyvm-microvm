#!/usr/bin/env python3
"""reading-example — what a `read:` and a `check:` look like, with no machine at all.

= WHAT THIS FILE IS, AND WHY IT IS A SCRIPT RATHER THAN A LEG ==========================

    `reading-example.walk` demonstrated the vocabulary's two reading verbs against a frame from a
    previous step. It has NO `needs:`, NO `disk:` and NO `boot:` - it is a paragraph of documentation
    that happened to be written in the walkthrough language, and nothing in this repository has ever
    executed it.

    SO IT IS TRANSLATED AS A FUNCTION, NOT AS A LEG. A script that booted a machine to demonstrate
    two lines of API would be a machine started for nothing; what it teaches is that a capture and
    two questions about it are three lines of Python.

= HOW THE TWO QUESTIONS ARE ASKED NOW ================================================

    THE WALK                                   THIS FILE
    ----                                       ---------
    step "see the screen as page"              frame = await vm.screenshot()
      read / name page

    step "the middle says install"             assert frame.says(["install"], MIDDLE)
      check / mode text / rect middle
      words [[install]]

    step "the bottom band is a toolbar"        assert 0 <= frame.mean_brightness(BOTTOM) <= 255
      check / mode mean_between / range [0,255]
      rect "bottom 4.5%"

    THE NAMED REGIONS ARE THE POINT OF THE TRANSLATION. `rect middle` and `rect "bottom 4.5%"` were
    the language's own rectangle vocabulary; there is no Python equivalent, so they become two
    computed tuples with a comment saying which fraction of the screen each is. That is the whole
    argument for this migration in one file: a rectangle a reader can see, instead of a word a reader
    has to look up.
"""

from __future__ import annotations

import asyncio

# THE TWO REGIONS THE WALK NAMED, AS FRACTIONS OF A 1920x1080 SCREEN. The walkthrough language
# resolved `middle` and `bottom 4.5%` itself; here they are arithmetic a reader can check.
SCREEN = (1920, 1080)


def middle_of(width: int, height: int) -> tuple[int, int, int, int]:
    """`rect middle` - the central third, which is where a page's own heading sits."""
    return (width // 3, height // 3, width * 2 // 3, height * 2 // 3)


def bottom_band(width: int, height: int, fraction: float = 0.045) -> tuple[int, int, int, int]:
    """`rect \"bottom 4.5%\"` - the bottom strip, which is where a toolbar sits."""
    top = int(height * (1.0 - fraction))
    return (0, top, width, height)


async def demonstrate(vm, width: int = 1920, height: int = 1080) -> None:
    """ONE capture, TWO questions about it - what the walk's three steps meant.

    THIS IS NOT CALLED BY ANY WORKFLOW. It is the file a person reads when they want to know how a
    `check:` became an `assert`, and calling it against any live machine prints what it found.
    """
    frame = await vm.screenshot()

    middle = middle_of(width, height)
    says = await asyncio.to_thread(frame.says, ["install"], middle)
    print("  middle %r says 'install': %s" % (middle, says))
    print("    text: %r" % (await asyncio.to_thread(frame.text_in, middle))[:120])

    band = bottom_band(width, height)
    mean = await asyncio.to_thread(frame.mean_brightness, band)
    print("  bottom band %r mean brightness: %.1f (the walk asserted 0..255)" % (band, mean))

    # THE WALK'S ASSERTIONS, IN THE SAME ORDER, SO A READER CAN COMPARE.
    assert says, "the middle of the screen does not say 'install'"
    assert 0 <= mean <= 255, "mean brightness %.1f is outside [0, 255]" % mean


# THERE IS NO `run(vm, work)`: this file is not a leg, and a runner that called one would boot a
# machine for it. `demonstrate` is the function, and a person calls it against a machine they own.
if __name__ == "__main__":
    print(__doc__)
    print("middle of 1920x1080:", middle_of(*SCREEN))
    print("bottom 4.5%% of 1920x1080:", bottom_band(*SCREEN))