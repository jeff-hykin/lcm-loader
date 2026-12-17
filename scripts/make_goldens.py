"""Writes tests/goldens/: lcm-gen's output for tests/lcm/*/*.lcm, and dimos's generator's for the ones it supports.

Usage: python scripts/make_goldens.py <lcm-gen> <dimos/messages/generate_python.py>
(lcm-gen from `nix build nixpkgs#lcm`; it is the python-wrapped one, its real binary is under lib/python*/site-packages/bin.)
"""

import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

here = Path(__file__).resolve().parent.parent
lcm_files = sorted((here / "tests" / "lcm").glob("*/*.lcm"))
goldens = here / "tests" / "goldens"
shutil.rmtree(goldens, ignore_errors=True)

subprocess.run([sys.argv[1], "--python", "--ppath", goldens / "lcm", *lcm_files], check=True)
for init in (goldens / "lcm").glob("*/__init__.py"):
    init.unlink()

spec = importlib.util.spec_from_file_location("dimos_generate_python", sys.argv[2])
dimos = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dimos)
for lcm_file in lcm_files:
    text = lcm_file.read_text()
    if text.count("struct ") != 1 or "][" in text:
        continue  # dimos's generator takes one struct per file, one array dimension
    struct = dimos.parse(text)
    target = goldens / "dimos" / struct.package / f"{struct.name}.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(dimos.emit(struct) + "\n")
