"""Back up local SQLite safely, or restore offline after validating a backup."""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def verify_snapshot(path, *, preserve_for_repair=False):
    # Inspect only the bytes that will be copied. An adjacent WAL from another
    # database must never contribute rows to the verification of this snapshot.
    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as check:
        if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("백업 DB 무결성 검사에 실패했습니다.")
        broken_link = check.execute("PRAGMA foreign_key_check").fetchone() is not None
    if broken_link and not preserve_for_repair:
        raise ValueError("백업 DB의 외래키 연결이 끊어져 있습니다.")
    return broken_link


def create_backup(database, target, stamp, *, preserve_for_repair=False):
    if target.exists() or target.with_suffix(".json").exists():
        raise ValueError("같은 이름의 백업 또는 검증 파일이 이미 있습니다.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".backup-", suffix=".sqlite3", delete=False) as handle:
        temporary = Path(handle.name)
    published = None
    metadata = None
    try:
        with (
            closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as source,
            closing(sqlite3.connect(temporary)) as destination,
        ):
            source.backup(destination)
        repair_only = verify_snapshot(temporary, preserve_for_repair=preserve_for_repair)
        if repair_only:
            target = target.with_suffix(".repair-only.sqlite3")
        info = {"database": database.name, "sha256": digest(temporary), "created_utc": stamp}
        if repair_only:
            info["repair_only"] = True
        sidecar = target.with_suffix(".json")
        if sidecar.exists():
            raise ValueError("같은 이름의 백업 검증 파일이 이미 있습니다.")
        # Reserve both names exclusively. A collision or a failed write may
        # clean up only files created by this invocation.
        with target.open("xb"):
            published = target
        os.replace(temporary, target)
        with sidecar.open("x", encoding="utf-8") as output:
            metadata = sidecar
            json.dump(info, output, indent=2)
        return target
    except Exception:
        if metadata is not None:
            metadata.unlink(missing_ok=True)
        if published is not None:
            published.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)


def restore_backup(source, database, backups, stamp):
    metadata = source.with_suffix(".json")
    if not source.is_file() or not metadata.is_file():
        raise ValueError("백업 DB와 같은 이름의 JSON 검증 파일이 필요합니다.")
    info = json.loads(metadata.read_text(encoding="utf-8"))
    if not isinstance(info, dict) or info.get("database") != database.name:
        raise ValueError("백업 종류가 일치하지 않습니다.")
    if info.get("repair_only"):
        raise ValueError("외래키 복구용으로 보존한 사본입니다. 자료 연결을 복구하고 새 백업을 만드세요.")
    database.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=database.parent, prefix=".restore-", suffix=".sqlite3", delete=False) as handle:
        temporary = Path(handle.name)
    safety = None
    try:
        shutil.copyfile(source, temporary)
        if digest(temporary) != info.get("sha256"):
            raise ValueError("복원용 복사본의 SHA-256이 일치하지 않습니다.")
        verify_snapshot(temporary)
        if database.exists():
            # A structurally readable target with an orphan can still be
            # recovered from a healthy backup. Preserve its original data separately.
            safety = create_backup(database, backups / f"{database.stem}-before-restore-{stamp}.sqlite3",
                                   stamp, preserve_for_repair=True)
        os.replace(temporary, database)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(database) + suffix).unlink(missing_ok=True)
        return safety
    finally:
        temporary.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="기본 로컬 시연 DB를 백업")
    parser.add_argument("--profile", help="run_local.py --demo --profile과 같은 시연 이름")
    parser.add_argument("--restore", type=Path)
    parser.add_argument("--confirm-stopped", action="store_true", help="복원 대상 서버를 종료했음을 확인")
    args = parser.parse_args(argv)
    from dotenv import load_dotenv

    from scripts.run_local import PROFILE_PATTERN

    if args.profile is not None and (not args.demo or not PROFILE_PATTERN.fullmatch(args.profile)):
        parser.error("--profile은 --demo와 함께 유효한 시연 이름으로 지정하세요.")
    load_dotenv(ROOT / ".env", override=False)
    if args.demo:
        data = ROOT / "tmp" / ("local-demo" if args.profile is None else f"previews/{args.profile}")
    else:
        if os.environ.get("POSTGRES_HOST") or os.environ.get("VERCEL") == "1":
            parser.error("이 도구는 SQLite 전용입니다. PostgreSQL 백업 도구를 사용하세요.")
        data = Path(os.environ.get("CARE_DATA_DIR", str(ROOT / "data")))
    database = (data / ("demo.sqlite3" if args.demo else "care.sqlite3")).resolve()
    backups = ROOT / "backups"
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    if args.restore and not args.confirm_stopped:
        parser.error("먼저 복원 대상 서버를 종료한 뒤 --confirm-stopped를 명시하세요.")
    try:
        if args.restore:
            safety = restore_backup(args.restore.resolve(), database, backups, stamp)
            if safety and safety.name.endswith(".repair-only.sqlite3"):
                print("기존 대상의 외래키 복구용 사본:", safety, file=sys.stderr)
            print("RESTORED", database)
        else:
            if not database.is_file():
                parser.error("백업할 DB가 없습니다.")
            target = backups / f"{database.stem}-{stamp}.sqlite3"
            create_backup(database, target, stamp)
            print("BACKUP_OK", target)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
