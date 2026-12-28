# Distribute a batch across SSH workers

The dispatcher splits one batch into contiguous task ranges. The scheduler on each host creates local copy-on-write workspaces. Each worker needs the same cow-agent version, Git commit, and prepared dependencies. Commands and verified Git patches travel over the SSH connection. Repository data, credentials, and dependency caches stay on the worker that owns them.

## Bind team identities to roles

Use a dedicated unprivileged Unix account per person on each approved worker. The SSH server authenticates the account. The worker reads the account from its effective UID and looks up its role in a local configuration file.

| Role | Access |
| --- | --- |
| `viewer` | Inspect the worker's commit, account and role with `remote info`. |
| `runner` | Inspect the worker and run commands that match its repository policy. |
| Unlisted | All requests denied. |

For single sign-on, use the organization's existing identity provider and SSH certificate issuer. Configure OpenSSH to trust the issuer's public CA key. Map the issuer's signed principal for each person to their dedicated account using a root-owned `AuthorizedPrincipalsFile`. For example, a file named `/etc/ssh/cow-principals/alice` containing only `alice@example.com` binds that certificate principal to the `alice` account. Use short-lived certificates and enforce MFA at issuance. The identity provider manages enrollment and revocation. Sharing a Unix account also shares its role.

Example sshd configuration for a centrally managed worker group, with absolute paths adjusted for the host:

```text
TrustedUserCAKeys /etc/ssh/cow-user-ca.pub

Match Group cow-workers
    AuthorizedPrincipalsFile /etc/ssh/cow-principals/%u
    AuthorizedKeysFile none
    AuthenticationMethods publickey
    ForceCommand /opt/cow/bin/cow-agent remote worker --config /etc/cow-agent/worker.json
    DisableForwarding yes
    PermitTTY no
    PermitUserRC no
```

Restrict this configuration to dedicated worker machines and accounts. Keep the executable, Python environment, SSH settings, policies and checkout under administrator control. For a small deployment with SSH keys, use account-specific restricted keys forced to the same worker command. Keep ordinary shell access separate. The client sends the fixed string `cow-agent remote worker`. OpenSSH supplies it to the forced command as `SSH_ORIGINAL_COMMAND`.

## Provision workers

The worker administrator supplies two regular JSON files outside the repository. Use root ownership and mode 0644 or tighter. Pre-create the output parent on the same APFS or reflink-capable volume as the checkout. Permit each worker account to create private subdirectories there. Use dedicated per-account output paths for deployments needing separate filesystem quotas.

`/etc/cow-agent/worker.json`

```json
{
  "repository": "/srv/project",
  "output": "/srv/results",
  "policy": "/etc/cow-agent/policy.json",
  "members": {"alice": "runner", "bob": "viewer"},
  "max_tasks": 100,
  "max_jobs": 8,
  "timeout_seconds": 3600
}
```

`/etc/cow-agent/policy.json`

```json
{
  "repositories": {
    "/srv/project": {
      "commands": [["sh", "scripts/check-task.sh"]],
      "network": "deny",
      "env": []
    }
  }
}
```

Use the canonical absolute checkout path as the policy key. The sample assumes that `scripts/check-task.sh` is committed and uses `AGENT_INDEX` and `AGENT_COUNT` to select its task. Keep the branch fixed during dispatch. Provision every checkout with a commit the administrator trusts. The policy checks exact arguments before the CLI starts and again at execution. See [execution policy](policy.md) for sandbox prerequisites and access rules.

## Dispatch from the project

Configure SSH aliases such as `mac-a` and `linux-b` with the account, signed certificate or restricted key, and verified host keys. SSH runs in batch mode with strict host-key checking, agent forwarding disabled and a ten-second connection timeout.

```sh
cow-agent remote info --host mac-a --host linux-b
cow-agent remote run --host mac-a --host linux-b -n 100 -j 12 -- sh scripts/check-task.sh
```

This assigns tasks 1–50 and 51–100 to the two workers with up to six concurrent tasks on each. Both receive `AGENT_COUNT=100`. Specify at least one task and one concurrency slot per worker. Each worker enforces its configured limits per dispatch. The dispatcher accepts at most 10,000 tasks. Use host-level quotas to limit concurrent submissions across clients.

The local `remote-*` directory contains `base`, globally numbered `N.patch` files, a job journal, and `report.json` with each worker's task range, exit code and received patch numbers. Add `--output DIR` to select the parent. Inspect the report and run `cow-agent conflicts /path/to/remote-ID` before applying patches. The dispatcher replays each patch against the original commit in a disposable Git index and object store, compares the tree with the worker's recorded tree, and publishes only verified results. The transport accepts up to 64 MiB per patch and 64 KiB per request. Set `--min-free-mib` to change the local disk reserve checked before each transfer (default 512 MiB).

## Cancellation and recovery

Ctrl-C or an SSH disconnect requests cancellation on the worker. The worker CLI attempts normal patch recovery. Its wall-clock limit is `timeout_seconds`; set the dispatcher's `--timeout` (default 3660 seconds) high enough for cleanup and transfer. Connection loss can delay detection until SSH detects the disconnect.

One failed host gives the dispatcher a nonzero status. Other hosts finish their ranges. Previously verified patches stay available. Each worker retains its local batch in `OUTPUT/worker-*/batch-*`, with patches numbered from one within its range and a SQLite journal. The worker prints the run ID at launch. A worker administrator can use that ID to locate a disconnected job's partial results. Avoid blind retries of tasks with external side effects.
