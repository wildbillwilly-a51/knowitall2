"""Resolve the helper credential on this client, never from an agent's sign-in."""
from __future__ import annotations

import base64
import os
from pathlib import Path

from ..files import read_text, write_text_atomic
from ..memory import MemoryInputError
from ..paths import data_home

KEY_ENV = "KNOWITALL2_OPENAI_API_KEY"
FILE_ENV = KEY_ENV + "_FILE"
MAX_KEY = 4096


def _path():
    return data_home() / "learner" / "openai.dpapi"


def _protect(raw, *, decrypt=False):
    """Windows current-user DPAPI, with interactive prompts forbidden."""
    import ctypes as ct

    class Blob(ct.Structure):
        _fields_ = [("size", ct.c_uint32), ("data", ct.c_void_p)]

    source = ct.create_string_buffer(raw)
    src, dest = Blob(len(raw), ct.addressof(source)), Blob()
    api = ct.windll.crypt32
    call = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not call(ct.byref(src), None, None, None, None, 1, ct.byref(dest)):
        raise OSError("Windows credential protection failed.")
    try:
        return ct.string_at(dest.data, dest.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(dest.data))


def _valid(key):
    return isinstance(key, str) and 0 < len(key) <= MAX_KEY and all("!" <= c <= "~" for c in key)


def resolve():
    source = "none"
    try:
        if FILE_ENV in os.environ:
            source = "file"
            path = Path(os.environ[FILE_ENV])
            if not path.is_absolute() or not path.is_file():
                return source, ""
            with path.open("rb") as f:
                key = f.read(MAX_KEY + 3)
            if len(key) > MAX_KEY + 2:
                return source, ""
            key = key.decode("ascii").strip()
        elif os.environ.get(KEY_ENV, "").strip():
            source, key = "environment", os.environ[KEY_ENV].strip()
        elif os.name == "nt" and _path().exists():
            source = "windows"
            key = _protect(base64.b64decode(read_text(_path()), validate=True), decrypt=True).decode("ascii")
        else:
            return source, ""
        return source, key if _valid(key) else ""
    except (ValueError, OSError):
        return source, ""


def status():
    source, key = resolve()
    return {"key_source": source, "key_available": bool(key),
            "can_save": os.name == "nt" and source in ("none", "windows"),
            "saved_key": os.name == "nt" and _path().exists()}


def save(key):
    if not status()["can_save"] or not _valid(key):
        raise MemoryInputError("Use a valid key on Windows, or configure the active secret source.")
    try:
        protected = _protect(key.encode("ascii"))
        _path().parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(_path(), base64.b64encode(protected).decode("ascii"), follow_links=False)
    except OSError:
        raise MemoryInputError("Windows could not save the key for this user.") from None


def remove():
    if os.name != "nt":
        raise MemoryInputError("Remove the mounted key or environment variable on this client.")
    _path().unlink(missing_ok=True)
