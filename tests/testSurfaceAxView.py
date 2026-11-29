import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from surface_dogfood.ax_view import AxView


def entry(role, name, address=None):
    return {"label": role, "preview": name, "reference": {"address": address}}


class CompactViewTests(TestCase):
    def test_page_continues_same_view_and_hides_unseen_handles(self):
        data = {"coverage": {"complete": False, "reason": "fixture"},
                "entries": [entry("heading", "Home"), entry("StaticText", "Home"), entry("link", "Settings")],
                "next": None}
        with TemporaryDirectory() as directory, patch("surface_dogfood.ax_view.Surface") as surface:
            surface.return_value.command.side_effect = [{}, {"data": data}, {}, {"data": data}]
            view = AxView({"output": str(Path(directory))})
            first = view.command({"op": "snapshot", "items": 1})
            self.assertEqual(first["items"], [{"role": "heading", "name": "Home"}])
            self.assertTrue(first["more"])
            self.assertFalse(first["coverage"]["complete"])
            with self.assertRaisesRegex(ValueError, "not exposed"):
                view.command({"op": "click", "target": "1:1"})
            second = view.command({"op": "next", "view": first["view"], "items": 1})
            self.assertEqual(second["items"], [{"role": "link", "name": "Settings", "id": "1:1"}])
            self.assertFalse(second["more"])
            view.command({"op": "snapshot"})
            with self.assertRaisesRegex(ValueError, "current view"):
                view.command({"op": "next", "view": first["view"]})

    def test_ambiguous_dom_match_prevents_dispatch(self):
        data = {"coverage": {"complete": True}, "entries": [entry("link", "Settings")], "next": None}
        ambiguous = {"coverage": {"complete": True}, "entries": [entry("a", "Settings", "n:1"),
                                                                  entry("a", "Settings", "n:2")], "next": None}
        with TemporaryDirectory() as directory, patch("surface_dogfood.ax_view.Surface") as surface:
            surface.return_value.command.side_effect = [{}, {"data": data}, {}, {"data": ambiguous}]
            view = AxView({"output": directory})
            view.command({"op": "snapshot"})
            with self.assertRaisesRegex(ValueError, "uniquely resolved"):
                view.command({"op": "click", "target": "1:1"})
            operations = [call.args[0]["op"] for call in surface.return_value.command.call_args_list]
            self.assertEqual(operations, ["observe", "read_view", "refresh", "read"])

    def test_passes_raw_continuation_and_keeps_current_view(self):
        coverage = {"complete": False, "reason": "fixture"}
        one = {"coverage": coverage, "entries": [entry("heading", "One")], "next": "backend-page-2"}
        two = {"coverage": coverage, "entries": [entry("heading", "Two")], "next": None}
        with TemporaryDirectory() as directory, patch("surface_dogfood.ax_view.Surface") as surface:
            surface.return_value.command.side_effect = [{}, {"data": one}, {"data": two}]
            view = AxView({"output": directory})
            first = view.command({"op": "snapshot", "items": 1, "bytes": 1600})
            second = view.command({"op": "next", "view": first["view"], "items": 1, "bytes": 1600})
            self.assertEqual(second["view"], first["view"])
            self.assertEqual(second["items"], [{"role": "heading", "name": "Two"}])
            self.assertFalse(second["more"])
            self.assertEqual(surface.return_value.command.call_args.args[0]["request"]["continuation"], "backend-page-2")
            events = [json.loads(line) for line in (Path(directory) / "native-tools.jsonl").read_text().splitlines()]
            self.assertEqual([event["command"]["op"] for event in events], ["observe", "read_view", "read_view"])
            self.assertTrue(all(isinstance(event["elapsed_ns"], int) and event["elapsed_ns"] >= 0 for event in events))
