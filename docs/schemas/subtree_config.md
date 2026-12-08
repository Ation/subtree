# `subtree_config.json` schema

The [Subtree config file](../glossary.md#subtree-config-file) lives at the [root directory](../glossary.md#root-directory) and is the source of truth for Subtree's view of the [target repository](../glossary.md#target-repository).

## Example

```json
{
    "meta_information": {
        "repository_name": "my_app",
        "main_worktree": "master"
    },
    "settings": {
        "copy_directories": [".venv", ".idea"],
        "protected_directories": [".scratch"],
        "copy_uncommitted_changes": true,
        "herdr_integration": true,
        "herdr_tabs": ["agent", "files", "review"]
    },
    "worktrees": [
        {
            "name": "master",
            "created_from": null,
            "project_file": "my_app_master.sublime-project"
        },
        {
            "name": "feature_1",
            "created_from": "master",
            "project_file": "my_app_feature_1.sublime-project"
        }
    ]
}
```

## Fields

### `meta_information.repository_name` *(string)*

Identifier set during [`init`](../requirements.md#2-init-operation); see [Repository name](../glossary.md#repository-name). Used as the prefix in every entry of `worktrees[].project_file`.

### `meta_information.main_worktree` *(string)*

[Branch name](../glossary.md#branch-name) of the [main worktree](../glossary.md#main-worktree). Set by [R020002](../requirements.md#2-init-operation).

### `worktrees` *(array of objects)*

One entry per managed worktree. Order is not significant.

### `worktrees[].name` *(string)*

Branch name tracked by the worktree. Equals the worktree directory name on disk (see [R010002](../requirements.md#1-restrictions-and-general-requirements)).

### `worktrees[].created_from` *(string or null)*

Name of the [source worktree](../glossary.md#source-worktree) (the entry in `worktrees[].name` selected as the base during [`create`](../requirements.md#3-create-operation)). `null` for the [main worktree](../glossary.md#main-worktree).

### `worktrees[].project_file` *(string)*

Basename of the matching sublime-project file under `sublime_projects/`. Computed per [R010003](../requirements.md#1-restrictions-and-general-requirements): `<repository_name>_<name>.sublime-project`, with every `/` in `<name>` replaced by `__`.

### `settings` *(object, optional)*

Repository-wide behaviour knobs. When read, the whole object is optional; an absent or empty `settings` means "every key at its default". [`init`](../requirements.md#2-init-operation) writes the object with every documented key at its default ([R020003](../requirements.md#2-init-operation)), and any operation that rewrites the file fills in absent keys with their defaults ([R010005](../requirements.md#1-restrictions-and-general-requirements)), so a hand-trimmed config grows the keys back on the next write. Unknown keys inside `settings` are reserved for future use and must be preserved on rewrite, but the current implementation will not act on them.

### `settings.copy_directories` *(array of strings, optional, default `[]`)*

Relative directory paths (relative to a worktree's root) that Subtree copies from the source worktree into the new worktree during [`create`](../requirements.md#3-create-operation) and [`open`](../requirements.md#4-open-operation). Each entry must be a relative path with no empty segments, no `.` or `..` segments, and no leading `/` or `\`.

An entry may contain glob wildcards (`*`, `?`, `[...]`), e.g. `build/_deps/*-src`. Wildcard entries are expanded against the source worktree at copy time into the set of matching **directories**; non-directory matches are ignored, and a pattern matching nothing is skipped silently. As with shell globbing, `*` does not match across `/` and does not match leading-dot segments. Matches are processed in sorted order.

At copy time (see [R030021](../requirements.md#3-create-operation) / [R040021](../requirements.md#4-open-operation)):

- Entries missing from the source worktree are skipped silently.
- Entries that are **not** gitignored in the source worktree are skipped with a warning. Subtree refuses to copy git-tracked content to avoid shadowing the new worktree's checkout.
- Entries that already exist at the target path are skipped with a warning (defensive — gitignored entries should not exist there after `git worktree add`).
- Otherwise the directory is copied recursively, preserving symlinks.

After copying finishes, Subtree rewrites the source worktree's absolute path inside the new worktree's files — both git-tracked files and files under the directories copied here (see [R030023](../requirements.md#3-create-operation) / [R040023](../requirements.md#4-open-operation)). Which files qualify is governed by `REWRITE_FILE_EXTENSIONS` in `subtree.py`, not by this config: the rewrite has no `settings` key.

Intended for local-only artefacts such as Python virtualenvs (`.venv`), IDE caches (`.idea`), or build caches that are slow to rebuild from scratch.

### `settings.protected_directories` *(array of strings, optional, default `[]`)*

[Protected directories](../glossary.md#protected-directory): directory paths (relative to a worktree's root) that block [`remove`](../requirements.md#6-remove-operation) while non-empty ([R060018](../requirements.md#6-remove-operation)). Entries follow the same path rules as `settings.copy_directories`, but no glob expansion is performed. An absent key or empty array means no directory is protected.

### `settings.copy_uncommitted_changes` *(boolean, optional, default `true`)*

When `true` (the default), [`create`](../requirements.md#3-create-operation) carries the [source worktree](../glossary.md#source-worktree)'s [uncommitted changes](../glossary.md#uncommitted-change) into the new worktree before the path rewrite runs ([R030024](../requirements.md#3-create-operation)): modified, staged, renamed, and untracked files are copied as working-tree content, and files deleted in the source are deleted in the new worktree. Everything arrives unstaged. Set the key to `false` to opt out. Gitignored files are never part of this set (use `settings.copy_directories` for those) and submodules are ignored ([R010004](../requirements.md#1-restrictions-and-general-requirements)).

The key has no effect on [`open`](../requirements.md#4-open-operation) ([R040024](../requirements.md#4-open-operation)). A present value that is not a JSON boolean is a schema error and aborts the operation ([R030004](../requirements.md#3-create-operation)).

### `settings.herdr_integration` *(boolean, optional, default `true`)*

When `true` (the default), [`create`](../requirements.md#3-create-operation), [`open`](../requirements.md#4-open-operation), and [`remove`](../requirements.md#6-remove-operation) mirror their worktree changes into [Herdr](https://herdr.dev) as described in the [herdr integration](../requirements.md#9-herdr-integration) section: a new worktree is opened, without taking focus, in every local and [saved-machine](../glossary.md#saved-machine) [herdr workspace](../glossary.md#herdr-workspace) whose [checkout path](../glossary.md#checkout-path) is this repository's [main worktree](../glossary.md#main-worktree) ([R090007](../requirements.md#9-herdr-integration)), and a removed worktree's workspaces are closed ([R090008](../requirements.md#9-herdr-integration)). The integration is best-effort and silently inactive when herdr is not installed or not running ([R090003](../requirements.md#9-herdr-integration)). Set the key to `false` to keep Subtree from spawning `herdr` at all for this repository ([R090002](../requirements.md#9-herdr-integration)). A present value that is not a JSON boolean is a schema error and aborts the operation.

### `settings.herdr_tabs` *(array of strings, optional, default `["agent", "files", "review"]`)*

Tab labels, in order, for a [worktree workspace](../glossary.md#worktree-workspace) that the [herdr integration](../requirements.md#9-herdr-integration) newly creates after [`create`](../requirements.md#3-create-operation) or [`open`](../requirements.md#4-open-operation) ([R090011](../requirements.md#9-herdr-integration)): the workspace's initial tab is renamed to the first label and one plain-shell tab, rooted at the new worktree directory, is created for each further label. A workspace that was already open is left alone. An empty array disables the tab layout; it has no effect when `settings.herdr_integration` is `false`. A present value that is not an array of non-empty strings is a schema error and aborts the operation.
