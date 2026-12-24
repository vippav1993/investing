"""Generate a local `.env` with cryptographically random secrets (never committed)."""

from __future__ import annotations

import argparse
import secrets
from contextlib import suppress
from pathlib import Path


def build_env_lines() -> list[str]:
    return [
        "POSTGRES_DB=moex",
        "POSTGRES_USER=moex_owner",
        f"POSTGRES_PASSWORD={secrets.token_urlsafe(24)}",
        "APP_DB_USER=moex_app",
        f"APP_DB_PASSWORD={secrets.token_urlsafe(24)}",
        "DB_PORT=5432",
        "API_PORT=8000",
        f"API_TOKEN={secrets.token_urlsafe(32)}",
        "TRADING_ENV=paper",
        "",
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=Path(".env"))
    parser.add_argument("--force", action="store_true", help="Overwrite an existing .env file")
    args = parser.parse_args()

    if args.path.exists() and not args.force:
        raise SystemExit(f"{args.path} already exists; pass --force to regenerate secrets.")

    args.path.write_text("\n".join(build_env_lines()), encoding="utf-8")
    with suppress(OSError):
        args.path.chmod(0o600)
    print(f"Wrote {args.path} with fresh random secrets. Do not commit this file.")


if __name__ == "__main__":
    main()
