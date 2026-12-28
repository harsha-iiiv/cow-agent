# Execution policy

Use a host-managed JSON file to control what a local batch, MCP session or remote worker may launch. Keep it outside the source repository in a directory controlled by the host administrator or runner account. The file must be a regular file owned by that account or root with group and other writes disabled.

Pass the path with `--policy` or install the default at `~/.config/cow-agent/policy.json`. An absent default keeps the original trusted local execution mode, including its inherited environment. An explicit missing file, an invalid file or a repository absent from a configured file rejects the launch. On managed hosts, pin the policy in the service configuration and restrict direct shell access to the worker account.

## Example

Replace `/srv/projects/example` with the absolute physical path returned by `git rev-parse --show-toplevel` in the approved repository. Each key names one repository.

```json
{
  "repositories": {
    "/srv/projects/example": {
      "commands": [
        ["sh", "-c", "echo $AGENT_INDEX > result.txt"],
        ["git", "status", "--short"]
      ],
      "allow_mcp": true,
      "allow_install": false,
      "network": "deny",
      "env": [],
      "read_only": [],
      "cpu_seconds": 60,
      "memory_mb": 512
    }
  }
}
```

Save the JSON in an external file. From the approved repository, run the example command with the same argument boundaries as the policy.

```sh
cow-agent --policy /etc/cow-agent/policy.json -n 4 -j 2 -- sh -c 'echo $AGENT_INDEX > result.txt'
cow-agent mcp --policy /etc/cow-agent/policy.json --repo /srv/projects/example
```

## Controls

| Key | Behavior |
| --- | --- |
| `commands` | Required nonempty array of exact argument arrays, including the executable name. Each extra flag, changed argument or different shell string requires its own entry. |
| `allow_mcp` | Defaults to false. Enable to allow MCP clients to launch approved commands. |
| `allow_install` | Defaults to false. Enable to permit the launcher's fixed frozen pnpm and uv setup commands under the same sandbox. Installers may run repository-defined hooks. |
| `network` | Defaults to `deny`. The value `allow` permits network access. For destination-specific restrictions use a host firewall or egress gateway. |
| `env` | List of host variable names to pass through. Defaults to empty. Use names only and keep credentials out of command arguments. The runner sets its own home, temp, path, Git, dependency and task variables. |
| `read_only` | Additional existing absolute paths for reading tools, libraries or data. Defaults to empty. Scope these narrowly and keep credential directories out. |
| `cpu_seconds` | Optional positive integer. The OS limits each process's CPU time with `RLIMIT_CPU`. Child processes inherit this limit and each gets its own CPU budget. |
| `memory_mb` | Optional positive integer in MiB. The launcher samples the process group's summed RSS. Linux additionally caps each process's virtual address space with `RLIMIT_AS`. |

## Boundaries

- Configured jobs use macOS `/usr/bin/sandbox-exec` or Linux `/usr/bin/bwrap` with user and mount namespaces. A missing backend or rejected sandbox startup fails the job. Apple deprecates `sandbox-exec` and the available profile operations depend on the macOS release. Ubuntu and other Linux distributions can restrict unprivileged user namespaces.
- The workspace is writable. Private home and temporary files live under `.git/cow-agent-home` in that workspace. Sandbox processes can read system runtimes, the repository's Git object store (including past commits), cloned dependency data and explicit read-only paths. macOS also permits filesystem metadata reads. Tools installed under private user paths may need an explicit executable path and a read-only runtime directory.
- Bare executable names resolve through `/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`. For a project Python entry point use an explicit relative command such as `./.venv/bin/python` and permit its interpreter's runtime if needed. The selected executable may start children inside the same sandbox. Review executable code, scripts, caches and package hooks before approving them.
- RSS measurement can count shared pages multiple times. Rapid allocations may exceed the threshold between samples. Processes leaving the group fall outside group accounting. Use OS-managed cgroups or VM limits for hard aggregate quotas. Run mutually untrusted tenants on separate hosts or VMs.
- Approved commands receive every explicitly passed secret and can write those values to patches. Use separate short-lived credentials for each runner and review patches before sharing them.
