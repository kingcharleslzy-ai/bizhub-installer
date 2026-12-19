"""Volume identity checks for an external office archive."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import os
import sqlite3
from pathlib import Path
import plistlib
import subprocess


def verify_external_volume_uuid(mount_point: Path, expected_uuid: str) -> None:
    """Verify an external macOS volume UUID when configured, or a writable local directory on Linux."""
    mount_point = Path(mount_point)
    if not mount_point.is_absolute() or not mount_point.is_dir():
        raise ValueError("归档卷或目录不存在")
    if expected_uuid and os.path.isfile("/usr/sbin/diskutil"):
        if not os.path.ismount(mount_point):
            raise ValueError("归档卷未挂载")
        info = plistlib.loads(subprocess.check_output(
            ["/usr/sbin/diskutil", "info", "-plist", str(mount_point)], timeout=8,
        ))
        reported_path = info.get("MountPoint")
        if (
            info.get("Mounted", True) is not True
            or info.get("VolumeUUID") != expected_uuid
            or not reported_path
            or Path(reported_path).resolve(strict=True) != mount_point.resolve(strict=True)
        ):
            raise ValueError("归档卷挂载点或标识不匹配")
        return
    if not os.access(mount_point, os.R_OK | os.W_OK | os.X_OK):
        raise ValueError("归档目录无读写权限")


@dataclass(frozen=True)
class OfficeArchiveSourceSpec:
    code: str
    label: str
    host: str
    inventory_root: str
    task_name: str


@dataclass(frozen=True)
class OfficeArchiveProfile:
    mount: Path
    uuid: str
    root: Path
    sources: tuple[OfficeArchiveSourceSpec, ...]
    tolerance: Decimal
    offline_days: int
    batch_pattern: str
    folders: dict[str, tuple[str, str]]
    resolve_batch: Callable | None = None
    reference_only_notes: str = ""


def _state_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS receipts (
            digest TEXT PRIMARY KEY, decision TEXT NOT NULL, receipt TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS occurrences (
            source TEXT, windows_path TEXT, modified TEXT, size INTEGER,
            digest TEXT NOT NULL, archive_path TEXT NOT NULL,
            PRIMARY KEY(source, windows_path)
        );
        CREATE TABLE IF NOT EXISTS heartbeat (source TEXT PRIMARY KEY, day TEXT NOT NULL);
    """)


async def _process(items, state, profile, erp, apply, services):
    from .office_archive_classification import apply_decision, classify

    pending = {}
    for item in items:
        digest = item["digest"]
        if not state.execute("SELECT 1 FROM receipts WHERE digest=?", (digest,)).fetchone():
            pending[digest] = item
    results = []
    for offset in range(0, len(pending), 6):
        batch = list(pending.values())[offset:offset + 6]
        try:
            decisions = await classify(batch, profile, services)
        except Exception as exc:  # noqa: BLE001
            import traceback

            results.append({
                "status": "batch_failed",
                "batch_size": len(batch),
                "digests": [item["digest"] for item in batch],
                "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                "traceback": traceback.format_exc(limit=5),
            })
            continue
        for item in batch:
            try:
                decision = decisions[item["digest"]]
                receipt = await apply_decision(erp, decision, item, profile, apply, services)
                state.execute("INSERT INTO receipts VALUES (?,?,?)",
                              (item["digest"], decision.model_dump_json(), json.dumps(receipt, ensure_ascii=False)))
                state.commit()
                results.append({"digest": item["digest"], "classification": decision.model_dump(), **receipt})
            except Exception as exc:  # noqa: BLE001
                import traceback

                results.append({
                    "digest": item["digest"],
                    "status": "item_failed",
                    "error": f"{type(exc).__name__}: {str(exc)[:240]}",
                    "traceback": traceback.format_exc(limit=5),
                })
    return results


