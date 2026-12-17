# lcm-loader

Use LCM types straight from their `.lcm` files, without running `lcm-gen`.
Pure Python, no dependencies, Python 3.10+.

```
pip install lcm-loader
```

The classes are the same ones `lcm-gen --python` (1.5) writes, so the wire bytes and
fingerprints match, and they talk to C, C++, Rust and Python LCM peers.
The generated code is cached on disk and regenerated when a `.lcm` file, or one it uses, changes.

## One file

```python
import lcm_loader

types = lcm_loader.load("messages/world_msgs/JointState.lcm")
state = types.JointState()
state.position = 1.5
data = state.encode()
types.JointState.decode(data).position  # 1.5
```

Types it uses are found in the same directory, or for another package, in `../<package>/`.
The classes live in the module `<package>.<Type>` (here `world_msgs.JointState`),
so `import world_msgs` works afterwards and pickling works.

## A directory, as a package

Put this in the `__init__.py` next to the `.lcm` files:

```python
from pathlib import Path
import lcm_loader

lcm_loader.register(__name__, Path(__file__).parent)
```

Then `from my_app.messages.world_msgs.JointState import JointState` imports the class,
generated from `JointState.lcm`. Imports go through lcm-loader first, so an old generated
`JointState.py` next to the `.lcm` is ignored. Any process that imports the package can unpickle its messages.

`register(module, directory)` also works from anywhere else, for a package name that doesn't exist yet.

## Options

- `style="dimos"` (for `load` and `register`) writes the classes the way dimos's generator does:
  keyword arguments in `__init__`, type annotations, `msg_name`, and `lcm_encode`/`lcm_decode`
  in place of `encode`/`decode`. The wire format is the same.
- `cache_dir=...`, or the `LCM_LOADER_CACHE_DIR` environment variable, picks the cache directory.
  The default is `~/.cache/lcm-loader` (`~/Library/Caches/lcm-loader` on macOS). Deleting it is always safe.
- `lcm_loader.parse(text)` and `lcm_loader.emit(type)` give the parsed types and the generated source.

## How caching works

Each `.lcm` file's summary (what it defines, its content hash) is cached, keyed by its path.
A load checks each file's mtime and size; if they changed it hashes the content, and only re-parses
when the content changed. A generated module is named by a hash of its file, every file it reaches,
its module name and the generator version, so an edit to a dependency regenerates its users too.
Writes are atomic, so processes can share the cache.

## Differences from lcm-gen

- `import` lines are sorted (lcm-gen orders them by a hash table).
- An array size written in hex (`double x[0x2]`) works; lcm-gen writes it into a `struct` format, which fails.
- A struct with no `package` is imported with `from <module>.<Type> import <Type>`.
