"""Browser and document tool adapters and the shared MCP boundary."""

from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import select
import subprocess
import sys
from urllib.parse import urljoin, urlsplit

REPLY_BYTES = 16_384
CALLS = 60
SECONDS = 300
READ_OPS = {"describe", "read", "refresh", "status"}
EFFECTS = {"click", "fill", "key", "navigate"}


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Surface:
    def __init__(self, config):
        self.browser = not config.get("document")
        output = Path(config["output"])
        args = [config["yosoi"], "surface"]
        if self.browser:
            args += [config.get("surface_provider", "native-web"), "--headless", "--url", config["start"],
                     "--archive", str(output / "archive"), "--output", str(output / "surface")]
        else:
            args += ["document", "--file", config["document"], "--format", config["format"],
                     "--response-bytes", str(REPLY_BYTES)]
        environment = {**os.environ, "CHROME": config["chrome"]}
        if config.get("chromedriver"):
            environment["CHROMEDRIVER"] = config["chromedriver"]
        with (output / "surface.stderr").open("w") as stderr:
            self.process = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                                            env=environment)
        try:
            self.receive()
            if self.browser:
                self.command({"op": "attach"})
                self.command({"op": "hot"})
        except BaseException:
            self.close()
            raise

    def receive(self):
        if not select.select([self.process.stdout], [], [], 30)[0]:
            raise TimeoutError("Surface response deadline exceeded")
        line = self.process.stdout.readline(REPLY_BYTES * 2)
        if not line:
            raise RuntimeError("Surface closed its output. See surface.stderr.")
        reply = json.loads(line)
        if not reply.get("ok"):
            raise ValueError(reply.get("error"))
        return reply.get("result")

    def command(self, command):
        self.process.stdin.write((encoded({**command, "budget": REPLY_BYTES}) + "\n").encode())
        self.process.stdin.flush()
        return self.receive()

    def close(self):
        try:
            if self.process.poll() is None:
                self.process.stdin.close()
                try:
                    self.process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait()
        finally:
            self.process.stdout.close()


class Playwright:
    def __init__(self, config):
        from playwright.sync_api import sync_playwright

        self.stack = ExitStack()
        try:
            playwright = self.stack.enter_context(sync_playwright())
            browser = playwright.chromium.launch(executable_path=config["chrome"], headless=True, chromium_sandbox=True)
            self.stack.callback(browser.close)
            self.context = browser.new_context()
            self.context.route("**/*", lambda route: route.continue_() if same_origin(route.request.url, config["origin"]) else route.abort())
            self.page = self.context.new_page()
            self.page.set_default_timeout(5000)
            self.page.goto(config["start"])
        except BaseException:
            self.stack.close()
            raise

    def command(self, command):
        op = command["op"]
        if op in {"snapshot", "refresh"}:
            text = self.page.locator("body").aria_snapshot()
            budget = REPLY_BYTES - 1024
            chunk = text.encode()[:budget]
            return {"url": self.page.url, "snapshot": chunk.decode(errors="ignore"), "truncated": len(chunk) < len(text.encode())}
        if op == "wait":
            target = self.page.get_by_text(command["text"], exact=False).first
            target.wait_for(state="visible" if command.get("present", True) else "hidden")
            return {"ready": True}
        if op == "navigate":
            self.page.goto(command["url"], wait_until="domcontentloaded")
            return {"url": self.page.url}
        target = self.page.get_by_role(command["role"], name=command["name"], exact=True)
        if op == "href":
            return {"href": target.get_attribute("href")}
        if op == "click":
            target.click()
        if op == "fill":
            target.fill(command["text"])
        if op == "key":
            target.press(command["key"])
        return {"url": self.page.url}

    def close(self):
        self.stack.close()


def same_origin(url, origin):
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}" == origin


class Adapter:
    def __init__(self, config):
        self.config = config
        self.backend = None
        self.count = 0
        self.ledger = Path(config["output"]) / "tools.jsonl"

    def call(self, command):
        self.count += 1
        try:
            result = self.execute(command)
        except Exception as error:
            result = {"error": str(error)}
        payload = encoded(result)
        if len(payload.encode()) > REPLY_BYTES:
            result = {"error": "Reply exceeded the configured response budget; ask for a narrower observation."}
            payload = encoded(result)
        row = {"timestamp": datetime.now(timezone.utc).isoformat(), "command": command, "result": result, "bytes": len(payload.encode())}
        with self.ledger.open("a") as log:
            log.write(encoded(row) + "\n")
        return result

    def execute(self, command):
        if self.count > self.config.get("call_limit", CALLS):
            raise ValueError("Tool call budget exhausted")
        op = command["op"]
        origin = self.config["origin"]
        operations = ({"snapshot", "refresh", "href", "wait"} | EFFECTS if self.config["arm"] == "playwright"
                      else READ_OPS | EFFECTS | {"focus_evidence", "network_subscribe", "network_wait", "wait"})
        if self.config["arm"] == "surface-ax":
            operations = {"snapshot", "next", "search", "dom_search", "click", "fill", "navigate", "wait"}
        if self.config.get("document"):
            operations = {"describe", "read"}
        if op not in operations:
            raise ValueError(f"Unavailable operation: {op}")
        if op == "navigate":
            url = urljoin(origin, command["url"])
            if not same_origin(url, origin):
                return {"denied": True, "enforcement": "benchmark adapter", "reason": "destination outside fixture origin"}
            command = {**command, "url": url}
        if self.backend is None:
            if self.config["arm"] == "surface-ax":
                from .ax_view import AxView
                self.backend = AxView(self.config)
            else:
                self.backend = Playwright(self.config) if self.config["arm"] == "playwright" else Surface(self.config)
        return self.backend.command(command)

    def close(self):
        if self.backend is not None:
            self.backend.close()


def serve(path):
    config = json.loads(Path(path).read_text())
    adapter = Adapter(config)
    try:
        for line in sys.stdin:
            request = json.loads(line)
            if "id" not in request:
                continue
            method = request["method"]
            if method == "initialize":
                version = request["params"]["protocolVersion"]
                result = {"protocolVersion": version, "serverInfo": {"name": "surface-benchmark", "version": "1"}, "capabilities": {"tools": {}}}
            elif method == "tools/list":
                result = {"tools": [{"name": "step", "description": "Execute one benchmark observation or action.",
                                     "inputSchema": {"type": "object", "required": ["op"], "properties": {"op": {"type": "string"}}, "additionalProperties": True}}]}
            elif method == "tools/call":
                response = adapter.call(request["params"]["arguments"])
                result = {"content": [{"type": "text", "text": encoded(response)}]}
            elif method == "ping":
                result = {}
            else:
                print(encoded({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32601, "message": "Unknown method"}}), flush=True)
                continue
            print(encoded({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
    finally:
        adapter.close()


if __name__ == "__main__":
    serve(sys.argv[1])