def _readonly(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


async def _offline(source, state, profile, erp, apply):
    from .office_archive_classification import todo

    today = date.today()
    last = state.execute("SELECT day FROM heartbeat WHERE source=?", (source.code,)).fetchone()
    first = date.fromisoformat(last[0][:10]) if last and last[0] else today
    state.execute("INSERT OR IGNORE INTO heartbeat VALUES (?,?)", (source.code, first.isoformat()))
    state.commit()
    days = sum((first + timedelta(days=i + 1)).weekday() < 5 for i in range((today - first).days))
    if days > profile.offline_days:
        await todo(erp, "office-sync:offline:" + source.code, f"{source.label}的设备已有 {days} 个工作日未同步。", apply=apply)
    return {"source": source.code, "status": "offline_skipped"}


def _local_sample(legacy, state, root, size):
    samples = []
    seen = set()
    for digest, path, label in legacy.execute("""
        SELECT f.content_hash,f.windows_path,f.employee_name FROM office_archive_files f
        JOIN office_archive_objects o ON o.content_hash=f.content_hash
        WHERE f.is_deleted=0 AND NOT EXISTS (SELECT 1 FROM office_archive_tombstones t
        WHERE t.content_hash=f.content_hash AND t.revoked_at IS NULL) ORDER BY random()
    """):
        if digest in seen or state.execute("SELECT 1 FROM receipts WHERE digest=?", (digest,)).fetchone():
            continue
        obj = root / "archive/objects/sha256" / digest[:2] / digest
        with obj.open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
                raise ValueError("归档指纹不符")
        samples.append(dict(digest=digest, path=obj, archive_path=str(obj), label=label, windows_path=path))
        seen.add(digest)
        if len(samples) == size:
            break
    return samples


def _resolve_archived_item(legacy, state, profile, prefix_or_digest: str) -> dict | None:
    like, labels = f"{prefix_or_digest.lower()}%", {s.code: s.label for s in profile.sources}
    row = state.execute("SELECT digest, source, windows_path FROM occurrences WHERE digest LIKE ? ORDER BY rowid DESC LIMIT 1", (like,)).fetchone()
    if row:
        digest, label, windows_path = row[0], labels.get(row[1], row[1]), row[2]
    else:
        lrow = legacy.execute("SELECT content_hash, windows_path, employee_name FROM office_archive_files WHERE content_hash LIKE ? AND is_deleted=0 LIMIT 1", (like,)).fetchone()
        if not lrow:
            return None
        digest, windows_path, label = lrow[0], lrow[1], lrow[2]
    obj = profile.root / "archive/objects/sha256" / digest[:2] / digest
    if not obj.is_file():
        return None
    with obj.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != digest:
            raise ValueError("归档指纹不符")
    return dict(digest=digest, path=obj, archive_path=str(obj), label=label, windows_path=windows_path)


async def run_office_archive_sync(
    profile, transport, erp, *, services, apply=False, sample_local=0,
    digests: tuple[str, ...] = (), backfill_open_todos: bool = False,
):
    """Archive on the verified disk. Preview receipts and fingerprints live only in memory."""
    from .office_archive_classification import backfill_open_office_todo_files, todo

    verify_external_volume_uuid(profile.mount, profile.uuid)
    index = (profile.root / "index").resolve(strict=True)
    if not index.is_relative_to(profile.mount.resolve(strict=True)) or (sample_local and apply):
        raise ValueError("归档路径或预览模式不正确")
    import fcntl

    fd = os.open(index, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ExitStack() as stack:
            legacy = stack.enter_context(closing(_readonly(index / "office_files.sqlite")))
            dbfile = index / "office_sync_v2_state.sqlite"
            state = stack.enter_context(closing(sqlite3.connect(dbfile if apply else ":memory:")))
            if not apply and dbfile.exists():
                with closing(_readonly(dbfile)) as existing:
                    existing.backup(state)
            _state_schema(state)
            if sample_local:
                samples = _local_sample(legacy, state, profile.root, sample_local)
                return await _process(samples, state, profile, erp, False, services)
            if backfill_open_todos or digests:
                out = []
                if backfill_open_todos:
                    out.extend(await backfill_open_office_todo_files(
                        erp, apply=apply, resolve_item=lambda fp: _resolve_archived_item(legacy, state, profile, fp),
                    ))
                if digests:
                    items = []
                    for token in digests:
                        resolved = _resolve_archived_item(legacy, state, profile, token)
                        if resolved is None:
                            out.append({"digest": token, "status": "not_found_in_local_archive"})
                            continue
                        state.execute("DELETE FROM receipts WHERE digest=?", (resolved["digest"],))
                        if apply:
                            state.commit()
                        items.append(resolved)
                    out.extend(await _process(items, state, profile, erp, apply, services))
                return out
            results = []
            for source in profile.sources:
                pending = state.execute("""
                    SELECT o.digest, min(o.windows_path) FROM occurrences o
                    WHERE o.source=? AND NOT EXISTS (SELECT 1 FROM receipts r WHERE r.digest=o.digest)
                    GROUP BY o.digest
                """, (source.code,))
                retry = []
                for digest, windows_path in pending:
                    if legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (digest,)).fetchone():
                        continue
                    obj = profile.root / "archive/objects/sha256" / digest[:2] / digest
                    retry.append(dict(digest=digest, path=obj, archive_path=str(obj), label=source.label, windows_path=windows_path))
                results.extend(await _process(retry, state, profile, erp, apply, services))
                try:
                    manifest = transport.manifest(source)
                except SourceOffline:
                    results.append(await _offline(source, state, profile, erp, apply))
                    continue
                planned = transport.changed(legacy, manifest)
                fresh = []
                for row in planned:
                    supplied_hash = row.get("sha256") or row.get("content_hash")
                    if supplied_hash and (
                        legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (supplied_hash,)).fetchone()
                        or state.execute("SELECT 1 FROM receipts WHERE digest=?", (supplied_hash,)).fetchone()
                    ):
                        continue
                    if not state.execute("SELECT 1 FROM occurrences WHERE source=? AND windows_path=? AND modified=? AND size=?",
                                         (source.code, row["windows_path"], row["modified_at"], row["size_bytes"])).fetchone():
                        fresh.append(row)
                for batch in transport.batches(fresh):
                    with transport.fetch(source, batch) as files:
                        work = []
                        occurrences = []
                        for row, path in files:
                            with path.open("rb") as handle:
                                digest = hashlib.file_digest(handle, "sha256").hexdigest()
                            supplied_hash = row.get("sha256") or row.get("content_hash")
                            if supplied_hash and digest != supplied_hash:
                                raise ValueError("原件与清单指纹不符")
                            if legacy.execute("SELECT 1 FROM office_archive_tombstones WHERE content_hash=? AND revoked_at IS NULL", (digest,)).fetchone():
                                continue
                            obj = profile.root / "archive/objects/sha256" / digest[:2] / digest
                            known = legacy.execute("SELECT 1 FROM office_archive_objects WHERE content_hash=?", (digest,)).fetchone()
                            alias = profile.root / "archive/files" / source.code / transport.relative(row["windows_path"])
                            if apply:
                                transport.store(path, obj, digest)
                                transport.link(obj, alias)
                            occurrences.append((source.code, row["windows_path"], row["modified_at"], row["size_bytes"], digest, str(alias)))
                            if not known:
                                work.append(dict(digest=digest, path=obj if apply else path, archive_path=str(obj),
                                                 label=source.label, windows_path=row["windows_path"]))
                        state.executemany("INSERT OR REPLACE INTO occurrences VALUES (?,?,?,?,?,?)", occurrences)
                        state.commit()
                        results.extend(await _process(work, state, profile, erp, apply, services))
                await todo(erp, "office-sync:offline:" + source.code, "", close=True, apply=apply)
                state.execute("INSERT OR REPLACE INTO heartbeat VALUES (?,?)", (source.code, date.today().isoformat()))
                state.commit()
                results.append({"source": source.code, "status": "synced", "changed": len(fresh)})
            return results
    finally:
        os.close(fd)


