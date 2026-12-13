from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from garmin_mcp.errors import GarminAuthError
from garmin_mcp.garmin.auth import check_token_store, token_file


def test_token_file_path(tmp_path: Path) -> None:
    assert token_file(tmp_path) == tmp_path / "garmin_tokens.json"


def test_missing(tmp_path: Path) -> None:
    with pytest.raises(GarminAuthError, match=r"garmin_login\.py"):
        check_token_store(tmp_path)


def test_legacy_garth_format(tmp_path: Path) -> None:
    (tmp_path / "oauth1_token.json").write_text("{}")
    with pytest.raises(GarminAuthError, match="garth"):
        check_token_store(tmp_path)


def test_invalid_json_does_not_leak_content(tmp_path: Path) -> None:
    token_file(tmp_path).write_text("SECRET-not-json")
    with pytest.raises(GarminAuthError) as info:
        check_token_store(tmp_path)
    assert "SECRET" not in info.value.message


def test_missing_keys(tmp_path: Path) -> None:
    token_file(tmp_path).write_text(json.dumps({"di_token": "x"}))
    with pytest.raises(GarminAuthError):
        check_token_store(tmp_path)


def test_valid(tmp_path: Path) -> None:
    token_file(tmp_path).write_text(
        json.dumps({"di_token": "a", "di_refresh_token": "b", "di_client_id": "c"})
    )
    assert check_token_store(tmp_path) == token_file(tmp_path)


def _load_script() -> object:
    path = Path(__file__).resolve().parents[1] / "scripts" / "garmin_login.py"
    spec = importlib.util.spec_from_file_location("garmin_login_script", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_login_script_verify_token_file(tmp_path: Path) -> None:
    script = _load_script()
    with pytest.raises(FileNotFoundError):
        script.verify_token_file(tmp_path)  # type: ignore[attr-defined]
    (tmp_path / "garmin_tokens.json").write_text("{}")
    assert script.verify_token_file(tmp_path) == tmp_path / "garmin_tokens.json"  # type: ignore[attr-defined]
    assert script.parse_args([]).token_dir == Path("./garmin-tokens")  # type: ignore[attr-defined]
