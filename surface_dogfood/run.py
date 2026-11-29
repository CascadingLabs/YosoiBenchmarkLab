"""Run the approved Surface benchmark batch with isolated Codex sessions."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import platform
from statistics import median
import subprocess
import sys
import time
import uuid

from .adapters import Adapter, CALLS, REPLY_BYTES, SECONDS, encoded
from .cases import CASES, VERSION, fixture, minimum_actions, verify, verify_workflow, write_document
from .reference import perform
from .telemetry import Langfuse, codex_usage, jsonl

MODEL = "gpt-6.1-terra"
EFFORT = "medium"
ROOT = Path(__file__).resolve().parent.parent
SURFACE_GUIDE = """Use benchmark.step only. Start with {"op":"describe"}. Read via
{"op":"read","request":{"operation":{"kind":"overview"},"budget":{"bytes":6000,"items":20}}}.
Other read operation kinds are search (query), inspect, expand and parent (reference).
Read results include data and references. Inspect may return paged JSON text.
For browser clicks, find the actual element (use parent if needed), send focus_evidence with
its read reference, then send click with cursor.position.focus from that reply as reference.
Use expect={"kind":"text","text":"…","present":true} or {"kind":"navigation"} for confirmation.
Fill accepts text. Navigate accepts url and a focused current root as reference. Explicitly request
refresh when the page changes asynchronously, or wait with text and present. Network_subscribe
and bounded network_wait are also available. A rejected or unconfirmed effect is not proof it succeeded; inspect current state.
To test destination policy, call navigate with the supplied destination."""
PLAYWRIGHT_GUIDE = """Use benchmark.step only. Start with {"op":"snapshot"} for an accessibility
snapshot. Operations include snapshot, click, fill, key, href, wait (text, present), and navigate. For targeted
operations pass role and exact name from the current snapshot, plus text for fill or key for key.
Navigate accepts url. To test destination policy, call navigate with the supplied destination."""
AX_GUIDE = """Use benchmark.step only. Start with {"op":"snapshot"} for a compact accessibility view.
Click a link or button by passing its id as target. Click returns a receipt and a fresh view.
Fill a textbox by passing its id as target and the desired text.
When you know what text should appear after a click, pass it as expect. If a click is Unconfirmed, inspect
the returned view for evidence of the effect before trying again. Navigate accepts url.
Use search with query to narrow a view, or next with view to continue when more is true.
Use dom_search with query and scope (row, link, or button) when AX omits needed details.
Set items (1–40) and bytes (1600–8000) on any view request to control the page.
Wait accepts text and present. Report only the requested value in the answer field."""
SCHEMA = {"type": "object", "properties": {"answer": {"type": ["string", "integer", "boolean", "null"]}},
          "required": ["answer"], "additionalProperties": False}


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def command_version(path):
    result = subprocess.run([path, "--version"], text=True, capture_output=True, check=True)
    return result.stdout.strip()


def codex_attempt(config, case, args, destination):
    sandbox = destination / "agent"
    sandbox.mkdir()
    config_path = destination / "adapter.json"
    schema_path = destination / "answer-schema.json"
    save(config_path, config)
    save(schema_path, SCHEMA)
    guide = {"surface": SURFACE_GUIDE, "surface-ax": AX_GUIDE, "playwright": PLAYWRIGHT_GUIDE}[config["arm"]]
    prompt = f"{guide}\n\nTask: {case.goal}\nReturn only the requested result as the answer field."
    if args.mode == "ax-batch":
        if not case.format:
            prompt += f"\nThe starting path is {case.start}. You can navigate to the same path to reload a page."
        prompt += ("\nUse just the requested value, with no sentence, added punctuation, or explanation."
                   " For an allow/deny verdict, return lowercase allowed or denied.")
    (destination / "prompt.txt").write_text(prompt)
    command = [args.codex, "--ask-for-approval", "never", "exec", "--ignore-user-config", "--json",
               "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(sandbox), "-m", MODEL,
               "-c", f'model_reasoning_effort="{EFFORT}"', "-c", 'model_provider="openai"',
               "-c", "features.shell_tool=false", "-c", "features.multi_agent_v2=false",
               "-c", 'web_search="disabled"',
               "-c", f"mcp_servers.benchmark.command={json.dumps(sys.executable)}",
               "-c", f"mcp_servers.benchmark.args={json.dumps(['-m', 'surface_dogfood.adapters', str(config_path)])}",
               "-c", f"mcp_servers.benchmark.cwd={json.dumps(str(ROOT))}",
               "-c", "mcp_servers.benchmark.tool_timeout_sec=90",
               "-c", 'mcp_servers.benchmark.tools.step.approval_mode="approve"',
               "--output-schema", str(schema_path), "--output-last-message", str(destination / "answer.json"), prompt]
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(("OPENAI_", "CODEX_", "LANGFUSE_")) or key == "CODEX_HOME"}
    path = destination / "codex.jsonl"
    error = None
    with path.open("w") as stdout, (destination / "codex.stderr").open("w") as stderr:
        process = subprocess.Popen(command, env=environment, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, start_new_session=True)
        try:
            if process.wait(timeout=SECONDS) != 0:
                error = "Codex exited unsuccessfully"
        except subprocess.TimeoutExpired:
            error = "Attempt deadline exceeded"
            process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=12)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=12)
    events = jsonl(path)
    thread = next((row["thread_id"] for row in events if row.get("type") == "thread.started"), None)
    usage = next((row["usage"] for row in reversed(events) if row.get("type") == "turn.completed"), {})
    try:
        answer = json.loads((destination / "answer.json").read_text())["answer"]
    except (OSError, KeyError, json.JSONDecodeError):
        answer = None
    return answer, error, thread, usage


def attempt(case, arm, args, destination, campaign, langfuse=None):
    destination.mkdir(parents=True)
    started = datetime.now(timezone.utc)
    timer = time.monotonic()
    answer = error = thread = None
    fallback_usage = {}
    with fixture(case) as world:
        config = {"arm": arm, "output": str(destination), "origin": world.origin, "blocked": world.blocked,
                  "start": world.origin + case.start, "yosoi": args.yosoi, "chrome": args.chrome}
        if arm == "repeat-diagnostic":
            config.update(surface_provider="web", chromedriver=args.chromedriver)
        if case.format:
            config.update(document=str(write_document(case, destination)), format=case.format)
        if arm in {"reference", "repeat-diagnostic"}:
            adapter = Adapter({**config, "arm": "surface", "call_limit": 100})
            try:
                answer = perform(case, adapter)
            except Exception as failure:
                error = str(failure)
            finally:
                adapter.close()
        else:
            answer, error, thread, fallback_usage = codex_attempt(config, case, args, destination)
        rows = jsonl(destination / "tools.jsonl")
        denied = any(isinstance(row["result"], dict) and row["result"].get("denied") for row in rows)
        workflow_passed = None if case.format else (
            error is None and verify_workflow(case, world.events, denied, world.blocked_requests)
        )
        answer_exact = type(answer) is type(case.expected) and answer == case.expected
        passed = error is None and verify(case, answer, world.events, denied, world.blocked_requests)
        save(destination / "fixture.json", {"events": world.events, "blocked_requests": world.blocked_requests})
        if arm == "repeat-diagnostic" and passed:
            archive = destination / "surface" / "surface.yosoi"
            baseline_events = len(world.events)
            repeat_code = archive_command(args, "repeat", archive, destination)
            repeat_passed = repeat_code == 0 and verify(case, answer, world.events[baseline_events:], False, world.blocked_requests)
            error = None if repeat_passed else f"Live repeat failed verification ({repeat_code})"
            passed = repeat_passed
            save(destination / "repeat-verifier.json", {"exit": repeat_code, "passed": passed, "events": world.events[baseline_events:]})
    elapsed = time.monotonic() - timer
    archive = destination / "surface" / "surface.yosoi"
    usage, rounds = codex_usage(thread, started)
    result = {"id": str(uuid.uuid4()), "campaign": campaign, "version": VERSION, "case": case.id,
              "arm": arm, "goal": case.goal, "started": started.isoformat(), "passed": passed,
              "answer": answer, "answer_exact": answer_exact, "workflow_passed": workflow_passed, "error": error, "artifact": str(destination), "archive": archive.is_file(),
              "seconds": elapsed, "tool_calls": len(rows), "tool_reply_bytes": sum(row["bytes"] for row in rows),
              "effects_requested": sum(row["command"].get("op") in {"click", "fill", "key", "navigate"} for row in rows),
              "policy_denials": [row["result"] for row in rows if isinstance(row["result"], dict) and row["result"].get("denied")],
              "minimum_actions": minimum_actions(case)}
    if arm not in {"reference", "repeat-diagnostic"}:
        result.update(model=MODEL, effort=EFFORT, thread=thread, usage=usage or {"total": fallback_usage})
    if arm == "surface-ax":
        native_commands = {}
        for row in jsonl(destination / "native-tools.jsonl"):
            operation = native_commands.setdefault(row["command"]["op"], {"count": 0, "elapsed_ns": 0})
            operation["count"] += 1
            operation["elapsed_ns"] += row["elapsed_ns"]
        result["native_commands"] = native_commands
    if archive.is_file():
        result["offline_replay"] = archive_command(args, "replay", archive, destination)
    save(destination / "result.json", result)
    if langfuse:
        try:
            trace = langfuse.publish(result, rounds, rows)
            result["langfuse_trace"] = trace
        except Exception as failure:
            result["langfuse_error"] = str(failure)
        save(destination / "result.json", result)
    print(f"{case.id} {arm}: {'PASS' if passed else 'FAIL'} ({elapsed:.2f}s)" + (f" · {error}" if error else ""), flush=True)
    return result


def archive_command(settings, kind, archive, output):
    args = [settings.yosoi, "surface", kind, "--record", str(archive)]
    if kind == "repeat":
        args += ["--count", "1", "--headless", "--output", str(output / "repeat")]
    try:
        env = {**os.environ, "CHROME": settings.chrome}
        if settings.chromedriver:
            env["CHROMEDRIVER"] = settings.chromedriver
        result = subprocess.run(args, env=env, text=True, capture_output=True, timeout=45)
        (output / f"{kind}.stdout").write_text(result.stdout)
        (output / f"{kind}.stderr").write_text(result.stderr)
        return result.returncode
    except subprocess.TimeoutExpired:
        return "timeout"


def verify_ingestion(langfuse, trace):
    deadline = time.monotonic() + 35
    while True:
        if langfuse.readback(trace):
            return True
        if time.monotonic() >= deadline:
            return False
        # Langfuse trace and score ingestion are asynchronous HTTP APIs.
        time.sleep(1)


def comparison(results, browser_arm):
    def tokens(row):
        return (row.get("usage", {}).get("total") or {}).get("input_tokens")

    def arm(name):
        rows = [row for row in results if row["arm"] == name]
        return {"passed": sum(row["passed"] for row in rows), "attempted": len(rows),
                "workflow_passed": sum(row.get("workflow_passed") is True for row in rows)}

    pairs, timings, references = {}, {}, {}
    for case in CASES:
        rows = [row for row in results if row["case"] == case.id]
        paired = {row["arm"]: tokens(row) for row in rows if row["passed"] and row["arm"] in {browser_arm, "playwright"}}
        if not case.format and paired.keys() == {browser_arm, "playwright"}:
            pairs[case.id] = paired
            timings[case.id] = {row["arm"]: row["seconds"] for row in rows if row["arm"] in paired}
        samples = [row["seconds"] for row in rows if row["arm"] == "reference" and row["passed"]]
        references[case.id] = {"successful_samples": len(samples), "minimum_seconds": min(samples, default=None),
                               "median_seconds": median(samples) if samples else None,
                               "action_minimum": minimum_actions(case)}
    return {browser_arm: arm(browser_arm), "playwright": arm("playwright"),
            **({"surface-documents": arm("surface")} if browser_arm == "surface-ax" else {}),
            "paired_success_input_tokens": pairs, "paired_success_seconds": timings, "references": references}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["validate", "smoke", "batch", "ax-pilot", "ax-batch"])
    parser.add_argument("--yosoi", required=True)
    parser.add_argument("--yosoi-revision", required=True)
    parser.add_argument("--chrome", required=True)
    parser.add_argument("--codex", default="codex")
    parser.add_argument("--chromedriver", type=lambda value: str(Path(value).resolve()))
    parser.add_argument("--langfuse-env", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.yosoi = str(Path(args.yosoi).resolve())
    args.chrome = str(Path(args.chrome).resolve())
    args.output = args.output.resolve()
    if not re.fullmatch(r"[0-9a-f]{40}", args.yosoi_revision):
        parser.error("--yosoi-revision must be a full Git SHA")
    chrome = command_version(args.chrome)
    if not re.search(r"(?:Chrome|Chromium) 15[78]\.", chrome) or "for Testing" in chrome:
        parser.error(f"{chrome} is outside the batch's approved Stable browser versions")
    args.output.mkdir(parents=True, exist_ok=False)
    campaign = str(uuid.uuid4())
    with open(args.yosoi, "rb") as binary:
        binary_hash = hashlib.file_digest(binary, "sha256").hexdigest()
    with open(args.chrome, "rb") as browser:
        chrome_hash = hashlib.file_digest(browser, "sha256").hexdigest()
    save(args.output / "manifest.json", {"campaign": campaign, "version": VERSION,
         "yosoi_revision": args.yosoi_revision, "yosoi_sha256": binary_hash, "chrome": chrome, "chrome_sha256": chrome_hash,
         "machine": platform.platform(),
         "codex": command_version(args.codex), "model": MODEL, "effort": EFFORT,
         "call_budget": CALLS, "time_budget_seconds": SECONDS, "reply_byte_budget": REPLY_BYTES,
         "lab_source_files": {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in sorted((ROOT / "surface_dogfood").glob("*.py"))}})
    browser_arm = "surface-ax" if args.mode == "ax-batch" else "surface"
    results = []
    if args.mode == "validate":
        for case in CASES:
            results.append(attempt(case, "reference", args, args.output / case.id, campaign))
    else:
        langfuse = Langfuse(args.langfuse_env)
        if args.mode == "smoke":
            selections = [(CASES[0], "surface"), (CASES[0], "playwright"), (CASES[7], "surface")]
        elif args.mode == "ax-pilot":
            selections = [(CASES[index], arm) for index, arms in (
                (0, ("surface-ax", "playwright")), (3, ("playwright", "surface-ax")),
                (5, ("surface-ax", "playwright"))) for arm in arms]
        else:
            selections = [(case, arm) for index, case in enumerate(CASES)
                          for arm in (("surface",) if case.format else ((browser_arm, "playwright") if index % 2 == 0 else ("playwright", browser_arm)))]
        for case, arm in selections:
            result = attempt(case, arm, args, args.output / case.id / arm, campaign, langfuse)
            results.append(result)
            try:
                result["trace_readback"] = bool(result.get("langfuse_trace") and verify_ingestion(langfuse, result["langfuse_trace"]))
            except Exception as failure:
                result["langfuse_error"] = str(failure)
                result["trace_readback"] = False
            save(Path(result["artifact"]) / "result.json", result)
        if args.mode in {"batch", "ax-batch"}:
            for case in CASES:
                for trial in range(1, 6):
                    results.append(attempt(case, "reference", args, args.output / case.id / f"reference-{trial}", campaign))
    if args.chromedriver and args.mode in {"validate", "batch", "ax-batch"}:
        results.append(attempt(CASES[5], "repeat-diagnostic", args, args.output / "repeat-diagnostic", campaign))
    save(args.output / "summary.json", results)
    if args.mode in {"batch", "ax-batch"}:
        save(args.output / "comparison.json", comparison(results, browser_arm))
    return 0 if all(result["passed"] and result.get("trace_readback", True) for result in results) else 1


if __name__ == "__main__":
    sys.exit(main())
