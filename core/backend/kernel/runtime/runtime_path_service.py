from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


def repository_root() -> Path:
    """Repository root anchor for code that resolves checked-in files.

    ``backend/kernel/runtime/runtime_path_service.py`` -> ``parents[3]`` is the
    repository root.  Consumers import this through
    ``backend.kernel.runtime.public`` instead of re-deriving the anchor from a
    kernel module's ``__file__``.
    """

    return Path(__file__).resolve().parents[3]


def _database_path_value(value: Any) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    if text.startswith("sqlite"):
        try:
            url = make_url(text)
        except ArgumentError:
            return None
        if not url.drivername.startswith("sqlite"):
            return None
        text = str(url.database or "").strip()
    elif "://" in text:
        return None
    if not text or text == ":memory:":
        return None
    if text.startswith("file:"):
        text = text.removeprefix("file:").split("?", 1)[0]
    return Path(text).expanduser()


def session_database_identity(session_or_bind: Any) -> str:
    """Stable identity of the database a session/engine is bound to.

    Process-level published snapshots (the reviewed decision packs' read
    points) carry this string so a snapshot built from one database is never
    reused for -- nor overwritten by -- a session bound to a different one.
    A file-backed SQLite database resolves to its absolute path, so two
    engines over the same file share one identity; an in-memory database is
    unique per engine, because each one *is* a separate database.
    """

    bind = session_or_bind
    getter = getattr(bind, "get_bind", None)
    if callable(getter):
        try:
            bind = getter()
        except Exception:  # pragma: no cover - multi-bind sessions
            return "unknown"
    url = getattr(bind, "url", None)
    if url is None:
        return "unknown"
    database = str(getattr(url, "database", "") or "").strip()
    if url.get_backend_name() == "sqlite":
        if not database or database == ":memory:" or database.startswith("file::memory:"):
            return f"sqlite:memory:{id(bind)}"
        return f"sqlite:{Path(database).expanduser().resolve(strict=False)}"
    return url.render_as_string(hide_password=True)


def configured_backend_root(
    *,
    repo_root: str | Path,
    backend_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    env = os.environ if environ is None else environ
    raw = backend_root if backend_root is not None else env.get("BIZHUB_BACKEND_ROOT", "")
    text = str(raw or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path(repo_root) / path
    return path.resolve(strict=False)


def sqlite_database_path(
    value: Any,
    *,
    repo_root: str | Path,
    backend_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    path = _database_path_value(value)
    if path is None:
        return None
    if not path.is_absolute():
        stable_root = configured_backend_root(
            repo_root=repo_root,
            backend_root=backend_root,
            environ=environ,
        )
        path = (stable_root or Path(repo_root)) / path
    return path.resolve(strict=False)


def stable_runtime_data_root(
    *,
    repo_root: str | Path,
    backend_root: str | Path | None = None,
    database_url: Any = None,
    database_path: Any = None,
    live_media_cache_root: str | Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve durable runtime data independently from a physical release path."""

    env = os.environ if environ is None else environ
    explicit_root = configured_backend_root(
        repo_root=repo_root,
        backend_root=backend_root,
        environ=env,
    )
    if explicit_root is not None:
        return (explicit_root / "data").resolve(strict=False)

    raw_database_paths = (
        database_url,
        database_path,
        env.get("DATABASE_URL", ""),
        env.get("BIZHUB_DB_PATH", ""),
        env.get("BIZ_DB", ""),
    )
    for raw in raw_database_paths:
        path = _database_path_value(raw)
        if path is not None and path.is_absolute():
            return path.resolve(strict=False).parent

    raw_media_root = (
        live_media_cache_root
        if live_media_cache_root is not None
        else env.get("BIZHUB_LIVE_MEDIA_CACHE_ROOT", "")
    )
    media_root = Path(str(raw_media_root or "")).expanduser()
    if media_root.is_absolute() and (media_root.exists() or media_root.parent.exists()):
        return media_root.resolve(strict=False).parent

    for raw in raw_database_paths:
        path = sqlite_database_path(raw, repo_root=repo_root, environ=env)
        if path is not None:
            return path.parent
    return (Path(repo_root) / "data").resolve(strict=False)


def resolve_runtime_path(
    value: str | Path,
    *,
    repo_root: str | Path,
    data_root: str | Path,
) -> Path:
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve(strict=False)
    parts = tuple(part for part in path.parts if part not in {"", "."})
    if parts and parts[0] == "data":
        return (Path(data_root).joinpath(*parts[1:])).resolve(strict=False)
    return (Path(repo_root) / path).resolve(strict=False)
