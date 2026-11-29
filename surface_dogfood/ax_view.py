"""Benchmark-only compact, paginated projection of native Surface AX evidence."""

from collections import deque
import json
from pathlib import Path
from time import perf_counter_ns

from .adapters import Surface, encoded

ACTIONS = {"link": "a", "button": "button", "textbox": "input"}
STRUCTURE = {"heading", "row", "cell", "columnheader", "rowheader", "listitem", "status", "alert", "textbox", "checkbox", "combobox"}
RAW_PAGE_BYTES = 11_000


class AxView:
    def __init__(self, config):
        self.surface = Surface(config)
        self.ledger = Path(config["output"]) / "native-tools.jsonl"
        self.generation = 0
        self.targets = {}
        self.exposed = set()
        self.pending = deque()
        self.next = None
        self.more = False
        self.coverage = {}
        self.seen = set()
        self.labeled = set()
        self.representation = "ax"
        self.operation = {"kind": "overview"}

    def native(self, command):
        start = perf_counter_ns()
        result = None
        try:
            result = self.surface.command(command)
        except Exception as failure:
            result = {"error": str(failure)}
            raise
        finally:
            elapsed = perf_counter_ns() - start
            with self.ledger.open("a") as log:
                log.write(encoded({"command": command, "result": result, "elapsed_ns": elapsed}) + "\n")
        return result

    def read(self, operation):
        return self.native({"op": "read", "request": {"operation": operation,
                           "budget": {"bytes": RAW_PAGE_BYTES, "items": 40}}})["data"]

    def start(self, operation):
        self.generation += 1
        self.targets.clear()
        self.exposed.clear()
        self.pending.clear()
        self.next = None
        self.more = True
        self.operation = operation
        self.seen.clear()
        self.labeled.clear()
        self.native({"op": "observe", "representation": self.representation})

    def project(self, entry):
        role = entry.get("label")
        name = (entry.get("preview") or "").strip()
        if not name or role not in ACTIONS.keys() | STRUCTURE | {"StaticText"}:
            return None
        if role == "StaticText" and (name in self.labeled):
            return None
        if role != "StaticText":
            self.labeled.add(name)
        if role not in ACTIONS and (role, name) in self.seen:
            return None
        self.seen.add((role, name))
        row = {"role": role, "name": name[:240]}
        if len(name) > 240:
            row["truncated"] = True
        if role in ACTIONS and len(name) <= 240:
            handle = f"{self.generation}:{len(self.targets) + 1}"
            self.targets[handle] = (role, name)
            row["id"] = handle
        return row

    def page(self, limit, byte_limit):
        visible = []
        # Bound internal work even when most entries are filtered out.
        for _ in range(4):
            if len(self.pending) >= limit or not self.more:
                break
            request = {"operation": self.operation, "budget": {"bytes": RAW_PAGE_BYTES, "items": 40},
                       "continuation": self.next}
            data = self.native({"op": "read_view", "representation": self.representation, "request": request})["data"]
            self.coverage = data["coverage"]
            for entry in data["entries"]:
                if row := self.project(entry):
                    self.pending.append(row)
            self.next = data["next"]
            self.more = self.next is not None
        while self.pending and len(visible) < limit:
            candidate = [*visible, self.pending[0]]
            if len(encoded(candidate).encode()) > byte_limit - 256:
                break
            visible.append(self.pending.popleft())
        self.exposed.update(row["id"] for row in visible if "id" in row)
        return {"items": visible, "more": bool(self.pending or self.more), "view": self.generation,
                "coverage": self.coverage}

    def resolve(self, target):
        role, name = self.targets[target]
        self.native({"op": "refresh"})
        if role == "textbox":
            result = self.read({"kind": "overview"})
        else:
            result = self.read({"kind": "search", "query": name})
        if result["next"] or not result["coverage"]["complete"]:
            raise ValueError("DOM target search is incomplete; no action dispatched")
        if role == "textbox":
            matches = {}
            for entry in result["entries"]:
                if entry["label"] != "input":
                    continue
                ref = entry["reference"]
                node = self.read({"kind": "inspect", "reference": ref})
                if node["next"]:
                    raise ValueError("DOM input attributes were incomplete; no action dispatched")
                attrs = json.loads(node["content"]).get("attributes", [])
                if any(a["name"] == "aria-label" and a["value"] == name for a in attrs):
                    matches[ref["address"]] = ref
        else:
            matches = self.dom_matches(result, ACTIONS[role], exact=name)
        if len(matches) != 1:
            raise ValueError("Target could not be uniquely resolved in the current DOM; no action dispatched")
        focused = self.native({"op": "focus_evidence", "reference": next(iter(matches.values()))})
        return focused["cursor"]["position"]["focus"]

    def dom_matches(self, result, tag, exact=None):
        matches = {}
        seen = set()
        for entry in result["entries"]:
            if exact is not None and entry["preview"].strip() != exact:
                continue
            reference = entry["reference"]
            if entry["label"] == tag:
                matches[reference["address"]] = reference
                continue
            if exact is not None and entry["label"] != "text":
                continue
            for _ in range(8):
                if reference is None or reference["address"] in seen:
                    break
                seen.add(reference["address"])
                detail = self.read({"kind": "inspect", "reference": reference})
                if detail.get("next"):
                    break
                if json.loads(detail["content"]).get("tag_name") == tag:
                    matches[reference["address"]] = reference
                    break
                reference = self.read({"kind": "parent", "reference": reference})
        return matches

    def dom_search(self, command, limit, byte_limit):
        tags = {"row": "tr", "link": "a", "button": "button"}
        scope = command["scope"]
        if scope not in tags:
            raise ValueError("DOM scope must be row, link, or button")
        self.native({"op": "refresh"})
        data = self.read({"kind": "search", "query": command["query"]})
        candidates = self.dom_matches(data, tags[scope])
        rows = []
        for reference in list(candidates.values())[:limit]:
            children = self.read({"kind": "expand", "reference": reference})
            row = " | ".join((entry.get("preview") or "").strip() for entry in children["entries"])
            if len(encoded([*rows, row]).encode()) > byte_limit - 256:
                break
            rows.append(row)
        return {"items": rows, "coverage": data["coverage"], "more": bool(data["next"]) or len(rows) < len(candidates)}

    def command(self, command):
        op = command["op"]
        limit = command.get("items", 20)
        byte_limit = command.get("bytes", 2400)
        if type(limit) is not int or not 1 <= limit <= 40:
            raise ValueError("items must be an integer from 1 to 40")
        if type(byte_limit) is not int or not 1600 <= byte_limit <= 8000:
            raise ValueError("bytes must be an integer from 1600 to 8000")
        if op == "dom_search":
            return self.dom_search(command, limit, byte_limit)
        if op in {"snapshot", "search"}:
            operation = {"kind": "search", "query": command["query"]} if op == "search" else {"kind": "overview"}
            self.start(operation)
            return self.page(limit, byte_limit)
        if op == "next":
            if type(command.get("view")) is not int or command["view"] != self.generation or not self.generation:
                raise ValueError("Pass the current view to continue its page")
            return self.page(limit, byte_limit)
        if op == "wait":
            result = self.native({"op": "wait", "text": command["text"], "present": command.get("present", True)})
            self.start({"kind": "overview"})
            return {"condition": result.get("condition"), **self.page(limit, byte_limit)}
        if op in {"click", "fill"}:
            if command["target"] not in self.exposed:
                raise ValueError("Target was not exposed in this view or is stale")
            role, name = self.targets[command["target"]]
            if (op == "fill") != (role == "textbox"):
                raise ValueError("Use fill for a textbox and click for a link or button")
            reference = self.resolve(command["target"])
            if op == "fill":
                result = self.native({"op": "fill", "reference": reference, "text": command["text"]})
            else:
                expectation = {"kind": "text", "text": command["expect"], "present": True} if command.get("expect") else {"kind": "navigation"}
                result = self.native({"op": "click", "reference": reference,
                                      "target": {"query": name, "tag": ACTIONS[role]}, "expect": expectation})
        elif op == "navigate":
            root = self.native({"op": "describe"})["root"]
            focused = self.native({"op": "focus_evidence", "reference": root})
            result = self.native({"op": "navigate", "reference": focused["cursor"]["position"]["focus"], "url": command["url"]})
        else:
            raise ValueError(f"Unknown compact AX operation: {op}")
        self.targets.clear()
        receipt = result.get("receipt", {})
        status = {key: receipt[key] for key in ("status", "dispatched", "note") if key in receipt}
        try:
            self.start({"kind": "overview"})
            return {"receipt": status, **self.page(limit, byte_limit)}
        except Exception as error:
            return {"receipt": status, "observation_error": str(error)}

    def close(self):
        self.surface.close()
