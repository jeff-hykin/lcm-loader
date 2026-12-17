"""The import hook and the on-disk cache: each LCM type becomes the module <python package>.<Type>, generated once per content."""

from __future__ import annotations

from dataclasses import dataclass
import copyreg
import hashlib
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
from types import ModuleType
import uuid

from . import emitter as _emit
from .parser import LcmParseError, parse

# Bump when the generated code or the cache layout changes, so old cache entries are never reused.
GENERATOR_VERSION = "2"


def default_cache_dir() -> Path:
    """$LCM_LOADER_CACHE_DIR, else the platform's user cache dir plus lcm-loader."""
    if os.environ.get("LCM_LOADER_CACHE_DIR"):
        return Path(os.environ["LCM_LOADER_CACHE_DIR"]).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "lcm-loader"
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "lcm-loader" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "lcm-loader"


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        staged.write_bytes(data)
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_summary(cache_dir: Path, lcm_file: Path) -> dict:
    """What lcm_file defines and its content hash, re-parsed only when its content changed.

    The stat (mtime + size) matching the cached summary is the fast path; otherwise the content hash decides.
    """
    lcm_file = lcm_file.resolve()
    stat = lcm_file.stat()
    summary_path = cache_dir / "files" / f"{_sha256(str(lcm_file).encode())[:32]}.json"
    try:
        summary = json.loads(summary_path.read_bytes())
    except (OSError, ValueError):
        summary = None
    if summary is not None and summary.get("version") != GENERATOR_VERSION:
        summary = None
    if summary is not None and summary["mtime_ns"] == stat.st_mtime_ns and summary["size"] == stat.st_size:
        return summary
    data = lcm_file.read_bytes()
    digest = _sha256(data)
    if summary is None or summary["sha256"] != digest:
        types = parse(data.decode(), str(lcm_file))
        summary = {
            "version": GENERATOR_VERSION,
            "path": str(lcm_file),
            "sha256": digest,
            "types": {t.name: {"package": t.package, "dependencies": t.dependencies()} for t in types},
        }
    # The stat from before the read: an edit during the read leaves it stale, so the next load re-hashes.
    summary.update(mtime_ns=stat.st_mtime_ns, size=stat.st_size)
    _atomic_write(summary_path, json.dumps(summary).encode())
    return summary


@dataclass(frozen=True)
class _Package:
    """An LCM package served as a Python package."""

    lcm_package: str
    module: str
    directory: Path
    style: str
    cache_dir: Path


class _Registry:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.by_lcm_package: dict[str, _Package] = {}
        self.by_module: dict[str, _Package] = {}
        self.generated: set[str] = set()

    def add(self, package: _Package) -> _Package:
        with self.lock:
            known = self.by_lcm_package.get(package.lcm_package) or self.by_module.get(package.module)
            if known is not None:
                if known != package:
                    raise ValueError(f"LCM package {package.lcm_package!r} is already served as {known.module!r} from {known.directory}")
                return known
            self.by_lcm_package[package.lcm_package] = package
            self.by_module[package.module] = package
            return package

    def package_for(self, lcm_package: str, near: _Package) -> _Package:
        """The registered package, else a sibling of near: <near's dir>/../<name> if it exists (else near's dir), served next to near's module."""
        with self.lock:
            if lcm_package in self.by_lcm_package:
                return self.by_lcm_package[lcm_package]
            sibling = near.directory.parent / lcm_package
            directory = sibling if lcm_package and sibling.is_dir() else near.directory
            parent = near.module.rpartition(".")[0]
            module = f"{parent}.{lcm_package}" if parent else lcm_package
            return self.add(_Package(lcm_package, module, directory, near.style, near.cache_dir))


_registry = _Registry()


def _find_type(package: _Package, name: str) -> dict | None:
    """The summary of the .lcm file in package's directory defining package.<name>; <name>.lcm is tried first."""
    candidates = [package.directory / f"{name}.lcm"]
    if not candidates[0].is_file():
        candidates = sorted(package.directory.glob("*.lcm"))
    for lcm_file in candidates:
        summary = file_summary(package.cache_dir, lcm_file)
        found = summary["types"].get(name)
        if found is not None and found["package"] == package.lcm_package:
            return summary
    return None


