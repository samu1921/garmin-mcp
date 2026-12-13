"""Token loading / validation helpers for Garmin Connect (no passwords on the server).

The server only ever holds the DI tokens written by ``scripts/garmin_login.py`` into
``<token_dir>/garmin_tokens.json``. Nothing in this module logs or returns token values.
"""

from __future__ import annotations

import json
from pathlib import Path

from garmin_mcp.errors import GarminAuthError

TOKEN_FILE_NAME = "garmin_tokens.json"  # noqa: S105
_LEGACY_FILES = ("oauth1_token.json", "oauth2_token.json")
_REQUIRED_KEYS = ("di_token", "di_refresh_token")

RELOGIN_MESSAGE = (
    "Re-Login nötig: scripts/garmin_login.py lokal ausführen und "
    "garmin_tokens.json auf den Server kopieren."
)


def token_file(token_dir: Path | str) -> Path:
    """Return the path of the token file inside ``token_dir``."""
    return Path(token_dir) / TOKEN_FILE_NAME


def check_token_store(token_dir: Path | str) -> Path:
    """Validate that ``token_dir`` holds a usable token file and return its path.

    Raises ``GarminAuthError`` (message without any token content) when the file is
    missing, unreadable, not valid JSON, lacks the required keys, or the directory only
    contains the old garth format.
    """
    path = token_file(token_dir)
    if not path.is_file():
        legacy = any((Path(token_dir) / name).exists() for name in _LEGACY_FILES)
        if legacy:
            raise GarminAuthError(
                f"Tokens im alten garth-Format gefunden (nicht mehr unterstützt). {RELOGIN_MESSAGE}"
            )
        raise GarminAuthError(f"{TOKEN_FILE_NAME} nicht gefunden. {RELOGIN_MESSAGE}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GarminAuthError(
            f"{TOKEN_FILE_NAME} nicht lesbar oder ungültig ({type(exc).__name__}). "
            f"{RELOGIN_MESSAGE}"
        ) from None
    if not isinstance(data, dict) or not all(
        isinstance(data.get(key), str) and data.get(key) for key in _REQUIRED_KEYS
    ):
        raise GarminAuthError(f"{TOKEN_FILE_NAME} enthält keine gültigen Tokens. {RELOGIN_MESSAGE}")
    return path
