"""Generate a local `.env` with cryptographically random secrets (never committed)."""

from __future__ import annotations

import argparse
import os
import secrets
from contextlib import suppress
from pathlib import Path


def build_env_lines(*, reuse_db_passwords: bool = False) -> list[str]:
    if reuse_db_passwords:
        postgresql_password = os.environ.get("POSTGRES_PASSWORD")
        app_password = os.environ.get("APP_DB_PASSWORD")
        if not postgresql_password or not app_password:
            raise SystemExit(
                "--reuse-db-passwords requires POSTGRES_PASSWORD and APP_DB_PASSWORD in environment"
            )
        postgresql_user = os.environ.get("POSTGRES_USER", "moex_owner")
        app_user = os.environ.get("APP_DB_USER", "moex_app")
        database = os.environ.get("POSTGRES_DB", "moex")
        return [
            f"POSTGRES_DB={database}",
            f"POSTGRES_USER={postgresql_user}",
            f"POSTGRES_PASSWORD={postgresql_password}",
            f"APP_DB_USER={app_user}",
            f"APP_DB_PASSWORD={app_password}",
            "DB_PORT=5432",
            "API_PORT=8000",
            f"API_TOKEN={secrets.token_urlsafe(32)}",
            "TRADING_ENV=paper",
            "",
        ]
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
    parser.add_argument(
        "--reuse-db-passwords",
        action="store_true",
        help="Use POSTGRES_PASSWORD and APP_DB_PASSWORD from environment (e.g. CI service container)",
    )
    args = parser.parse_args()

    if args.path.exists() and not args.force:
        raise SystemExit(f"{args.path} already exists; pass --force to regenerate secrets.")

    args.path.write_text(
        "\n".join(build_env_lines(reuse_db_passwords=args.reuse_db_passwords)),
        encoding="utf-8",
        newline="\n",
    )
    with suppress(OSError):
        args.path.chmod(0o600)
    print(f"Wrote {args.path}. Do not commit this file.")


if __name__ == "__main__":
    main()
