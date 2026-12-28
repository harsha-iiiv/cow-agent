# cow-agent

Run a batch of coding agents from the same Git commit on macOS. Each command gets a private APFS clone. When it finishes, cow-agent saves a binary-capable Git patch, replays it against the original commit, and checks that the resulting tree matches the agent's final files before removing the workspace.

## Install

You'll need macOS, APFS, Git 2.31 or later, and Python 3.9 or later. The package uses the Python standard library. With GitHub CLI authenticated to this private repository and uv installed, run these commands in an empty download directory.

```sh
gh release download v0.1.0 -R harsha-iiiv/cow-agent -p '*.whl'
uv tool install ./cow_agent-0.1.0-py3-none-any.whl
cow-agent --version
```

## Try a batch

From a Git repository with at least one commit, run four tasks, two at a time.

```sh
cow-agent -n 4 -j 2 -- sh -c 'echo "$AGENT_INDEX of $AGENT_COUNT" > result.txt'
```

The launcher prints a batch directory containing the starting commit in `base` and patches named `1.patch` through `4.patch`. To review and apply one result from the source repository, substitute the printed directory below.

```sh
batch=/path/to/batch
git apply --stat "$batch/1.patch"
git apply --check "$batch/1.patch"
git apply "$batch/1.patch"
```

Each patch starts from the same commit. Review overlapping edits before combining results.

For a Codex batch, commit a `TASKS.md` file with one numbered task per agent, then run the following command with Codex CLI installed and authenticated.

```sh
cow-agent -n 100 -j 8 -- sh -c 'codex exec "Complete task $AGENT_INDEX from TASKS.md"'
```

## Options

| Option | Behavior |
| --- | --- |
| `-n`, `--count` | Total commands, default 1. Each receives a one-based `AGENT_INDEX` and the batch size in `AGENT_COUNT`. |
| `-j`, `--jobs` | Maximum simultaneous commands, default 8. Multi-command batches use closed stdin. Output streams share the terminal. |
| `--output DIR` | Parent for unique batch directories, default `~/.local/state/cow-agent`. Choose a path outside the repo on the same APFS volume. |
| `--install` | Prepare dependencies once per batch using pnpm for `pnpm-lock.yaml` and uv for `uv.lock` at the repo root. Both use frozen lockfiles. |

## Workspace and recovery

- The starting point is committed `HEAD`. Local edits and untracked source files stay in the source repo. The launcher reuses real directories named `node_modules`, `.venv`, `.next`, `.turbo`, `.vite`, `.cache` and Cargo `target` alongside tracked files. APFS shares file data until writes. Metadata, changes, and patches use additional disk space.
- Commands run as your user and inherit access to the host. Use trusted commands and repositories. Symlinks can point outside the workspace. Git history comes from the source object store, so keep the source repo available during the batch. Submodules start uninitialized.
- Each patch represents the final Git tree, including committed edits, staged and unstaged changes, and new non-ignored files. Commit history, ignored outputs, and empty directories are omitted. A zero-byte patch means there were no changes to export.
- A command that exits with an error still gets a patch. The batch returns the first nonzero status in task order. Ctrl-C requests cancellation and returns 130. If patch export or verification fails, inspect the retained `work-N` directory in the batch. A forced process kill can also leave temporary directories there.

This is an independent tool. For interactive workspace management, branch extraction, and MCP integration, see [cow](https://github.com/joeinnes/cow). Its v0.1.10 Git patch command exports commits. cow-agent handles the batch lifecycle and includes unfinished edits in the final patch.

## Development

```sh
python3 test_cow_agent.py -v
uv build
```
