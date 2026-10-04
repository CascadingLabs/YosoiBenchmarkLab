# Surface dogfooding

P-CAS-82 batch `surface-v1` contains seven loopback browser cases and three
local document cases. The Lab owns the fixtures and evaluator. Yosoi is
supplied as a separate immutable CLI binary built from the source revision
under test. This lane is independent of the existing parser, HTTP, and
rendered Requests measurements.

## Run

Use an installed regular Stable Chrome or Chromium eligible under Yosoi's
Chromium/CDP baseline. Set the source SHA to the commit actually built and
keep the original binary. Use the Codex executable directly if the shell's
wrapper automatically selects a profile. A ChatGPT login is required for
model runs. Inference uses that login.

Point `--langfuse-env` at a private Docker Compose environment file from
a dedicated Langfuse project. The runner accepts the Compose initialization
keys and `NEXTAUTH_URL`, or standard `LANGFUSE_BASE_URL`,
`LANGFUSE_PUBLIC_KEY`, and `LANGFUSE_SECRET_KEY` variables. Follow the
[official Compose setup](https://langfuse.com/self-hosting/deployment/docker-compose)
with the web interface bound to loopback. The benchmark sends traces through
the Langfuse SDK over OpenTelemetry. Cloud is supported with the same project
credentials and fixture data if the local instance is unavailable.

```sh
uv run --locked --group surface python -m surface_dogfood.run validate \
  --yosoi "$YOSOI_BINARY" --yosoi-revision "$YOSOI_REVISION" \
  --chrome "$CHROME_STABLE" --codex "$CODEX_BINARY" \
  --output work/surface/validate-001
```

Pass a matching `--chromedriver` to include the isolated browser repeat diagnostic.

Use `smoke` with an unused output directory and add
`--langfuse-env /path/to/private/.env`. It runs both browser adapters and
one document case, and checks that traces and scores can be read back.
Then use `batch` with a fresh directory and the same settings. Batch one
runs 17 scored agent attempts and five hand-authored Yosoi references per
case. Keep the hand-authored timings and one-agent-attempt measurements
separate.

## Read the evidence

`manifest.json` pins the inputs. Each run's `result.json` links its
Langfuse trace and local archive when present. Inspect `fixture.json` for
the independent evaluator's events and `tools.jsonl` for model-visible tool
replies. Codex usage comes from local token events when available, with
turn totals from Codex JSON as a fallback. Reply bytes are a separate
metric. A finite fixture's action minimum counts user actions under the
given policy, excluding initial navigation, observation, and assertions.
Timing includes setup and cleanup and should be compared on the same
browser and machine.

Keep raw results and credentials in the ignored `work/` directory. Record
archive gaps, denied actions, and unsupported repeat paths alongside
successful runs. The destination-policy case tests the runner's origin
guard when it reports enforcement by the benchmark adapter.
