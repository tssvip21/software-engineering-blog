import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from deploy.source_files import application_files


class DeploymentSourceTests(TestCase):
    def test_packages_runtime_data_and_font_licenses_but_excludes_local_files(self):
        included = {
            Path("care/data/breeds.json"), Path("config/settings.py"),
            Path("templates/care/cover.html"), Path("static/care/fonts/Manrope-OFL.txt"),
            Path("static/care/fonts/Pretendard-OFL.txt"), Path("static/care/brand/logo.svg"),
        }
        local_only = {
            Path("config/.env"), Path("care/data/local.sqlite3"),
            Path("static/care/client_secret.json"), Path("config/signing.key"),
            Path("care/__pycache__/models.pyc"),
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for name in included | local_only:
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            self.assertEqual(set(application_files(root)), included)

    def test_cache_versions_match_browser_files(self):
        root = Path(__file__).resolve().parents[2]
        # Hash line endings as they appear in source control, including on Windows.
        layouts = {
            "cover.html": ("cover-a.css", "trial.js"),
            "layout_desktop.html": (
                "petnote.css", "app.js", "trial.js", "taily.js", "module-editor.js", "record-actions.js",
                "today-records.js", "input-dialog.js", "workspace.js",
            ),
            "layout_mobile.html": ("pn-mobile.css",),
            "statistics/vet_print.html": ("app.js", "vet-report.js"),
        }
        for template, assets in layouts.items():
            markup = (root / "templates/care" / template).read_text(encoding="utf-8")
            tags = re.findall(r"""{%\s*static\s+['"]care/([^'"]+)['"]\s*%}([^'"]*)""", markup)
            for name in assets:
                with self.subTest(template=template, name=name):
                    raw = (root / "static/care" / name).read_bytes().replace(b"\r\n", b"\n")
                    version = sha256(raw).hexdigest()[:12]
                    self.assertEqual({query for path, query in tags if path == name}, {"?v=" + version})
