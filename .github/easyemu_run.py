#!/usr/bin/env python3
"""easyemu_run — run an easyvm walkthrough against `easyemu` instead of the easyvm daemon.

    python3 .github/easyemu_run.py <walkthrough.py> --work /work [--easyemu /usr/local/bin/easyemu]

Mirrors the easyvm client's `easyvm-run-async` (load the script, call `run(vm, work)`), but injects
`EasyemuVM` (see .github/easyemu_launch.py) as `vm`, so a walk written against `AsyncEasyVM` runs on
easyemu UNCHANGED: it calls `vm.launch(disk, args=<qemu argv>)`, `vm.agent(...)`, `vm.stop()` etc.

The walks' `budget`/`StepTimeout`/`log_step` come from the installed `easyvm` client (unchanged) -
only the transport (`vm`) is swapped. This file must run where the `easyvm` client package is
importable (the easyvm-client image), plus our .github/ on PYTHONPATH.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import os
import pathlib
import sys
import inspect

# budget/StepTimeout/progress come from the easyvm client so the walks' imports stay identical.
from easyvm.asyncvm import StepTimeout, budget  # noqa: F401  (re-exported for walks)
from easyvm.progress import error, say, step, warn  # noqa: F401

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from easyemu_launch import EasyemuVM  # noqa: E402


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location("walkthrough", path)
    if spec is None or spec.loader is None:
        raise SystemExit("cannot load %s" % path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["walkthrough"] = mod
    spec.loader.exec_module(mod)
    return mod


async def _run(script: pathlib.Path, work: pathlib.Path, daemon: str, easyemu: str) -> int:
    vm = EasyemuVM(daemon, easyemu=easyemu, work=str(work))
    try:
        mod = _load(script)
        run = getattr(mod, "run", None) or getattr(mod, "main", None)
        if run is None:
            raise SystemExit("%s defines neither run() nor main()" % script)
        if not inspect.iscoroutinefunction(run):
            raise SystemExit("%s: run() must be `async def`" % script)
        await run(vm, work)
    except StepTimeout as e:
        error(str(e))
        return 1
    except SystemExit as e:
        if e.code:
            error(str(e))
        return int(e.code or 0)
    except Exception:  # noqa: BLE001
        import traceback
        error(traceback.format_exc())
        return 1
    finally:
        try:
            await vm.stop()
        except Exception:
            pass
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("script")
    ap.add_argument("--work", default=os.environ.get("EASYVM_WORK", "/work"))
    ap.add_argument("--daemon", default=os.environ.get("EASYVM_HTTP", "http://127.0.0.1:18080"))
    ap.add_argument("--easyemu", default=os.environ.get("EASYEMU_BIN", "/usr/local/bin/easyemu"))
    a = ap.parse_args(argv)
    return asyncio.run(_run(pathlib.Path(a.script), pathlib.Path(a.work), a.daemon, a.easyemu))


if __name__ == "__main__":
    sys.exit(main())
