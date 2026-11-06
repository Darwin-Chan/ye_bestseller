import unittest
from pathlib import Path

from bestseller_monitor.fixture import load_fixture
from bestseller_monitor.fixture_analysis import FixtureAnalysisService, FixtureWriteForbidden


FIXTURE = Path(__file__).resolve().parent.parent / ".scratch" / "tool-output" / "sku-ui-test-fixture-20261101"


class FixtureAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.service = FixtureAnalysisService(load_fixture(FIXTURE))

    def test_fixed_data_and_metadata_survive_arbitrary_dates(self):
        first = self.service.start("2020-01-01", "2020-01-02")
        second = self.service.start("2030-05-01", "2030-05-20")
        self.assertEqual(len(first["members"]), 600)
        self.assertEqual(len(second["members"]), 600)
        self.assertEqual(self.service.settings()["candidate_set_count"], 34)
        self.assertEqual(set(self.service.settings()["incomplete_candidate_sets"]),
                         {"SET-020", "SET-022", "SET-027", "SET-032", "SET-033"})

    def test_manual_and_model_state_are_independent_and_replay_is_local(self):
        snapshot = self.service.start("2026-10-24", "2026-10-25")
        self.assertEqual(sum(group["confirmed"] for group in snapshot["groups"]), 305)
        changed = self.service.withdraw(snapshot["id"], snapshot["groups"][0]["id"])
        self.assertLess(sum(group["confirmed"] for group in changed["groups"]), 305)
        replay = self.service.retry_matching_job(snapshot["id"])
        self.assertEqual(replay["state"], "ready")
        restored = self.service.get(snapshot["id"])
        self.assertEqual(len(restored["members"]), 600)
        self.assertEqual(restored["fixture_state"], "model-replay")
        self.assertFalse(any(group.get("manual_membership") for group in restored["groups"]))

    def test_missing_observations_remain_missing(self):
        snapshot = self.service.start("2026-09-01", "2026-10-31")
        self.assertTrue(any(not member["points"] for member in snapshot["members"]))
        self.assertTrue(any(member["page_observation_missing"] and member["stock"] is None
                            and member["price"] is None for member in snapshot["members"]))
        self.assertTrue(any(not member["page_observation_missing"] and member["page_observation"]
                            for member in snapshot["members"]))

    def test_writes_are_forbidden(self):
        snapshot = self.service.start("2026-10-24", "2026-10-25")
        for method, args in ((self.service.save_draft, (snapshot["id"],)),
                             (self.service.save_and_view, (snapshot["id"],)),
                             (self.service.discard, (snapshot["id"],)),
                             (self.service.export, (snapshot["id"], "<!doctype html>"))):
            with self.assertRaises(FixtureWriteForbidden):
                method(*args)


if __name__ == "__main__":
    unittest.main()