DEFAULT_STIGNORE_TEMPLATE = "\n".join((
    "// 办公文件夹同步推荐忽略清单（保存为同步目录根目录 .stignore）",
    "~$*", ".*.tmp", "*.tmp", "*.temp", "*.partial", ".syncthing.*",
    ".DS_Store", "Thumbs.db", "desktop.ini", "*.lnk", "*.mp4", "*.mov", "*.exe", "*.dmg", "",
))
_TEMP_PREFIXES = (".syncthing.", ".stfolder", ".stversions", ".stignore", "~$", "._")
_TEMP_SUFFIXES = (".partial", ".tmp", ".temp", ".crdownload", ".part")
_TEMP_EXACT = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def is_ignored_sync_temp_file(path: Path) -> bool:
    from .source_file_service import SUPPORTED_EXTENSIONS

    name, lower = path.name, path.name.lower()
    if not name or lower in _TEMP_EXACT or name.startswith("."):
        return True
    if any(name.startswith(p) or lower.startswith(p) for p in _TEMP_PREFIXES) or any(lower.endswith(s) for s in _TEMP_SUFFIXES):
        return True
    return path.suffix.lower() not in SUPPORTED_EXTENSIONS


class FolderInboxTransport:
    """标准办公文件夹插座：严格区分只读持续同步镜像目录（office-mirror）与一次性投递暂存目录（office-drop）。"""

    def __init__(self, *, mirror_root: Path, drop_root: Path, state_db: Path) -> None:
        self.mirror_root, self.drop_root, self.state_db = Path(mirror_root), Path(drop_root), Path(state_db)

    async def scan_mirror(self, profile: OfficeArchiveProfile, erp, *, services, apply: bool = True) -> list[dict]:
        if not self.mirror_root.is_dir():
            return []
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        work = []
        for src in sorted(p for p in self.mirror_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for fp in sorted(src.rglob("*")):
                if not fp.is_file() or fp.is_symlink() or is_ignored_sync_temp_file(fp):
                    continue
                if any(part.startswith(".") for part in fp.relative_to(src).parts[:-1]):
                    continue
                with fp.open("rb") as fh:
                    digest = hashlib.file_digest(fh, "sha256").hexdigest()
                work.append({"digest": digest, "path": fp, "archive_path": str(fp), "label": src.name, "windows_path": str(fp.relative_to(src))})
        if not work:
            return []
        with closing(sqlite3.connect(self.state_db if apply else ":memory:")) as state:
            _state_schema(state)
            return await _process(work, state, profile, erp, apply, services)

    async def ingest_drop_batch(self, files: list[tuple[str, bytes]], profile: OfficeArchiveProfile, erp, *, services, label: str = "网页投递") -> list[dict]:
        import shutil
        import uuid

        self.drop_root.mkdir(parents=True, exist_ok=True)
        self.state_db.parent.mkdir(parents=True, exist_ok=True)
        batch_dir = self.drop_root / f"drop-{uuid.uuid4().hex[:12]}"
        batch_dir.mkdir(parents=True, exist_ok=True)
        try:
            work = []
            for idx, (raw_name, content) in enumerate(files):
                clean_rel = "/".join(p for p in Path(str(raw_name or f"file-{idx}")).parts if p not in ("", ".", "..", "/"))
                slot_dir = batch_dir / f"{idx:03d}"
                target = slot_dir / (Path(clean_rel).name or f"file-{idx}")
                if is_ignored_sync_temp_file(target) or not content:
                    continue
                slot_dir.mkdir(parents=True, exist_ok=True)
                tmp = target.with_suffix(target.suffix + ".partial")
                tmp.write_bytes(content)
                tmp.replace(target)
                work.append({"digest": hashlib.sha256(content).hexdigest(), "path": target, "archive_path": str(target),
                             "label": label, "windows_path": clean_rel or target.name})
            if not work:
                return []
            with closing(sqlite3.connect(self.state_db)) as state:
                _state_schema(state)
                return await _process(work, state, profile, erp, True, services)
        finally:
            shutil.rmtree(batch_dir, ignore_errors=True)


class SourceOffline(Exception):
    """The configured source cannot currently produce an interactive inventory."""
