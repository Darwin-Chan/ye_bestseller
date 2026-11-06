import unittest
from pathlib import Path
from unittest.mock import patch

import fixture_analyze


class FixtureLauncherTests(unittest.TestCase):
    def test_invalid_fixture_returns_nonzero_without_formal_entry(self):
        with patch.object(fixture_analyze, "_open_window") as window:
            code = fixture_analyze.main(["--fixture", str(Path("does-not-exist")), "--serve"])
        self.assertEqual(code, 2)
        window.assert_not_called()


if __name__ == "__main__":
    unittest.main()
