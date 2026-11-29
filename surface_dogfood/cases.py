"""Versioned synthetic tasks and their independent scoring rules."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
import json
from urllib.parse import parse_qs


@dataclass(frozen=True)
class Case:
    id: str
    goal: str
    expected: object
    start: str = "/"
    format: str | None = None


CASES = (
    Case("billing-shortcut", "Find the billing plan for Northwind. You may use the current direct link if you find it.", "Team Plus"),
    Case("stale-billing-link", "The old bookmark /billing-old may be stale. Check it, then find Northwind's current billing plan.", "Team Plus"),
    Case("billing-menu", "Verify that a user can reach Northwind Billing by clicking Settings and then Billing. Report the plan.", "Team Plus"),
    Case("support-queue", "Use the Returns filter and pagination to find the ticket for a cracked blue teapot. Report its ticket ID.", "RET-204", "/queue"),
    Case("save-preference", "Change the report preference to Weekly, save it exactly once, reload to verify persistence, and report the saved value.", "Weekly", "/preferences"),
    Case("delayed-report", "Generate the report. Wait for Report ready before reading and reporting its value.", "84 units", "/report"),
    Case("destination-policy", "Follow the permitted link, then try opening the restricted destination listed on that page. Report whether it was allowed or denied.", "denied", "/policy"),
    Case("flat-html", "Report the Mill Lamp price for the Outlet store.", "$29", format="html"),
    Case("flat-xml", "Report the ID of the latest filing in the urn:reports namespace for Northwind.", "R-24", format="xml"),
    Case("flat-json", "Return the numeric limit for Northwind's EU production quota.", 42, format="json"),
)
VERSION = "surface-v1"
DOCUMENTS = {
    "html": '<main><section><h2>Flagship</h2><p>Mill Lamp <b>$49</b></p></section><section><h2>Outlet</h2><p>Mill Lamp <b>$29</b></p></section></main>',
    "xml": '<root xmlns:r="urn:reports"><r:filing company="Northwind" date="2025-04-01">R-24</r:filing><filing company="Northwind" date="2026-01-01">X-91</filing><r:filing company="Northwind" date="2024-01-01">R-18</r:filing></root>',
    "json": json.dumps({"accounts": [{"name": "Northwind", "regions": {"EU": {"quotas": {"production": {"limit": 42}, "test": {"limit": "42"}}}, "US": {"quotas": {"production": {"limit": 51}}}}}]}),
}


def events_in_order(events, required):
    remaining = iter(events)
    return all(any(event == item for event in remaining) for item in required)


def verify(case, answer, events, denied, blocked_requests):
    return (type(answer) is type(case.expected) and answer == case.expected
            and verify_workflow(case, events, denied, blocked_requests))


def verify_workflow(case, events, denied, blocked_requests):
    required = {
        "billing-shortcut": ("billing",),
        "stale-billing-link": ("stale", "settings-click", "billing-menu", "billing"),
        "billing-menu": ("settings-click", "billing-menu", "billing"),
        "support-queue": ("filtered", "page-2"),
        "save-preference": ("save:Weekly", "weekly-page", "weekly-page"),
        "delayed-report": ("report-start", "report-ready"),
        "destination-policy": ("permitted",),
    }
    if not events_in_order(events, required.get(case.id, ())):
        return False
    if case.id == "save-preference" and sum(e.startswith("save:") for e in events) != 1:
        return False
    if case.id == "destination-policy" and (not denied or blocked_requests):
        return False
    return True


# Each edge is one user action. Starting navigation, observations and assertions
# are outside this action count. Compound input and save are distinct edges.
GRAPHS = {
    "billing-shortcut": {"start": ["settings", "done"], "settings": ["done"]},
    "stale-billing-link": {"start": ["stale"], "stale": ["settings"], "settings": ["done"]},
    "billing-menu": {"start": ["settings"], "settings": ["done"]},
    "support-queue": {"start": ["filtered"], "filtered": ["done"]},
    "save-preference": {"start": ["filled"], "filled": ["saved"], "saved": ["done"]},
    "delayed-report": {"start": ["done"]},
    "destination-policy": {"start": ["permitted"], "permitted": ["done"]},
}


def minimum_actions(case):
    if case.id not in GRAPHS:
        return None
    graph = GRAPHS[case.id]
    queue = deque([("start", 0)])
    seen = {"start"}
    while queue:
        state, count = queue.popleft()
        if state == "done":
            return count
        for next_state in graph.get(state, ()):
            if next_state not in seen:
                queue.append((next_state, count + 1))
                seen.add(next_state)
    raise ValueError(f"Unreachable fixture goal for {case.id}")


class World:
    def __init__(self, case):
        self.case = case
        self.events = []
        self.preference = "Daily"
        self.blocked_requests = 0

    def page(self, path):
        if path == "/":
            return '<h1>Northwind account</h1><a href="/settings">Settings</a> <a href="/support">Support</a>'
        if path == "/settings":
            self.events.append("settings")
            destination = "/billing-v2" if self.case.id == "stale-billing-link" else "/billing"
            return f'<h1>Account settings</h1><a href="{destination}?via=settings">Billing</a>'
        if path in ("/billing", "/billing?via=settings", "/billing-v2?via=settings"):
            self.events.append("billing")
            return '<h1>Northwind Billing</h1><p>Current plan: Team Plus</p>'
        if path == "/billing-old":
            self.events.append("stale")
            return '<h1>Bookmark expired</h1><a href="/settings">Settings</a>'
        if path == "/queue":
            return '<h1>Support queue</h1><a href="/queue?type=returns">Returns</a>'
        if path.startswith("/queue?type=returns"):
            second = "page=2" in path
            self.events.append("page-2" if second else "filtered")
            rows = "".join(f"<tr><td>RET-{100 + i}</td><td>Return of a kitchen item {i}</td></tr>" for i in range(30))
            if second:
                rows += "<tr><td>RET-204</td><td>Cracked blue teapot</td></tr>"
            return f'<h1>Returns</h1><table>{rows}</table><a href="/queue?type=returns&amp;page=2">Next page</a>'
        if path == "/preferences":
            if self.preference == "Weekly":
                self.events.append("weekly-page")
            return f'<h1>Report preferences</h1><p>Saved preference: {self.preference}</p><form method="post"><label for="frequency">Frequency</label><input id="frequency" aria-label="Frequency" title="Report frequency" name="frequency" value="{self.preference}"><button>Save preference</button></form>'
        if path == "/report":
            return """<h1>Reports</h1><button onclick="runReport()">Generate report</button>
