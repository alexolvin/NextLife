"""Append direct-publish login keys to the service .env. Prints key names only."""

from __future__ import annotations

import sys
from pathlib import Path

KEYS = (
    "ANNONCE_CZ_LOGIN",
    "ANNONCE_CZ_PASSWORD",
    "BAZAR_CZ_LOGIN",
    "BAZAR_CZ_PASSWORD",
    "HYPERINZERCE_CZ_LOGIN",
    "HYPERINZERCE_CZ_PASSWORD",
    "EBAY_CZ_LOGIN",
    "EBAY_CZ_PASSWORD",
)
SOURCE = Path(__file__).resolve().parent.parent / ".env"
DEST = Path("/opt/nextlife/app/.env")
OUT = Path("/tmp/nl-app.env")


def parse(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def emit(key: str, value: str) -> str:
    if any(char in value for char in '"\\'):
        raise SystemExit(f"refuse {key}: value needs an escape this writer does not emit")
    if any(char in value for char in "# \t'"):
        return f'{key}="{value}"'
    return f"{key}={value}"


def main() -> None:
    source = parse(SOURCE)
    current = DEST.read_text(encoding="utf-8")
    existing = parse(DEST)
    added: list[str] = []
    blocked: list[str] = []
    extra = ""
    for key in KEYS:
        if existing.get(key):
            continue
        value = source.get(key) or ""
        if not value:
            blocked.append(key)
            continue
        extra += emit(key, value) + "\n"
        added.append(key)
    if not current.endswith("\n"):
        current += "\n"
    if extra:
        current += "\n# Direct browser publish. Quoted when the value contains #.\n" + extra
    OUT.write_text(current, encoding="utf-8")
    OUT.chmod(0o600)
    written = parse(OUT)
    mismatch = [key for key in added if written.get(key) != source.get(key)]
    print("added", ",".join(added) or "-")
    print("absent_in_workspace", ",".join(blocked) or "-")
    print("length_mismatch", ",".join(mismatch) or "-")


if __name__ == "__main__":
    sys.exit(main())
