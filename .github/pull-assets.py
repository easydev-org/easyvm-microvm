import asyncio, os, pathlib
from easyvm.assets import pull_many
from easyvm.oci import Registry
reg = Registry("ghcr.io", os.environ["EASYVM_ASSETS_REPOSITORY"], token=os.environ["GITHUB_TOKEN"])
wanted = {"arch.raw.zst": "rootfs-arch-gnome-disk", "microvm-bzImage": "microvm-bzImage"}
asyncio.run(pull_many(reg, wanted, pathlib.Path("/work")))
print("assets pulled")
