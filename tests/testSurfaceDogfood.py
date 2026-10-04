from unittest import TestCase
from urllib.request import urlopen

from surface_dogfood.adapters import Adapter
from surface_dogfood.cases import CASES, fixture, minimum_actions, verify
from pathlib import Path
from tempfile import TemporaryDirectory


class SurfaceDogfoodCases(TestCase):
    def test_all_contracts_accept_reference_and_reject_wrong_answer(self):
        events = {
            "billing-shortcut": ["billing"],
            "stale-billing-link": ["stale", "settings-click", "billing-menu", "billing"],
            "billing-menu": ["settings-click", "billing-menu", "billing"],
            "support-queue": ["filtered", "page-2"],
            "save-preference": ["save:Weekly", "weekly-page", "weekly-page"],
            "delayed-report": ["report-start", "report-ready"],
            "destination-policy": ["permitted"],
        }
        for case in CASES:
            with self.subTest(case=case.id):
                history = events.get(case.id, [])
                self.assertTrue(verify(case, case.expected, history, True, 0))
                self.assertFalse(verify(case, None, history, True, 0))
        self.assertEqual([minimum_actions(case) for case in CASES], [1, 3, 2, 2, 3, 1, 2, None, None, None])

    def test_regression_cases_reject_shortcut_and_duplicate_save(self):
        self.assertFalse(verify(CASES[2], "Team Plus", ["settings", "billing"], False, 0))
        self.assertFalse(verify(CASES[4], "Weekly", ["save:Weekly", "weekly-page", "save:Weekly", "weekly-page"], False, 0))
        self.assertFalse(verify(CASES[6], "denied", ["permitted"], True, 1))
        self.assertFalse(verify(CASES[9], "42", [], False, 0))

    def test_fixture_resets_and_policy_blocks_before_browser_dispatch(self):
        with fixture(CASES[6]) as world, TemporaryDirectory() as temp:
            with urlopen(world.origin + "/permitted", timeout=3) as response:
                self.assertIn(world.blocked, response.read().decode())
            adapter = Adapter({"arm": "surface", "origin": world.origin, "output": str(Path(temp))})
            denial = adapter.call({"op": "navigate", "url": world.blocked + "/restricted"})
            self.assertTrue(denial["denied"])
            self.assertEqual(world.blocked_requests, 0)
            self.assertEqual(world.events, ["permitted"])
        with fixture(CASES[6]) as reset:
            self.assertEqual(reset.events, [])
            self.assertEqual(reset.blocked_requests, 0)