def _generated_module(package: _Package, name: str) -> Path | None:
    """The cached .py for package.<name>, written first if this content (its file and every dependency's) is new."""
    summary = _find_type(package, name)
    if summary is None:
        return None
    # Every type it reaches, with the file content and Python module of each, keys the cache entry.
    reached: dict[str, list[str]] = {}
    pending = [(package, name, summary)]
    while pending:
        owner, type_name, owner_summary = pending.pop()
        full_name = f"{owner.lcm_package}.{type_name}" if owner.lcm_package else type_name
        if full_name in reached:
            continue
        reached[full_name] = [owner_summary["sha256"], owner.module]
        for dependency in owner_summary["types"][type_name]["dependencies"]:
            dep_package_name, _, dep_name = dependency.rpartition(".")
            dep_package = _registry.package_for(dep_package_name, owner)
            dep_summary = _find_type(dep_package, dep_name)
            if dep_summary is None:
                raise ImportError(f"{full_name} uses {dependency}, which no .lcm file in {dep_package.directory} defines")
            pending.append((dep_package, dep_name, dep_summary))
    key_source = [GENERATOR_VERSION, package.style, package.module, name, sorted(reached.items())]
    key = _sha256(json.dumps(key_source).encode())[:32]
    target = package.cache_dir / "modules" / f"{name}_{key}.py"
    if not target.is_file():
        lcm_file = Path(summary["path"])
        (lcm_type,) = [t for t in parse(lcm_file.read_text(), str(lcm_file)) if t.name == name and t.package == package.lcm_package]
        source = _emit.emit(lcm_type, package.style, lambda lcm_package: _registry.package_for(lcm_package, package).module)
        _atomic_write(target, source.encode())
    return target


class LcmPackageModule(ModuleType):
    """A Python package serving an LCM package: package.Type is the class, imported on first use, as lcm-gen's __init__.py gives."""

    def __getattr__(self, name: str):
        package = _registry.by_module.get(self.__name__)
        missing = AttributeError(f"module {self.__name__!r} has no attribute {name!r}")
        if package is None or name.startswith("__"):
            raise missing
        try:
            found = _find_type(package, name)
        except LcmParseError as error:
            raise missing from error
        if found is None:
            raise missing
        importlib.import_module(f"{self.__name__}.{name}")
        return self.__dict__[name]

    def __setattr__(self, name: str, value) -> None:
        # Importing package.Type binds the submodule here; bind its class instead, as lcm-gen's __init__.py does.
        if isinstance(value, ModuleType) and value.__name__ in _registry.generated and value.__name__ == f"{self.__name__}.{name}":
            value = getattr(value, name)
        super().__setattr__(name, value)

    def __dir__(self) -> list[str]:
        names = set(super().__dir__())
        package = _registry.by_module.get(self.__name__)
        if package is not None:
            for lcm_file in package.directory.glob("*.lcm"):
                try:
                    types = file_summary(package.cache_dir, lcm_file)["types"]
                except LcmParseError:
                    continue
                names.update(t for t, info in types.items() if info["package"] == package.lcm_package)
        return sorted(names)


class _PackageLoader(importlib.abc.Loader):
    def create_module(self, spec):
        return LcmPackageModule(spec.name)

    def exec_module(self, module: ModuleType) -> None:
        module.__path__ = []


def _rebuild(module: str, directory: str, lcm_package: str, style: str, cache_dir: str, name: str):
    """Unpickles an instance in any process: imports (or else registers) its package first, so spawned workers need no setup."""
    if module not in _registry.by_module:
        try:
            importlib.import_module(module)  # a package whose __init__.py registers itself
        except ModuleNotFoundError:
            pass
        if module not in _registry.by_module:
            register(module, directory, package=lcm_package, style=style, cache_dir=cache_dir)
    cls = getattr(importlib.import_module(f"{module}.{name}"), name)
    return cls.__new__(cls)


