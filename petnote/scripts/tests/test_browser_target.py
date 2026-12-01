"""Keep Compose browser tests confined to an explicitly isolated local demo."""
import importlib.util
import runpy
import socket
import sys
import tempfile
import types
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

ROOT = next(parent for parent in Path(__file__).resolve().parents if (parent / "manage.py").is_file())
SPEC = importlib.util.spec_from_file_location("compose_browser_qa", ROOT / "scripts" / "qa" / "verify_petnote_browser.py")
QA = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(QA)


class BrowserTargetTests(unittest.TestCase):
    def test_explicit_loopback_origins_are_allowed(self):
        for origin in ("http://127.0.0.1:18096", "http://localhost:18096/", "http://[::1]:18096"):
            with self.subTest(origin=origin):
                self.assertEqual(QA.local_target(origin, "petnote-maintenance-qa"), origin.rstrip("/"))

    def test_remote_and_ambiguous_origins_are_rejected_before_docker(self):
        for origin in (
            "https://example.com:443", "http://example.com:18096",
            "http://0.0.0.0:18096", "http://127.0.0.2:18096",
            "https://127.0.0.1:18096", "http://127.0.0.1",
            "http://127.0.0.1:0", "http://127.0.0.1:99999",
            "http://127.0.0.1:18096/path", "http://127.0.0.1:18096?target=x",
            "http://127.0.0.1:18096#fragment", "http://user@127.0.0.1:18096",
        ):
            with self.subTest(origin=origin), patch.object(QA.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    QA.qa_backend(origin, "petnote-maintenance-qa")
                run.assert_not_called()

    def test_ordinary_and_production_projects_are_rejected(self):
        for project in ("petnote-local", "petnote-production", "other-qa", "petnote-local-qa;echo test"):
            with self.subTest(project=project), patch.object(QA.subprocess, "run") as run:
                with self.assertRaises(ValueError):
                    QA.qa_backend("http://127.0.0.1:18096", project)
                run.assert_not_called()


class LegacyBrowserEntryTests(unittest.TestCase):
    def test_compatibility_commands_keep_settings_and_exit_status(self):
        cases = (
            ("verify_studio_flows.py", "verify_module_statistics_flows",
             {"phase": "phase5-round2", "port": 8024}),
            ("verify_dashboard_flows.py", "verify_module_statistics_flows",
             {"phase": "phase5", "port": 8020, "drag_edge": True}),
            ("verify_studio_firefox.py", "verify_module_statistics_firefox",
             {"phase": "phase5-round2", "default_port": 8021}),
        )
        for filename, module_name, settings in cases:
            module = types.ModuleType(module_name)
            module.main = Mock(return_value=7)
            with self.subTest(command=filename), patch.dict(sys.modules, {module_name: module}):
                with self.assertRaises(SystemExit) as stopped:
                    runpy.run_path(str(ROOT / "scripts" / "qa" / "legacy" / filename), run_name="__main__")
                self.assertEqual(stopped.exception.code, 7)
                module.main.assert_called_once_with(**settings)

    def test_shared_flow_refuses_an_occupied_port_before_copy_or_start(self):
        legacy = ROOT / "scripts" / "qa" / "legacy"
        spec = importlib.util.spec_from_file_location("legacy_flow_guard", legacy / "verify_module_statistics_flows.py")
        module = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", [str(legacy), *sys.path]):
            spec.loader.exec_module(module)
        with tempfile.TemporaryDirectory() as temporary, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            with patch.object(module, "ROOT", Path(temporary)), patch.object(module.subprocess, "Popen") as start:
                with self.assertRaisesRegex(RuntimeError, "Port occupied"):
                    module.main(port=port)
                start.assert_not_called()
                self.assertEqual(list(Path(temporary).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
