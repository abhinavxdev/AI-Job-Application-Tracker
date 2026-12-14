"""Safe local .env reader/updater for dashboard settings persistence."""

from __future__ import annotations

import re
from pathlib import Path


_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _sanitize_env_value(value: str) -> str:
    """Strip CR/LF characters to prevent multi-line .env injection."""
    return value.replace("\r", "").replace("\n", "").strip()


def update_env_file(
    env_path: Path,
    updates: dict[str, str],
    template_path: Path | None = None,
) -> Path:
    """Update or insert environment variables in a local .env file.

    Preserves comments and existing keys not present in `updates`. If `env_path`
    does not exist yet and `template_path` exists, initializes from `template_path`.
    """
    sanitized: dict[str, str] = {}
    for key, val in updates.items():
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Invalid environment variable key: {key!r}")
        sanitized[key] = _sanitize_env_value(str(val))

    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif template_path is not None and template_path.exists():
        lines = template_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    seen: set[str] = set()
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key_part = line.split("=", 1)[0].strip()
        if key_part in sanitized:
            new_lines.append(f"{key_part}={sanitized[key_part]}")
            seen.add(key_part)
        else:
            new_lines.append(line)

    for key, val in sanitized.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return env_path

