"""Backup publication, relocation and failed-write cleanup."""
import concurrent.futures
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]


@unittest.skipIf(os.name == "nt", "POSIX shell and permissions are exercised on Linux.")
class BackupPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.app = self.root / "app"
        scripts = self.app / "deploy/backup"
        scripts.mkdir(parents=True)
        for name in ("backup-common.sh", "backup-postgres.sh", "verify-backup.sh"):
            shutil.copy2(ROOT / "deploy/backup" / name, scripts / name)
        (self.app / "compose.production.yaml").write_text("services: {}\n")
        envfile = self.root / "runtime.env"
        envfile.touch()
        binary = self.root / "bin"
        binary.mkdir()
        docker = binary / "docker"
        docker.write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$TEST_DOCKER_LOG"
case "$*" in
  *pg_dump*) if [ "$TEST_FAIL_DUMP" = 1 ]; then printf 'partial'; exit 1; fi; printf 'PGDMP-test'; sleep 0.1 ;;
  *'printenv POSTGRES_USER'*) printf 'petnote\\n' ;;
  *pg_restore*) cat >/dev/null ;;
esac
""")
        docker.chmod(0o700)
        self.backups = self.root / "backups"
        self.log = self.root / "commands.log"
        self.env = dict(os.environ, PATH=str(binary) + os.pathsep + os.environ["PATH"],
                        PETNOTE_COMPOSE_PROJECT="petnote-local-backup-test",
                        PETNOTE_ENV_FILE=str(envfile), PETNOTE_BACKUP_DIR=str(self.backups),
                        TEST_DOCKER_LOG=str(self.log), TEST_FAIL_DUMP="0")

    def execute(self, name, env=None):
        return subprocess.run(["bash", str(self.app / "deploy/backup" / name)],
                              env=env or self.env, capture_output=True, timeout=20)

    def test_overlapping_backups_publish_two_private_valid_pairs(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.execute("backup-postgres.sh"), range(2)))
        self.assertTrue(all(result.returncode == 0 for result in results))
        dumps = list(self.backups.glob("*.dump"))
        self.assertEqual(len(dumps), 2)
        self.assertFalse(list(self.backups.glob("*.partial")))
        for dump in dumps:
            self.assertEqual(dump.stat().st_mode & 0o777, 0o600)
            self.assertTrue(dump.with_suffix(".dump.sha256").is_file())
        self.assertEqual(self.execute("verify-backup.sh").returncode, 0)

    def test_checksum_pair_can_be_moved_to_another_directory(self):
        self.assertEqual(self.execute("backup-postgres.sh").returncode, 0)
        relocated = self.root / "relocated"
        shutil.move(self.backups, relocated)
        result = self.execute("verify-backup.sh",
                              self.env | {"PETNOTE_BACKUP_DIR": str(relocated)})
        self.assertEqual(result.returncode, 0, result.stderr.decode())

    def test_corrupt_archive_is_rejected_before_creating_restore_database(self):
        self.assertEqual(self.execute("backup-postgres.sh").returncode, 0)
        next(self.backups.glob("*.dump")).write_bytes(b"corrupted")
        previous = self.log.read_bytes()
        self.assertNotEqual(self.execute("verify-backup.sh").returncode, 0)
        self.assertEqual(self.log.read_bytes(), previous)

    def test_failed_dump_does_not_publish_or_leave_partial_files(self):
        self.assertNotEqual(self.execute("backup-postgres.sh",
                                        self.env | {"TEST_FAIL_DUMP": "1"}).returncode, 0)
        self.assertEqual(list(self.backups.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
