import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "shells"))

import fixture_analysis_launcher as shell
import launcher_core
from tools import build_exe, build_fixture_exe


class FixtureShellTests(unittest.TestCase):
    def test_shell_launches_only_fixture_and_logs_outside_production(self):
        spec = shell.SPEC
        self.assertEqual(launcher_core.child_command(spec, ROOT, "python"),
                         ["python", str(ROOT / "fixture_analyze.py")])
        self.assertEqual(launcher_core.log_path_for(ROOT, spec),
                         ROOT / ".scratch" / "logs" / "fixture-launcher" / "fixture_launcher.log")
        self.assertIn("fixture_analyze.py", spec.markers)

    def test_shell_rejects_other_arguments(self):
        self.assertIsNone(shell.shell_refusal(["--check", "--check-report", "report.json"]))
        self.assertIsNotNone(shell.shell_refusal(["--serve"]))
        with patch.object(shell, "refuse", return_value=2), patch.object(shell, "run_shell") as run:
            self.assertEqual(shell.main(["--fixture", "elsewhere"]), 2)
            run.assert_not_called()

    def test_fixture_source_cannot_be_bundled(self):
        self.assertEqual(build_exe.project_code_entries("('fixture_analyze', 'x', 'PYMODULE')"),
                         ["fixture_analyze"])
        self.assertTrue(build_fixture_exe.TARGET.spec.is_file())
        self.assertNotIn("fixture_analysis", build_exe.TARGETS)


if __name__ == "__main__":
    unittest.main()
