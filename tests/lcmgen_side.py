"""Run as a subprocess: imports lcm-gen's own output (tests/goldens/lcm) and prints, per type, its fingerprint and a filled message's encoding."""

import importlib
import json
from pathlib import Path
import shutil
import sys
import tempfile

import sample

goldens = Path(__file__).resolve().parent / "goldens" / "lcm"
root = Path(tempfile.mkdtemp())
for package_dir in goldens.iterdir():
    shutil.copytree(package_dir, root / package_dir.name)
    # lcm-gen's __init__.py, which the goldens leave out.
    names = sorted(p.stem for p in package_dir.glob("*.py"))
    (root / package_dir.name / "__init__.py").write_text("".join(f"from .{n} import {n} as {n}\n" for n in names))
sys.path.insert(0, str(root))


def resolve(full_name):
    package, _, name = full_name.rpartition(".")
    return getattr(importlib.import_module(package), name)


out = {}
for package_dir in sorted(goldens.iterdir()):
    for module in sorted(package_dir.glob("*.py")):
        cls = resolve(f"{package_dir.name}.{module.stem}")
        if not hasattr(cls, "__typenames__"):
            out[f"{package_dir.name}.{module.stem}"] = {"fingerprint": cls._get_packed_fingerprint().hex(), "encoded": cls(10).encode().hex()}
            continue
        message = sample.fill(cls, resolve)
        encoded = message.encode()
        out[f"{package_dir.name}.{module.stem}"] = {
            "fingerprint": cls._get_packed_fingerprint().hex(),
            "encoded": encoded.hex(),
            "decoded": sample.plain(cls.decode(encoded)),
        }
shutil.rmtree(root)
print(json.dumps(out))