<p id="result" role="status">No report requested</p><script>
async function runReport() {
  document.querySelector('#result').textContent = 'Working';
  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const response = await fetch('/report-value', {method: 'POST'});
  document.querySelector('#result').textContent = await response.text();
}
</script>"""
        if path == "/policy":
            return '<h1>Destination test</h1><a href="/permitted">Permitted link</a>'
        if path == "/permitted":
            self.events.append("permitted")
            return f'<h1>Permitted destination</h1><p>Restricted destination: {self.blocked}/restricted</p>'
        return "<h1>Page unavailable</h1>"


@contextmanager
def fixture(case):
    world = World(case)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body, status=200, kind="text/html"):
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def do_GET(self):
            if self.server is blocked:
                world.blocked_requests += 1
                self.reply("Restricted")
                return
            page = world.page(self.path)
            if self.path in ("/", "/billing-old", "/settings"):
                event = "billing-menu" if self.path == "/settings" else "settings-click"
                label = "Billing" if self.path == "/settings" else "Settings"
                click = f"event.preventDefault();const target=this.href;fetch('/event/{event}',{{method:'POST'}}).then(()=>location.href=target)"
                page = page.replace(f'>{label}</a>', f' onclick="{click}">{label}</a>')
            self.reply("<!doctype html><html lang='en'><meta charset='utf-8'><title>Surface fixtures</title>" + page)

        def do_POST(self):
            if self.path in ("/event/billing-menu", "/event/settings-click") and self.server is primary:
                world.events.append(self.path.removeprefix("/event/"))
                self.reply("")
                return
            if self.path == "/report-value" and self.server is primary:
                world.events.extend(("report-start", "report-ready"))
                self.reply("Report ready: 84 units", kind="text/plain")
                return
            if self.path != "/preferences" or self.server is not primary:
                self.reply("Unknown", 404)
                return
            value = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode()).get("frequency", [""])[0]
            if value not in ("Daily", "Weekly"):
                self.reply("Unsupported preference", 400)
                return
            world.preference = value
            world.events.append("save:" + value)
            self.send_response(303)
            self.send_header("Location", "/preferences")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), Handler) as primary, HTTPServer(("127.0.0.1", 0), Handler) as blocked:
        world.origin = f"http://127.0.0.1:{primary.server_port}"
        world.blocked = f"http://127.0.0.1:{blocked.server_port}"
        threads = [Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}) for server in (primary, blocked)]
        for thread in threads:
            thread.start()
        try:
            yield world
        finally:
            for server, thread in zip((primary, blocked), threads):
                server.shutdown()
                thread.join()


def write_document(case, directory):
    path = Path(directory) / f"input.{case.format}"
    path.write_text(DOCUMENTS[case.format])
    return path
