"""Turn extensions on and off in the user's ``config.json`` (``rio ext enable|disable``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

from rio._util import config_dir, ensure_private_dir, write_private_bytes
from rio.extensions.runtime import ExtensionRuntime, _resolve_ext_entry
from rio.extensions.types import ExtensionError

if TYPE_CHECKING:
    from temporal_typing import Ensures, Model
else:
    try:
        from temporal_typing import Ensures, Model
    except ImportError:

        class _ContractStub:
            def __init__(self, *_args: Any, **_kwargs: Any) -> None:
                pass

        Ensures = Model = _ContractStub

Entries = tuple[str, ...]


def toggled(
    entries: Entries,
    name: str,
    on: bool,
) -> Annotated[
    Entries,
    Ensures(lambda entries, name, on, result: (name in result) == on),
    Ensures(lambda entries, name, on, result: result.count(name) <= 1),
    Ensures(
        lambda entries, name, on, result: (
            [e for e in result if e != name] == [e for e in entries if e != name]
        )
    ),
]:
    """``entries`` with ``name`` once when ``on``, else without it; the rest keep their order."""
    rest = tuple(e for e in entries if e != name)
    if not on:
        return rest
    if name not in entries:
        return (*entries, name)
    at = entries.index(name)
    return (*rest[:at], name, *rest[at:])


def entry(name: str) -> str:
    """How ``config.json`` names an extension: an existing path made absolute, else a module."""
    path = Path(name).expanduser()
    return str(path.resolve()) if path.exists() else name


def _read(path: Path) -> dict[str, Any]:
    """The config as it is, refusing to go on from one it cannot read, so no edit loses it."""
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ExtensionError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ExtensionError(f"{path} must hold a JSON object")
    items = raw.get("extensions", [])
    if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
        raise ExtensionError(f'"extensions" in {path} must be a list of strings')
    return raw


def _check_loads(name: str) -> None:
    """Load ``name`` in a throwaway runtime: what every later rio command will do with it."""
    try:
        found = _resolve_ext_entry(Path(name), module=name)
    except ExtensionError:
        raise ExtensionError(
            f"No extension {name!r}: not an installed module or an existing path"
        ) from None
    try:
        ExtensionRuntime().load_path(found)
    except Exception as exc:  # an extension's own code may raise anything
        raise ExtensionError(f"Extension {name!r} failed to load: {exc}") from exc


def set_enabled(name: str, on: bool, home: Path | None = None) -> bool:
    """Enable or disable extension ``name``; whether ``config.json`` changed.

    Enabling loads the extension first, so a typo or a broken extension is never saved.
    """
    rio_home = home or config_dir()
    path = rio_home / "config.json"
    raw = _read(path)
    name = entry(name)
    before = tuple(raw.get("extensions", []))
    after = toggled(before, name, on)
    if after == before:
        return False
    if on:
        _check_loads(name)
    raw["extensions"] = list(after)
    ensure_private_dir(rio_home)
    write_private_bytes(path, (json.dumps(raw, indent=2) + "\n").encode("utf-8"))
    return True


# Bounded model for Tanny (`tanny check src/rio/extensions/config.py`); duplicates included.
ENTRIES: tuple[Entries, ...] = (
    (),
    ("a",),
    ("b",),
    ("a", "b"),
    ("b", "a"),
    ("a", "a"),
    ("b", "a", "b"),
)
toggled_model = Model(toggled, domains={Entries: ENTRIES, str: ("a", "b"), bool: (False, True)})