class _GeneratedLoader(importlib.machinery.SourceFileLoader):
    """Imports a cached generated module, then makes its class pickle through _rebuild."""

    def __init__(self, fullname: str, path: str, package: _Package, name: str) -> None:
        super().__init__(fullname, path)
        self.package, self.type_name = package, name

    def exec_module(self, module: ModuleType) -> None:
        super().exec_module(module)
        cls = getattr(module, self.type_name)
        p = self.package
        where = (p.module, str(p.directory), p.lcm_package, p.style, str(p.cache_dir), self.type_name)
        slots = getattr(cls, "__slots__", ())

        def reduce(instance):
            return _rebuild, where, (None, {slot: getattr(instance, slot) for slot in slots if hasattr(instance, slot)})

        copyreg.pickle(cls, reduce)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname: str, path=None, target=None):
        package = _registry.by_module.get(fullname)
        if package is not None:
            return importlib.util.spec_from_loader(fullname, _PackageLoader(), is_package=True)
        parent, _, name = fullname.rpartition(".")
        package = _registry.by_module.get(parent)
        if package is None or not name.isidentifier():
            return None
        generated = _generated_module(package, name)
        if generated is None:
            return None
        _registry.generated.add(fullname)
        return importlib.util.spec_from_file_location(fullname, generated, loader=_GeneratedLoader(fullname, str(generated), package, name))


_finder = _Finder()


def _install_finder() -> None:
    # First, so a stale generated <Type>.py left next to the .lcm files never shadows them.
    if _finder in sys.meta_path:
        sys.meta_path.remove(_finder)
    sys.meta_path.insert(0, _finder)


def register(module: str, directory: str | os.PathLike, *, package: str | None = None, style: str = "lcm", cache_dir: str | os.PathLike | None = None) -> None:
    """Serve the .lcm files in directory as the Python package `module`: `import <module>.<Type>` then works.

    package is the LCM package they declare (default: the one they all declare, else module's last part).
    Call it from the package's own __init__.py (register(__name__, Path(__file__).parent)) to serve types
    next to it. A package the types reference that isn't registered is looked for at <directory>/../<package>
    (else in directory), served next to `module`.
    """
    if style not in _emit.STYLES:
        raise ValueError(f"style must be one of {_emit.STYLES}, not {style!r}")
    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise NotADirectoryError(directory)
    cache = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    if package is None:
        declared = {
            info["package"] for lcm_file in directory.glob("*.lcm") for info in file_summary(cache, lcm_file)["types"].values()
        }
        package = declared.pop() if len(declared) == 1 else module.rpartition(".")[2]
    _registry.add(_Package(package, module, directory, style, cache))
    _install_finder()
    existing = sys.modules.get(module)
    if existing is not None and type(existing) is ModuleType:
        existing.__class__ = LcmPackageModule


def load(path: str | os.PathLike, name: str | None = None, *, module: str | None = None, style: str = "lcm", cache_dir: str | os.PathLike | None = None) -> type:
    """The class a .lcm file defines: Thing = load("thing.lcm"); Thing.decode(data); Thing().encode().

    A file defining several types needs name= to pick one. Types it uses are loaded too, from its directory
    (or <directory>/../<package> for another package). The class lives in the module <module>.<Type>, module
    defaulting to the LCM package's name (else the directory's); its instances pickle into any process.
    """
    lcm_file = Path(path).resolve()
    cache = Path(cache_dir).expanduser() if cache_dir is not None else default_cache_dir()
    types = file_summary(cache, lcm_file)["types"]
    if not types:
        raise ValueError(f"{lcm_file} defines no types")
    if name is None:
        if len(types) > 1:
            raise ValueError(f"{lcm_file} defines {', '.join(types)}: pick one with load(path, name=...)")
        (name,) = types
    elif name not in types:
        raise ValueError(f"{lcm_file} defines {', '.join(types)}, not {name}")
    lcm_package = types[name]["package"]
    known = _registry.by_lcm_package.get(lcm_package)
    if known is not None and module is None and known.directory == lcm_file.parent:
        module = known.module
    module = module or lcm_package or lcm_file.parent.name
    register(module, lcm_file.parent, package=lcm_package, style=style, cache_dir=cache)
    return getattr(importlib.import_module(f"{module}.{name}"), name)


def unregister(module: str) -> None:
    """Stop serving `module` and forget its modules, so the next import regenerates them (tests use it)."""
    with _registry.lock:
        package = _registry.by_module.pop(module, None)
        if package is not None:
            _registry.by_lcm_package.pop(package.lcm_package, None)
    for name in [n for n in sys.modules if n == module or n.startswith(module + ".")]:
        if name == module and type(sys.modules[name]) is not LcmPackageModule:
            continue
        del sys.modules[name]
        _registry.generated.discard(name)
