import json
import shutil
import tempfile
import unittest
from pathlib import Path

from bestseller_monitor.fixture import FixtureValidationError, load_fixture


FIXTURE = Path(__file__).resolve().parent.parent / ".scratch" / "tool-output" / "sku-ui-test-fixture-20261101"


class FixtureLoaderTests(unittest.TestCase):
    def test_real_fixture_is_read_only_and_validated(self):
        bundle = load_fixture(FIXTURE)
        self.assertEqual(bundle.fixture_id, "sku-ui-test-fixture-20261101")
        self.assertEqual(len(bundle.page_snapshot["sku_records"]), 600)
        self.assertEqual(len(bundle.model_state["sets"]), 34)
        self.assertEqual(len(bundle.manual_groups["groups"]), 305)

    def test_missing_file_fails_without_fallback(self):
        with tempfile.TemporaryDirectory(dir=FIXTURE.parent) as tmp:
            root = Path(tmp) / "fixture"
            shutil.copytree(FIXTURE, root)
            (root / "data" / "page-snapshot.json").unlink()
            with self.assertRaisesRegex(FixtureValidationError, "page-snapshot.json"):
                load_fixture(root)

    def test_checksum_failure_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=FIXTURE.parent) as tmp:
            root = Path(tmp) / "fixture"
            shutil.copytree(FIXTURE, root)
            path = root / "data" / "page-snapshot.json"
            value = json.loads(path.read_text(encoding="utf-8"))
            value["sku_records"][0]["product"]["product_name"] += " changed"
            path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
            with self.assertRaisesRegex(FixtureValidationError, "checksum"):
                load_fixture(root)

    def test_asset_path_rejects_traversal(self):
        bundle = load_fixture(FIXTURE)
        with self.assertRaises(FixtureValidationError):
            bundle.asset_path("../fixture-manifest.json")


if __name__ == "__main__":
    unittest.main()
