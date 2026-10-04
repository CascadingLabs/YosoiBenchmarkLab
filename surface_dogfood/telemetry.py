"""Read Codex token events and publish synthetic benchmark evidence to Langfuse."""

import json
import os
from pathlib import Path
import uuid


def jsonl(path):
    if path is None or not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def codex_usage(thread, started):
    if not thread:
        return {}, []
    if str(uuid.UUID(thread)) != thread:
        raise ValueError("Invalid Codex thread ID")
    home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    day = started.astimezone()
    directory = home / "sessions" / day.strftime("%Y/%m/%d")
    rollout = next(directory.glob(f"rollout-*{thread}.jsonl"), None)
    usage = []
    latest = None
    for row in jsonl(rollout):
        payload = row.get("payload", {})
        info = payload.get("info")
        if row.get("type") == "event_msg" and payload.get("type") == "token_count" and info:
            cumulative = info["total_token_usage"]
            if cumulative == latest:
                continue
            latest = cumulative
            usage.append({"timestamp": row["timestamp"], **info["last_token_usage"]})
    return {"total": latest, "peak_input_tokens": max((item["input_tokens"] for item in usage), default=None)}, usage


class Langfuse:
    def __init__(self, envfile=None):
        environment = {}
        if envfile:
            environment = dict(line.strip().split("=", 1) for line in envfile.read_text().splitlines()
                               if line.strip() and not line.lstrip().startswith("#") and "=" in line)
        environment.update({key: value for key, value in os.environ.items() if key.startswith("LANGFUSE_")})
        self.host = environment.get("LANGFUSE_BASE_URL") or environment.get("NEXTAUTH_URL")
        public = environment.get("LANGFUSE_PUBLIC_KEY") or environment.get("LANGFUSE_INIT_PROJECT_PUBLIC_KEY")
        secret = environment.get("LANGFUSE_SECRET_KEY") or environment.get("LANGFUSE_INIT_PROJECT_SECRET_KEY")
        if not all((self.host, public, secret)):
            raise ValueError("Langfuse URL and project keys are required for model runs")
        from langfuse import Langfuse as Client
        self.client = Client(base_url=self.host, public_key=public, secret_key=secret,
                             environment="surface-dogfood", timeout=15)

    def publish(self, summary, rounds, tools):
        trace = uuid.UUID(summary["id"]).hex
        with self.client.start_as_current_observation(
            as_type="agent", name="yosoi-surface-benchmark", trace_context={"trace_id": trace},
            input=summary["goal"], output=summary.get("answer"), metadata=summary,
        ) as attempt:
            for index, row in enumerate(rounds, 1):
                self.client.start_observation(
                    as_type="generation", name=f"Codex round {index}", model=summary["model"],
                    metadata={"completed_at": row["timestamp"]},
                    usage_details={"input": row["input_tokens"], "output": row["output_tokens"],
                                   "input_cached": row.get("cached_input_tokens", 0)},
                ).end()
            for row in tools:
                self.client.start_observation(
                    as_type="tool", name=row["command"].get("op", "unknown"),
                    input=row["command"], output=row["result"],
                    metadata={"captured_at": row["timestamp"], "reply_bytes": row["bytes"]},
                ).end()
            self.client.create_score(name="verifier-pass", value=float(summary["passed"]),
                                     score_id=trace, trace_id=trace, observation_id=attempt.id,
                                     data_type="NUMERIC")
        self.client.flush()
        return trace

    def readback(self, trace):
        observations = self.client.api.observations.get_many(trace_id=trace, fields="core", limit=1)
        scores = self.client.api.scores.get_many(id=trace)
        return bool(observations.data and scores.data)
