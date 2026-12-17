import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from django.template.loader import get_template

from deploy.source_files import application_files


class DeploymentSourceTests(TestCase):
    def test_packages_runtime_data_and_font_licenses_but_excludes_local_files(self):
        included = {
            Path("care/data/breeds.json"), Path("config/settings.py"),
            Path("templates/care/public/cover.html"), Path("static/care/fonts/Manrope-OFL.txt"),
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
            "public/cover.html": ("public/cover-a.css", "public/trial.js"),
            "layout_desktop.html": (
                "shell/petnote.css", "shell/app.js", "public/trial.js", "workspace/taily.js", "workspace/module-editor.js", "workspace/record-actions.js",
                "workspace/today-records.js", "workspace/input-dialog.js", "workspace/workspace.js",
            ),
            "layout_mobile.html": ("shell/pn-mobile.css",),
            "statistics/overview.html": ("statistics/integrated.css", "statistics/overview-board.css"),
            "statistics/vet_print.html": ("shell/app.js", "statistics/vet-report.js"),
        }
        for template, assets in layouts.items():
            markup = (root / "templates/care" / template).read_text(encoding="utf-8")
            tags = re.findall(r"""{%\s*static\s+['"]care/([^'"]+)['"]\s*%}([^'"]*)""", markup)
            for name in assets:
                with self.subTest(template=template, name=name):
                    raw = (root / "static/care" / name).read_bytes().replace(b"\r\n", b"\n")
                    version = sha256(raw).hexdigest()[:12]
                    self.assertEqual({query for path, query in tags if path == name}, {"?v=" + version})

    def test_layout_references_exist_in_the_deployment_package(self):
        root = Path(__file__).resolve().parents[2]
        packaged = {name.as_posix() for name in application_files(root)}
        templates = sorted(name for name in packaged if name.startswith("templates/care/"))
        sources = templates + sorted(
            name for name in packaged if name.startswith("care/views/") and name.endswith(".py")
        )
        template_names = re.compile(r"""['"](care/[^'"\s]+\.html)['"]""")
        static_tag = re.compile(r"""{%\s*static\s+['"]([^'"]+)['"]""")
        css_url = re.compile(r"""\burl\(\s*['"]?([^\s'")]+)""")
        for path in templates:
            with self.subTest(template=path):
                get_template(path.removeprefix("templates/"))
        for path in sources:
            text = (root / path).read_text(encoding="utf-8")
            for name in template_names.findall(text):
                self.assertIn("templates/" + name, packaged, path)
            for asset in static_tag.findall(text):
                self.assertIn("static/" + asset, packaged, path)
        for path in sorted(name for name in packaged if name.endswith(".css")):
            css = root / path
            for name in css_url.findall(css.read_text(encoding="utf-8")):
                if name.startswith(("#", "data:", "http:", "https:", "//")):
                    continue
                asset = name.split("?", 1)[0].split("#", 1)[0]
                target = (root / asset.lstrip("/")) if asset.startswith("/") else css.parent / asset
                relative = target.resolve().relative_to(root).as_posix()
                self.assertIn(relative, packaged, path)
