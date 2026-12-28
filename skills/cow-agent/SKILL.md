---
name: cow-agent
description: Run independent tasks in copy-on-write Git workspaces with cow-agent and review the verified patches. Use when the user requests cow-agent, its two-worker demo, or parallel work with isolated dependency copies and a patch per task.
---

# cow-agent

Use the repository root as the working directory. Match the user's request to a demo, a new batch or an existing batch. For an explanation, describe the steps without launching jobs.

## Before starting

- Check `git rev-parse --show-toplevel`, `git rev-parse --verify HEAD` and `git status --short`. Tasks see committed HEAD and supported dependency directories such as `.venv` and `node_modules`. If they need uncommitted source changes, surface that before running. Leave the user's index and working files alone.
- Check `cow-agent --version`. If the executable is missing or older than v0.3.3, use `uvx --from 'cow-agent-cli>=0.3.3' cow-agent` in its place for all steps. If uv is unavailable, use `python -m pip install --upgrade cow-agent-cli` in a virtual environment when installation is authorized.
- Use macOS APFS or a Linux filesystem with reflinks. If the default output location is on a different volume, pass `--output /absolute/path` before `--` with a private directory outside the repository on the same volume.
- Run only commands the user has authorized. Workers run with local user permissions by default. Use the configured policy and client permissions. Launch model workers only for an explicit request for agents and when the host permits it. Inside an existing worker (`AGENT_INDEX` set), do the assigned task directly.

## Two-worker demo

When asked to try cow-agent, use two local shell commands. This needs no model login or MCP server.

```sh
cow-agent -n 2 -j 2 -- sh -ec '
  set -C
  echo "Worker $AGENT_INDEX of $AGENT_COUNT" > "cow-demo-$AGENT_INDEX.txt"
'
```

Expect two independent patches. Show both diffs and the conflict report. Leave them unapplied.

## Parallel tasks

Choose independent scopes and give each task its own output files. Use the requested noninteractive CLI and model. Keep `-n` equal to the number of tasks and `-j` at or below the requested concurrency. Start with two slots for a small batch. A batch gives every worker the same command and a one-based `AGENT_INDEX`.

For example, when the user requests Codex workers, pass one prompt per positional argument. The shell selects the prompt as data. Keep the script constant, quote the arguments and avoid `eval`.

```sh
cow-agent -n 2 -j 2 -- sh -ec '
  shift "$((AGENT_INDEX - 1))"
  exec codex exec --ephemeral --sandbox workspace-write --no-subagents -- "${1}"
' worker \
  'Write only overview.md with a short overview of this repository.' \
  'Write only testing.md with instructions for running the project tests.'
```

For tool output that should become a patch, have each worker write a distinct Git-visible file. Terminal output alone produces an empty patch. Keep secrets out of prompts, files and patches.

## Verify and report

Capture the absolute directory printed after `Patches` on stderr, even on nonzero exit. Set `batch` to that exact directory. Inspect task states, exit codes and patch contents first. Adjust the example below to use the selected nonempty patches.

```sh
cow-agent status "$batch"
cow-agent conflicts "$batch"
git apply --stat "$batch/1.patch" "$batch/2.patch"
git apply --check "$batch/1.patch" "$batch/2.patch"
```

Report empty or missing results separately. Read the `conflicts` array even when the command exits successfully. Check the selected patches together against the current checkout. For larger runs, summarize instead of printing every diff.

Return the batch path, task outcomes, changed files, conflicts and checks. Apply only the changes covered by the user's request, after review and a successful combined check. Run relevant tests after applying.

If a task fails, inspect its partial patch. For an interrupted batch, confirm it is idle before using `cow-agent recover "$batch"`. Exit 75 means disk pressure. Resolve the storage issue before resuming. Resume from the original repository with `cow-agent resume "$batch" --` followed by the exact original command and arguments. Retrying can repeat external effects. Preserve workspaces when verification fails.

[CLI guide and recovery details](https://github.com/harsha-iiiv/cow-agent#recover-a-batch)
