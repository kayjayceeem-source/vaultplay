"""Zero-dependency callback/hook registry for decoupling layers.

Lower-level modules (db, background_priority, ffmpeg_admission, ingest) call
hooks here instead of importing higher-level modules (routes, workers, AI).
Higher-level modules register their handlers on import or startup.
"""
from __future__ import annotations

from typing import Any, Callable

_HOOKS: dict[str, Callable[..., Any]] = {}
_LISTENERS: dict[str, list[Callable[..., Any]]] = {}


def register_hook(name: str, fn: Callable[..., Any]) -> None:
    _HOOKS[name] = fn


def call_hook(name: str, *args: Any, default: Any = None, **kwargs: Any) -> Any:
    fn = _HOOKS.get(name)
    if fn is None:
        return default
    return fn(*args, **kwargs)


def add_listener(event: str, fn: Callable[..., Any]) -> None:
    lst = _LISTENERS.setdefault(event, [])
    if fn not in lst:
        lst.append(fn)


def emit(event: str, *args: Any, **kwargs: Any) -> None:
    for fn in list(_LISTENERS.get(event, ())):
        try:
            fn(*args, **kwargs)
        except Exception:
            pass
