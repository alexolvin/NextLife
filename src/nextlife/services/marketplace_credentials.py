"""Login and password for a direct browser publisher.

Values come from the settings store and from the process environment or the
project ``.env`` (``lookup_env``). The returned strings are for the form only.
They are never written to a log or an error.
"""

from __future__ import annotations

from nextlife.connectors.base import ConnectorError
from nextlife.core.secrets import lookup_env
from nextlife.services.settings_store import get_secrets


def _value(name: str, saved: dict[str, str]) -> str:
    stored = (saved.get(name) or "").strip()
    if stored:
        return stored
    return (lookup_env(name) or "").strip()


def require_login_password(
    login_keys: tuple[str, ...],
    password_keys: tuple[str, ...],
    title: str,
) -> tuple[str, str]:
    """Return ``(login, password)`` or raise a message that names the missing keys."""
    saved = get_secrets()
    login = ""
    password = ""
    for name in login_keys:
        login = _value(name, saved)
        if login:
            break
    for name in password_keys:
        password = _value(name, saved)
        if password:
            break
    if login and password:
        return login, password
    missing = []
    if not login:
        missing.append(" или ".join(login_keys))
    if not password:
        missing.append(" или ".join(password_keys))
    raise ConnectorError(
        f"{title}: нет {' и '.join(missing)}. "
        "Проверены настройки площадок и .env процесса (переменные окружения, затем файл .env рядом с кодом службы). "
        "Объявление не отправлено. "
        "Устранение: положите эти ключи в .env службы /opt/nextlife/app/.env и перезапустите nextlife-worker. "
        "Значения в текст ошибки не входят."
    )


def scrub(text: str, secrets: list[str]) -> str:
    """Remove credential values from a page excerpt before it is shown."""
    out = text or ""
    for secret in secrets:
        value = (secret or "").strip()
        if len(value) >= 3:
            out = out.replace(value, "<скрыто>")
    return out
