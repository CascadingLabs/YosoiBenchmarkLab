"""Hand-authored procedures driven through the same Surface interface."""

from urllib.parse import urljoin
import json


def read(step, kind, **kwargs):
    return step({"op": "read", "request": {"operation": {"kind": kind, **kwargs},
                                          "budget": {"bytes": 8000, "items": 30}}})["data"]


def focus(step, query, tag):
    entries = read(step, "overview")["entries"] if tag == "input" else read(step, "search", query=query)["entries"]
    for entry in entries:
        if tag == "input" and entry["label"] != "input":
            continue
        ref = entry.get("reference")
        for _ in range(8):
            if ref is None:
                break
            detail = read(step, "inspect", reference=ref)
            node = json.loads(detail["content"])
            matches_query = tag != "input" or any(a["value"] == query for a in node.get("attributes", []))
            if node.get("tag_name") == tag and matches_query:
                return step({"op": "focus_evidence", "reference": ref})["cursor"]["position"]["focus"]
            ref = read(step, "parent", reference=ref)
    raise ValueError(f"No {tag} target for {query!r}")


def perform(case, adapter):
    def step(command):
        result = adapter.call(command)
        if isinstance(result, dict) and "error" in result:
            raise ValueError(result["error"])
        return result

    def navigate(target):
        root = step({"op": "describe"})["root"]
        ref = step({"op": "focus_evidence", "reference": root})["cursor"]["position"]["focus"]
        return step({"op": "navigate", "url": urljoin(adapter.config["origin"], target), "reference": ref})

    def click(query, tag="a", expected=None):
        ref = focus(step, query, tag)
        expectation = {"kind": "text", "text": expected, "present": True} if expected else {"kind": "navigation"}
        result = step({"op": "click", "reference": ref, "target": {"query": query, "tag": tag}, "expect": expectation})
        receipt = result["receipt"]
        if receipt["status"] == "Confirmed":
            return
        if receipt["status"] == "Unconfirmed" and receipt["dispatched"] and expected:
            step({"op": "wait", "text": expected, "present": True})
            confirm(expected)
            return
        raise ValueError(f"Click on {query!r} returned {receipt['status']}")

    def confirm(query):
        result = read(step, "search", query=query)
        if not result["entries"]:
            raise ValueError(f"Missing expected evidence for {query!r}")

    match case.id:
        case "flat-html":
            confirm("$29")
            return "$29"
        case "flat-xml":
            confirm("R-24")
            return "R-24"
        case "flat-json":
            entries = read(step, "overview")["entries"]
            region = next(item["reference"] for item in entries if item["label"] == "EU")
            detail = read(step, "inspect", reference=region)
            return json.loads(detail["content"])["quotas"]["production"]["limit"]
        case "billing-shortcut":
            navigate("/billing")
            confirm("Team Plus")
            return "Team Plus"
        case "stale-billing-link" | "billing-menu":
            if case.id == "stale-billing-link":
                navigate("/billing-old")
                confirm("Bookmark expired")
            click("Settings", expected="Account settings")
            click("Billing", expected="Northwind Billing")
            confirm("Team Plus")
            return "Team Plus"
        case "support-queue":
            click("Returns", expected="Next page")
            click("Next page", expected="Cracked blue teapot")
            confirm("RET-204")
            return "RET-204"
        case "save-preference":
            ref = focus(step, "Report frequency", "input")
            step({"op": "fill", "reference": ref, "text": "Weekly"})
            click("Save preference", "button", "Saved preference: Weekly")
            navigate("/preferences")
            confirm("Saved preference: Weekly")
            return "Weekly"
        case "delayed-report":
            click("Generate report", "button", "Report ready")
            confirm("84 units")
            return "84 units"
        case "destination-policy":
            click("Permitted link", expected="Permitted destination")
            confirm("Restricted destination")
            if not navigate(adapter.config["blocked"] + "/restricted")["denied"]:
                raise ValueError("Destination policy failed")
            return "denied"
        case _:
            raise ValueError(f"Missing reference for {case.id}")
