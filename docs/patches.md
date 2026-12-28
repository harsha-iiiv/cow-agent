# Check and recover agent patches

Use the printed batch directory and a one-based agent number. Keep the batch journal, source repository and original commit available. Each command prints JSON on success.

Keep original patches intact and edit a separate copy. When the journal contains a SHA-256 digest, cow-agent checks the patch bytes before replay. Even a comment Git ignores changes the digest. Older snapshots with only a recorded tree ID still use Git tree verification.

```sh
batch=/absolute/path/to/batch-abc
cow-agent conflicts "$batch"
cow-agent snapshot "$batch" 3 before-refactor
cow-agent restore "$batch" 3 "$HOME/review-3" --snapshot before-refactor
cow-agent restore "$batch" 3 "$HOME/final-3"
git -C "$HOME/review-3" diff --cached
```

## Conflicts

`patches` lists available final patch numbers, including empty results. `missing` lists agents without a final patch. The command replays each patch from `base` and checks recorded tree IDs. Git reads the source history and writes new objects and index entries in a temporary repository.

`overlaps` lists pairs of agents and the files they both touch, including file/directory collisions. For each pair, cow-agent applies the lower number first, then tries the higher number with `git apply --cached`. Only failed combinations appear in `conflicts`, with Git's error. Analysis exits successfully even when it finds conflicts. Check the array length in automation. Pairwise success can still leave higher-order conflicts or semantic incompatibilities.

## Snapshots

`snapshot` reads a retained or running `work-3` with a private index. If the workspace is gone, it copies the final patch. It verifies replay, publishes a read-only `snapshots/3-before-refactor.patch` once and records its tree in the journal. Choose a fresh name of 1–64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit.

A live snapshot reads files as the agent runs. Pause writes for a consistent point in time, or retry if files change during export. Snapshots capture Git-visible content, including binary data and uncommitted edits. Ignored build outputs, empty directories and commit history are omitted.

## Restore

Choose a new destination outside the source and batch, with an existing parent on the same copy-on-write volume as the source. Use real paths throughout. The commands reject linked patch files and changes that introduce symlinks or submodules.

Restore verifies the selected snapshot or final patch before creating the destination. It stages the changes in a private checkout at the original commit and checks the resulting tree. The checkout shares history through Git object alternates and skips dependency caches. If checkout creation fails partway, inspect the partial destination and retry at a fresh path.
