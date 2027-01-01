"""Named groups of settings, kept as extra sections of astrofiler.ini.

Values are stored as JSON text so numbers, booleans and lists come back as they were saved.
"""

from __future__ import annotations

import configparser
import json
import threading
from typing import Any

_lock = threading.RLock()


def get_config_path():
    """The astrofiler.ini in use (astrofiler.config may have been pointed elsewhere)."""
    from astrofiler.config import get_config_path as current
    return current()


def _read() -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.read(get_config_path(), encoding="utf-8")
    return config


def _write(config: configparser.ConfigParser) -> None:
    with open(get_config_path(), "w", encoding="utf-8") as handle:
        config.write(handle)


def _section(namespace: str, scope: str) -> str:
    return f"{namespace}:{scope}" if scope else namespace


def _decode(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return text


def available() -> bool:
    return True


def get_namespace(namespace: str, scope: str = "") -> dict[str, Any]:
    with _lock:
        config = _read()
        section = _section(namespace, scope)
        if not config.has_section(section):
            return {}
        defaults = config.defaults()
        return {k: _decode(v) for k, v in config.items(section) if k not in defaults}


def get_setting(namespace: str, key: str, default: Any = None, scope: str = "") -> Any:
    return get_namespace(namespace, scope).get(key.lower(), default)


def set_setting(namespace: str, key: str, value: Any, scope: str = "") -> bool:
    return set_namespace(namespace, {key: value}, scope)


def set_namespace(namespace: str, values: dict[str, Any], scope: str = "", *, replace: bool = False) -> bool:
    with _lock:
        config = _read()
        section = _section(namespace, scope)
        if replace:
            config.remove_section(section)
        if not config.has_section(section):
            config.add_section(section)
        for key, value in values.items():
            config.set(section, key, json.dumps(value))
        _write(config)
    return True


def delete_setting(namespace: str, key: str, scope: str = "") -> bool:
    with _lock:
        config = _read()
        section = _section(namespace, scope)
        removed = config.has_section(section) and config.remove_option(section, key)
        if removed:
            _write(config)
        return removed


def mark_migrated(path) -> None:
    """Nothing to do: AstroFiler never had per-feature settings files to migrate."""
