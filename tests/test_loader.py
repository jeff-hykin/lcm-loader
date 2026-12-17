"""load(), register() as an import hook, the cache and its change checking, pickling, concurrency."""

import os
from pathlib import Path
import pickle
import shutil
import subprocess
import sys
import textwrap

import pytest

import lcm_loader
from lcm_loader import loader

HERE = Path(__file__).resolve().parent
WORLD_MSGS = HERE / "lcm" / "world_msgs"
ROOT = HERE.parent


def run_python(code, cwd=None, env_extra=None):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(cwd or ROOT)]), **(env_extra or {}))
    result = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], cwd=cwd, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout


def copy_world_msgs(tmp_path):
    target = tmp_path / "world_msgs"
    shutil.copytree(WORLD_MSGS, target)
    return target


def cached_modules():
    return sorted(p.name for p in (lcm_loader.default_cache_dir() / "modules").glob("*.py"))


def test_load_round_trip(tmp_path):
    WorldObservations = lcm_loader.load(copy_world_msgs(tmp_path) / "WorldObservations.lcm")
    import world_msgs

    observations = WorldObservations()
    body = world_msgs.BodyState()
    body.pose = [1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0]
    observations.body_states = [body]
    observations.body_states_length = 1
    decoded = WorldObservations.decode(observations.encode())
    assert decoded.body_states[0].pose == (1.0, 2.0, 3.0, 0.0, 0.0, 0.0, 1.0)
    assert WorldObservations.__module__ == "world_msgs.WorldObservations"
    # package.Type is the class, as lcm-gen's __init__.py makes it, even after importing the submodule.
    import world_msgs.BodyState

    assert isinstance(world_msgs.BodyState, type)
    assert "JointState" in dir(world_msgs)


def test_load_ignores_a_broken_unrelated_file(tmp_path):
    directory = copy_world_msgs(tmp_path)
    (directory / "Broken.lcm").write_text("package world_msgs; struct Broken { int32_t }")
    assert lcm_loader.load(directory / "JointState.lcm")().get_hash()


def test_parse_errors_name_the_file_and_line(tmp_path):
    bad = tmp_path / "bad" / "Bad.lcm"
    bad.parent.mkdir()
    bad.write_text("package bad;\nstruct Bad {\n    int32_t x[n];\n}\n")
    with pytest.raises(lcm_loader.LcmParseError, match=r"Bad.lcm:3: unknown array size 'n'"):
        lcm_loader.load(bad)


def test_missing_dependency_is_an_import_error(tmp_path):
    lonely = tmp_path / "lonely" / "Lonely.lcm"
    lonely.parent.mkdir()
    lonely.write_text("package lonely;\nstruct Lonely { lonely.Gone gone; }\n")
    with pytest.raises(ImportError, match="lonely.Gone"):
        lcm_loader.load(lonely)


def test_cache_hit_does_not_parse(tmp_path):
    directory = copy_world_msgs(tmp_path)
    load = f"import lcm_loader; print(lcm_loader.load({str(directory / 'WorldAction.lcm')!r})().get_hash())"
    first = run_python(load)
    written = cached_modules()
    assert len(written) == 3  # WorldAction, JointCommand, CborKeyValueCommand
    # A second process gets every module from the cache, never calling the parser.
    no_parse = "import lcm_loader.loader as l\ndef boom(*a): raise AssertionError('parsed')\nl.parse = boom\n"
    assert run_python(no_parse + load) == first
    assert cached_modules() == written
    # Touching a file (same content) re-hashes it but still doesn't parse.
    os.utime(directory / "JointCommand.lcm", (1, 1))
    assert run_python(no_parse + load) == first


def test_editing_the_file_regenerates(tmp_path):
    directory = copy_world_msgs(tmp_path)
    load = f"import lcm_loader; t = lcm_loader.load({str(directory / 'JointState.lcm')!r}); print(t.__slots__)"
    assert "effort" in run_python(load)
    before = cached_modules()
    lcm_file = directory / "JointState.lcm"
    lcm_file.write_text(lcm_file.read_text().replace("double effort;", "double effort;\n    double temperature;"))
    assert "temperature" in run_python(load)
    assert len(cached_modules()) == len(before) + 1


def test_editing_a_dependency_regenerates_its_users(tmp_path):
    directory = copy_world_msgs(tmp_path)
    load = f"import lcm_loader; print(lcm_loader.load({str(directory / 'WorldObservations.lcm')!r})._get_packed_fingerprint().hex())"
    before_fingerprint, before = run_python(load), cached_modules()
    body = directory / "BodyState.lcm"
    body.write_text(body.read_text().replace("int64_t entity_id;", "int64_t entity_id;\n    int32_t flags;"))
    assert run_python(load) != before_fingerprint
    after = cached_modules()
    changed = {name.split("_")[0] for name in set(after) - set(before)}
    assert changed == {"BodyState", "WorldObservations"}


