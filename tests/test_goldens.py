"""The generated source matches lcm-gen 1.5.3's and dimos's generator's, and the wire bytes and fingerprints match lcm-gen's."""

import importlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

import lcm_loader
import lcm_loader.emitter
import sample

HERE = Path(__file__).resolve().parent
LCM_FILES = sorted((HERE / "lcm").glob("*/*.lcm"))


def import_order_insensitive(source):
    # lcm-gen writes its `import <package>` lines in glib hash-table order; lcm-loader sorts them.
    lines = source.split("\n")
    spots = [i for i, line in enumerate(lines) if line.startswith("import ") and line != "import struct"]
    for i, line in zip(spots, sorted(lines[i] for i in spots)):
        lines[i] = line
    return "\n".join(lines)


def all_types():
    return [(path, t) for path in LCM_FILES for t in lcm_loader.parse(path.read_text(), str(path))]


@pytest.mark.parametrize("path,lcm_type", all_types(), ids=lambda v: getattr(v, "full_name", ""))
def test_matches_lcm_gen_source(path, lcm_type):
    golden = HERE / "goldens" / "lcm" / lcm_type.package / f"{lcm_type.name}.py"
    assert import_order_insensitive(lcm_loader.emit(lcm_type)) == import_order_insensitive(golden.read_text())


DIMOS_GOLDENS = sorted((HERE / "goldens" / "dimos").glob("*/*.py"))


@pytest.mark.parametrize("golden", DIMOS_GOLDENS, ids=lambda p: f"{p.parent.name}.{p.stem}")
def test_matches_dimos_generator_source(golden):
    path = HERE / "lcm" / golden.parent.name / f"{golden.stem}.lcm"
    (lcm_type,) = lcm_loader.parse(path.read_text(), str(path))
    expected = golden.read_text().replace(
        'struct.unpack(">Q", cls._get_packed_fingerprint())', 'struct.unpack(">Q", self._get_packed_fingerprint())'
    )
    expected += lcm_loader.emitter.DIMOS_ALIASES
    # dimos serves each package next to the others (dimos.msgs.<package>), so cross-package imports are relative.
    assert lcm_loader.emit(lcm_type, "dimos", lambda package: f"msgs.{package}") == expected


@pytest.fixture(scope="module")
def lcm_gen_results():
    out = subprocess.run([sys.executable, str(HERE / "lcmgen_side.py")], capture_output=True, check=True, text=True)
    return json.loads(out.stdout)


@pytest.mark.parametrize("style", ["lcm", "dimos"])
def test_wire_compatible_with_lcm_gen(lcm_gen_results, style, tmp_path):
    lcm_dir = tmp_path / "lcm"
    for path in LCM_FILES:
        (lcm_dir / path.parent.name).mkdir(parents=True, exist_ok=True)
        (lcm_dir / path.parent.name / path.name).write_text(path.read_text())
    prefix = f"wire_{style}"
    importlib.import_module("lcm_loader")
    for package_dir in lcm_dir.iterdir():
        lcm_loader.register(f"{prefix}_{package_dir.name}", package_dir, package=package_dir.name, style=style)
    checked = 0
    for full_name, expected in lcm_gen_results.items():
        package, _, name = full_name.rpartition(".")
        cls = getattr(importlib.import_module(f"{prefix}_{package}"), name)
        assert cls._get_packed_fingerprint().hex() == expected["fingerprint"], full_name
        encoded = bytes.fromhex(expected["encoded"])
        if "decoded" not in expected:  # an enum
            assert cls.decode(encoded).value == 10
            continue
        decode = cls.lcm_decode if style == "dimos" else cls.decode
        message = decode(encoded)
        assert sample.plain(message) == expected["decoded"], full_name
        assert (message.lcm_encode() if style == "dimos" else message.encode()) == encoded, full_name
        checked += 1
    assert checked >= 25
