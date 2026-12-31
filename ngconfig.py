from __future__ import annotations

import json
import os
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any


def application_dir() -> Path:
    """Return the directory used for files distributed alongside the application."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


DEFAULT_CONFIG_FILE = application_dir() / "nationalgeo.json"
DEFAULT_DATA_ROOT = Path.home() / "Images" / "NationalGeographic"
DEFAULT_USER_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "nationalgeo"
DEFAULT_USER_CONFIG_FILE = DEFAULT_USER_CONFIG_DIR / "user.json"
DEFAULT_BOOKMARKS_FILE = DEFAULT_USER_CONFIG_DIR / "bookmarks.sqlite"


def load_config(config_file: Path = DEFAULT_CONFIG_FILE) -> dict[str, Any]:
    if not config_file.is_file():
        return {}
    with config_file.open("r", encoding="utf-8") as file:
        return json.load(file)


def load_user_config(config_file: Path = DEFAULT_USER_CONFIG_FILE) -> dict[str, Any]:
    if not config_file.is_file():
        return {}
    with config_file.open("r", encoding="utf-8") as file:
        config = json.load(file)
    return config if isinstance(config, dict) else {}


def save_user_config(config: dict[str, Any], config_file: Path = DEFAULT_USER_CONFIG_FILE) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def load_data_root(config_file: Path = DEFAULT_CONFIG_FILE) -> Path:
    """Base folder containing the CNG_* collections (``data_root`` in the config)."""
    data_root = load_config(config_file).get("data_root")
    if not data_root:
        return DEFAULT_DATA_ROOT
    return Path(data_root).expanduser()


def resolve_image_path(data_root: Path, stored_path: str) -> Path:
    """Resolve an ``image_path`` stored in the catalogue relative to ``data_root``.

    Absolute paths (legacy catalogues) are returned unchanged.
    """
    if PurePosixPath(stored_path).is_absolute() or PureWindowsPath(stored_path).is_absolute():
        return Path(stored_path)
    return data_root / PurePosixPath(stored_path)