def test_concurrent_first_loads(tmp_path):
    directory = copy_world_msgs(tmp_path)
    code = f"import lcm_loader; print(lcm_loader.load({str(directory / 'WorldObservations.lcm')!r})._get_packed_fingerprint().hex())"
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    processes = [subprocess.Popen([sys.executable, "-c", code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(12)]
    results = [p.communicate() for p in processes]
    assert all(p.returncode == 0 for p in processes), [err for _, err in results]
    assert len({out for out, _ in results}) == 1
    assert not list((lcm_loader.default_cache_dir()).rglob("*.tmp"))


def make_package(tmp_path, style):
    """A package like sim2's: robot/messages/world_msgs/__init__.py registers the .lcm files next to it."""
    package = tmp_path / "robot" / "messages" / "world_msgs"
    shutil.copytree(WORLD_MSGS, package)
    for parent in (tmp_path / "robot", tmp_path / "robot" / "messages"):
        (parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text(
        "from pathlib import Path\nimport lcm_loader\n"
        f"lcm_loader.register(__name__, Path(__file__).parent, style={style!r})\n"
    )
    # A stale generated module left next to its .lcm must not shadow it.
    (package / "BodyState.py").write_text("raise AssertionError('stale BodyState.py imported')\n")
    return tmp_path


@pytest.mark.parametrize("style", ["lcm", "dimos"])
def test_register_serves_a_package_and_pickles_across_processes(tmp_path, style):
    root = make_package(tmp_path, style)
    encode = "lcm_encode" if style == "dimos" else "encode"
    out = run_python(
        f"""
        import pickle, sys
        from robot.messages.world_msgs.WorldObservations import WorldObservations
        from robot.messages.world_msgs.BodyState import BodyState
        body = BodyState()
        body.entity_id = 7
        message = WorldObservations()
        message.body_states, message.body_states_length = [body], 1
        assert WorldObservations.__module__ == "robot.messages.world_msgs.WorldObservations"
        sys.stdout.write(pickle.dumps(message).hex() + "\\n---\\n" + message.{encode}().hex())
        """,
        cwd=root,
    )
    pickled, encoded = out.split("\n---\n")
    unpickled = run_python(
        f"""
        import pickle
        message = pickle.loads(bytes.fromhex({pickled!r}))
        print(message.body_states[0].entity_id, message.{encode}().hex())
        """,
        cwd=root,
    )
    assert unpickled.split() == ["7", encoded]


def test_dimos_style_has_typed_keyword_arguments(tmp_path):
    root = make_package(tmp_path, "dimos")
    out = run_python(
        """
        from robot.messages.world_msgs.JointState import JointState
        state = JointState(entity_id=3, position=1.5)
        print(JointState.msg_name, JointState.lcm_decode(state.lcm_encode()).position, state.get_hash() > 0)
        """,
        cwd=root,
    )
    assert out.split() == ["world_msgs.JointState", "1.5", "True"]


def test_tracebacks_show_generated_lines(tmp_path):
    JointState = lcm_loader.load(copy_world_msgs(tmp_path) / "JointState.lcm")
    state = JointState()
    state.position = "not a number"
    import traceback

    try:
        state.encode()
    except Exception:
        text = traceback.format_exc()
    assert 'buf.write(struct.pack(">qddd"' in text


def test_hex_sizes_decode(tmp_path):
    hex_type = lcm_loader.load(HERE / "lcm_extra" / "oddities" / "Hex.lcm")
    message = hex_type()
    message.pair, message.three, message.four = [1.5, 2.5], [1, 2, 3], [True, False, True, True]
    decoded = hex_type.decode(message.encode())
    assert (decoded.pair, decoded.three, decoded.four) == ((1.5, 2.5), (1, 2, 3), [True, False, True, True])


def test_a_package_cannot_be_served_twice(tmp_path):
    lcm_loader.register("first_world_msgs", copy_world_msgs(tmp_path))
    with pytest.raises(ValueError, match="already served"):
        lcm_loader.register("second_world_msgs", WORLD_MSGS)


def test_a_file_with_several_types_needs_a_name():
    with pytest.raises(ValueError, match="defines Sink, Part: pick one"):
        lcm_loader.load(HERE / "lcm" / "kitchen" / "Sink.lcm")
    part = lcm_loader.load(HERE / "lcm" / "kitchen" / "Sink.lcm", name="Part")
    assert part.__name__ == "Part" and part.__module__ == "kitchen.Part"


def test_one_line_load_and_dimos_aliases(tmp_path):
    directory = copy_world_msgs(tmp_path)
    JointState = lcm_loader.load(directory / "JointState.lcm", module="dimos_world_msgs", style="dimos")
    data = JointState(entity_id=4, position=0.5).encode()
    assert data == JointState(entity_id=4, position=0.5).lcm_encode()
    assert JointState.decode(data).position == JointState.lcm_decode(data).position == 0.5


@pytest.mark.parametrize("start_method", ["spawn", "forkserver"])
def test_load_pickles_into_fresh_processes(tmp_path, start_method):
    """A worker that never called load() still unpickles: the pickle says how to load the type."""
    directory = copy_world_msgs(tmp_path)
    (tmp_path / "main.py").write_text(textwrap.dedent(f"""
        import multiprocessing, sys, lcm_loader

        def check(m):
            return (type(m).__module__, m.ts, m.body_states[0].entity_id, m.encode(), "world_msgs" in sys.modules)

        if __name__ == "__main__":
            WorldObservations = lcm_loader.load({str(directory / "WorldObservations.lcm")!r})
            BodyState = lcm_loader.load({str(directory / "BodyState.lcm")!r})
            body = BodyState()
            body.entity_id = 9
            message = WorldObservations()
            message.body_states, message.body_states_length, message.ts = [body], 1, 42
            with multiprocessing.get_context({start_method!r}).Pool(1) as pool:
                assert pool.apply(check, (message,)) == check(message)
            print("ok")
        """))
    run_python("import runpy; runpy.run_path('main.py', run_name='__main__')", cwd=tmp_path)
