"""Interactive local Garmin login (incl. MFA) that writes garmin_tokens.json.

Run this on your own machine (home network, NOT on a datacenter IP):

    uv run python scripts/garmin_login.py [--token-dir DIR]

The password and MFA code are only used for this one login and are never stored. Only
the resulting token file ``<DIR>/garmin_tokens.json`` is written (mode 0600). This script
needs nothing but ``garminconnect`` and can be copied out of the repository.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

TOKEN_FILE_NAME = "garmin_tokens.json"  # noqa: S105 - file name, not a secret


def verify_token_file(token_dir: Path) -> Path:
    """Return the token file path; raise FileNotFoundError if the login did not create it."""
    path = Path(token_dir) / TOKEN_FILE_NAME
    if not path.is_file() or path.stat().st_size == 0:
        raise FileNotFoundError(path)
    return path


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Create Garmin Connect tokens locally.")
    parser.add_argument(
        "--token-dir",
        type=Path,
        default=Path("./garmin-tokens"),
        help="directory for garmin_tokens.json (default: ./garmin-tokens)",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token_dir: Path = args.token_dir

    try:
        from garminconnect import (
            Garmin,
            GarminConnectAuthenticationError,
            GarminConnectConnectionError,
            GarminConnectTooManyRequestsError,
        )
    except ImportError:
        print("Fehler: Paket 'garminconnect' fehlt (uv sync bzw. pip install garminconnect).")
        return 1

    email = input("Garmin-E-Mail: ").strip()
    password = getpass.getpass("Garmin-Passwort: ")
    if not email or not password:
        print("Fehler: E-Mail und Passwort sind erforderlich.")
        return 1

    token_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        client = Garmin(email, password, prompt_mfa=lambda: input("MFA-Code: ").strip())
        client.login(tokenstore=str(token_dir))
    except GarminConnectTooManyRequestsError:
        print(
            "Fehler: Garmin hat die Anfrage gedrosselt (HTTP 429). Einige Minuten warten und "
            "von zuhause (Heimnetz) ausführen, nicht von einer Datacenter-/VPS-IP."
        )
        return 1
    except GarminConnectAuthenticationError:
        print("Fehler: Anmeldung fehlgeschlagen (Zugangsdaten oder MFA-Code falsch?).")
        return 1
    except GarminConnectConnectionError:
        print(
            "Fehler: Verbindung zu Garmin Connect fehlgeschlagen. Netzwerk prüfen, neu versuchen."
        )
        return 1
    except KeyboardInterrupt:
        print("\nAbgebrochen.")
        return 1

    try:
        path = verify_token_file(token_dir)
    except FileNotFoundError:
        print(f"Fehler: {TOKEN_FILE_NAME} wurde in {token_dir} nicht erzeugt.")
        return 1

    print(f"Login erfolgreich. Token-Datei: {path}")
    print("Nächster Schritt: Datei auf den Server nach data/tokens/ kopieren (siehe README).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
