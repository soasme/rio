"""Small `json`, `os`, `os.path`, and `sys` modules for Small Python codemode.

Small Python has no standard library, yet models import these four on reflex, and each
failed import costs a turn. The modules cover the calls seen in real sessions. File
access goes through Rio's `open` and directory listing, so paths follow the same rules as
`open()`. There is no process, environment, or network access.
"""

from __future__ import annotations

import json
from typing import Any

import small_python

_JSON = """
class JSONDecodeError(ValueError):
    pass

def dumps(obj, *, indent=None, sort_keys=False, ensure_ascii=True, separators=None,
          allow_nan=True, default=None):
    return _dumps(obj, indent, sort_keys, ensure_ascii, separators, allow_nan, default)

def loads(s):
    try:
        return _loads(s)
    except ValueError as err:
        raise JSONDecodeError(str(err))

def dump(obj, fp, **kwargs):
    fp.write(dumps(obj, **kwargs))

def load(fp):
    return loads(fp.read())
"""

_OS_PATH = """
sep = "/"

def join(first, *rest):
    result = first
    for part in rest:
        if part.startswith("/"):
            result = part
        elif result == "" or result.endswith("/"):
            result = result + part
        else:
            result = result + "/" + part
    return result

def split(path):
    cut = path.rfind("/") + 1
    head = path[:cut]
    if head.strip("/"):
        head = head.rstrip("/")
    return head, path[cut:]

def dirname(path):
    return split(path)[0]

def basename(path):
    return split(path)[1]

def splitext(path):
    start = path.rfind("/") + 1
    while start < len(path) and path[start] == ".":
        start += 1
    dot = path.rfind(".")
    if dot < start:
        return path, ""
    return path[:dot], path[dot:]

def islink(path):
    return _islink(path)

def isdir(path):
    if path == "":
        return False
    if path.strip("/") in ("", ".") or path.rstrip("/").endswith("/."):
        return True
    head, tail = split(path.rstrip("/"))
    try:
        return tail + "/" in _entries(head or ".")
    except Exception:
        return False

def exists(path):
    if path == "":
        return False
    if isdir(path):
        return True
    head, tail = split(path)
    try:
        return tail in _entries(head or ".")
    except Exception:
        return False

def isfile(path):
    return exists(path) and not isdir(path)

def getsize(path):
    if path == "":
        raise FileNotFoundError(path)
    return len(open(path, "rb").read())
"""

_OS = """
import os.path as path
_path = path

sep = "/"

def getcwd():
    return _cwd

def listdir(path="."):
    if path == "":
        raise FileNotFoundError(path)
    try:
        return [name.rstrip("/") for name in _entries(path)]
    except FileNotFoundError:
        if path != "" and _path.isfile(path):
            raise NotADirectoryError(path)
        raise

def walk(top):
    # Like CPython's defaults: unreadable directories are skipped and symlinks are not followed.
    try:
        names = listdir(top)
    except OSError:
        return
    dirs = [name for name in names if _path.isdir(_path.join(top, name))]
    yield top, dirs, [name for name in names if name not in dirs]
    for name in dirs:
        child = _path.join(top, name)
        if not _path.islink(child):
            for item in walk(child):
                yield item
"""

_SYS = """
argv = [""]

class _Stream:
    def write(self, text):
        _write(text)
        return len(text)

    def flush(self):
        pass

stdout = _Stream()
stderr = _Stream()

def exit(code=None):
    raise SystemExit(code)
"""


def install_stdlib_shims(runtime: small_python.Runtime, write: Any, cwd: str, islink: Any) -> None:
    """Register the modules on a runtime whose bootstrap defined ``open`` and ``__rio_entries__``.

    ``__rio_entries__(path)`` lists a directory, one ``name`` or ``name/`` per entry.
    """
    entries = runtime["__rio_entries__"]
    rio_open = runtime["open"]
    del runtime["__rio_entries__"]
    runtime.register_module(
        "json",
        {
            "_dumps": lambda obj, indent, sort_keys, ensure_ascii, separators, allow_nan, default: (
                json.dumps(
                    obj,
                    indent=indent,
                    sort_keys=sort_keys,
                    ensure_ascii=ensure_ascii,
                    separators=tuple(separators) if separators else None,
                    allow_nan=allow_nan,
                    default=default,
                )
            ),
            "_loads": json.loads,
        },
        _JSON,
    )
    runtime.register_module("os", {"__path__": [], "_entries": entries, "_cwd": cwd}, _OS)
    runtime.register_module(
        "os.path", {"_entries": entries, "_islink": islink, "open": rio_open}, _OS_PATH
    )
    runtime.register_module("sys", {"_write": write}, _SYS)
