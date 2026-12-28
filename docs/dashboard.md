# Local dashboard

Run the dashboard in a second terminal and open the printed URL, normally `http://127.0.0.1:8765/`. Stop the server with Ctrl-C.

```sh
cow-agent dashboard
cow-agent dashboard --output /path/to/batches --port 0
cow-agent dashboard --once
```

`--output` selects the same parent directory as the launcher and defaults to `~/.local/state/cow-agent`. Port 0 selects an available port. The dashboard refreshes every five seconds. Expand a batch to inspect attempts, elapsed time, exit codes and usage by task. If a batch is interrupted, the dashboard marks its starting and running tasks as interrupted. Free disk refers to the output volume. Load is the host's one-minute load average.

The server binds to IPv4 loopback and validates the numeric host, port and browser origin. Use the printed address directly. Local processes can read the data without authentication, including repository paths and batch IDs. The dashboard serves read-only views and omits commands, logs, patches and environment variables.

## Usage reports

The launcher gives each command a `COW_USAGE_FILE` path in its workspace. Use a trusted CLI or wrapper to write one UTF-8 report there before exiting. These examples redirect structured stdout into the report, so the terminal displays only stderr. Each example runs one agent and can incur provider charges.

**Codex CLI** emits JSON Lines. The reader sums `turn.completed` usage. For streams containing cumulative `token_count` events, it uses the last reported total.

```sh
cow-agent -- sh -c 'set -C; exec codex exec --json "Review the tests" > "$COW_USAGE_FILE"'
```

**Claude Code** provides `usage.input_tokens`, `usage.output_tokens` and, when available, `total_cost_usd` in the result.

```sh
cow-agent -- sh -c 'set -C; exec claude -p "Review the tests" --output-format json > "$COW_USAGE_FILE"'
```

**Gemini CLI** reports per-model token counts under `stats.models`. The reader sums prompt and candidate counts across models. It also accepts Gemini API `usageMetadata` objects.

```sh
cow-agent -- sh -c 'set -C; exec gemini -p "Review the tests" --output-format json > "$COW_USAGE_FILE"'
```

**Generic CLI** wrappers can write a compact object. For example, a Python wrapper with a parsed CLI result in `result` could use the following code.

```python
import json
import os

report = {
    "provider": "custom",
    "input_tokens": result.get("prompt_tokens"),
    "output_tokens": result.get("completion_tokens"),
    "cost_usd": result.get("cost_usd"),
}
with open(os.environ["COW_USAGE_FILE"], "x", encoding="utf-8") as stream:
    json.dump(report, stream)
```

Only include actual counts and reported USD costs. Missing values appear as a dash in the dashboard and `null` in JSON. A reported zero contributes to coverage. The reader uses the provider's token fields directly and skips additional cache and reasoning breakdowns. It ignores malformed reports, files larger than 4 MiB, links and non-regular files. For verbose sessions, use a wrapper to save a compact final report. Raw CLI output can contain prompts and code, so treat retained workspaces as private.

## JSON and Prometheus

`GET /api/status` and `--once` return the same snapshot format. `--once` prints JSON and exits without opening a socket. The snapshot includes `batches` with task records, task counts by state, `usage` totals across the retained task rows and `reports` counts by field. Timestamps use Unix seconds. The `system` object includes `disk_free_bytes` and the one-, five- and fifteen-minute `load_average` values.

For a local Prometheus instance, add a scrape job under `scrape_configs`. The endpoint is `GET /metrics`.

```yaml
- job_name: cow-agent
  static_configs:
    - targets: ["127.0.0.1:8765"]
```

| Series | Meaning |
| --- | --- |
| `cow_agent_tasks{state="running"}` | Current task count for each state present |
| `cow_agent_disk_free_bytes` | Available bytes on the output volume |
| `cow_agent_load_average{minutes="1"}` | Host load for 1, 5 and 15 minutes |
| `cow_agent_finished_attempts_total` | Finished attempts observed by the exporter |
| `cow_agent_input_tokens_total`, `cow_agent_output_tokens_total` | Reported tokens for those attempts |
| `cow_agent_cost_usd_total` | Reported USD cost for those attempts |

The first scrape includes finished attempts visible in history. Subsequent scrapes count each batch, task and attempt combination once, even if a journal is later deleted. Counters reset when the server restarts. An attempt overwritten by a retry or removed between scrapes can be missed. Usage series appear after the first report for that field. For current retained totals, use the JSON snapshot.
