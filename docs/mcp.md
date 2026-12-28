# Persistent MCP batches

Install the `mcp` extra under Python 3.11 or later. Configure the client to launch the installed `cow-agent` executable over stdio. Give each client the same repository, output directory and policy when it needs to recover earlier work.

```sh
cow-agent mcp --repo /srv/projects/example --output /srv/cow-results --policy /etc/cow-agent/policy.json
```

Use a private output directory outside the repository on the same APFS or Linux reflink-capable volume. A configured policy must allow MCP and the exact command. With no explicit or default policy, trusted clients can run arbitrary commands as the local user. See the [execution policy](policy.md).

## Start and reconnect

Send these arguments to `cow_start_batch` to run four commands, two at a time, and keep the batch running after the client disconnects.

```json
{
  "command": ["sh", "-c", "echo $AGENT_INDEX > result.txt"],
  "count": 4,
  "jobs": 2,
  "detach": true,
  "idempotency_key": "review-418-attempt-1",
  "timeout": 600,
  "retries": 1,
  "min_free_mib": 1024
}
```

Only `command` is required. Supply the executable and its arguments as separate strings. Both `count` and `jobs` accept 1–100 and default to 1 and 8. Set `install` to true for frozen dependency preparation. The optional `timeout` is in seconds per attempt and defaults to zero for unlimited time. Set `retries` to 0–10 additional attempts on fresh clones. The `min_free_mib` free-space threshold defaults to 1024 MiB.

Save the returned `batch_id`. If a response is lost, resend the same arguments and key, including after a restart. Concurrent requests share one durable reservation. Changing arguments under an existing key returns an error. Each request without a key creates a new batch. Keys accept 1–256 characters and must include a non-whitespace character.

By default the server requests cancellation on a normal stdio disconnect. Set `detach` to true at launch to let the local worker continue. Only the connection that launched a worker can cancel it, including a detached worker. A reconnect or a duplicate request can observe the job and retrieve patches.

| Tool | Use |
| --- | --- |
| `cow_list_batches` | Recover IDs and summaries for the current repository, output directory and policy. |
| `cow_batch_status` | Pass `batch_id` to see state, exit code, output directory, patch numbers and remaining workspaces. |
| `cow_read_patch` | Pass `batch_id` and a one-based `agent`. Read up to 32 KiB at a time. Repeat with `offset` set to the byte position in `next_offset` until it is null. |
| `cow_cancel_batch` | Pass `batch_id` to the launching connection. Poll status while the worker exports partial changes. |

## Recovery and privacy

Follow `running` and `cancelling` through to their final state. Inspect patches and any retained workspaces after `completed`, `failed` or `cancelled`. A `paused` batch needs attention before work can continue. An `interrupted` batch lost its worker, possibly between reservation and launch. Inspect its output before deciding to start a fresh batch with a new key. Replaying the old key always returns the original reservation.

The private SQLite registry at `<output>/.mcp/batches.db` stores batch IDs, hashes of the scope, request and optional key, and basic run metadata. The worker keeps its journal and patches under `<output>/mcp-*/batch-*/`. Preserve the registry alongside these directories to retain retry protection. A change to the trusted policy path or effective repository rule creates a separate scope. Reconnect after changing the policy.

Only the original, attached, unrestricted session can see the last 8 KiB of combined output in `output_tail`. The registry excludes command arguments and output. Patches and retained workspaces contain the files written by the command and may include sensitive data.
