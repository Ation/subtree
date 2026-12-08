# Glossary

Terms used throughout Subtree's documentation and source code. Other docs assume these definitions.

### Subtree

Name of this plugin / project.

### Target repository

Any git repository that Subtree operates on.

### Repository name

Identifier set during [`init`](requirements.md#2-init-operation). Used as the prefix for every sublime-project file Subtree creates (see [sublime project filename convention](structure.md)).

### Root directory

Top-level directory of the target repository. After `init`, it holds [`subtree_config.json`](schemas/subtree_config.md), [`sublime_projects/`](structure.md), and [`worktrees/`](structure.md).

### Current directory

Directory Subtree is currently acting on — typically the working directory of the user's editor session. (Not to be confused with the `git subtree` git subcommand, which is unrelated to this project.)

### Worktree directory

Filesystem path of a single git worktree. Its path under `worktrees/` equals the branch name it tracks (see [R010002](requirements.md#1-restrictions-and-general-requirements)), with `/` interpreted as a path separator. Examples: `worktrees/master`, `worktrees/feature/foo`.

### Branch name

Name of the git branch checked out in a worktree. By [R010002](requirements.md#1-restrictions-and-general-requirements) it equals the worktree directory's path under `worktrees/`. `/` is allowed and creates nested directories. The corresponding sublime-project filename substitutes `/` with `__` (see [R010003](requirements.md#1-restrictions-and-general-requirements)).

### Current project

The `.sublime-project` file corresponding to the worktree that contains the current directory.

### Main worktree

Worktree that owns the `.git` directory and tracks the repository's main (master) branch. Cannot be removed by Subtree ([R010001](requirements.md#1-restrictions-and-general-requirements)).

### Source worktree

Existing worktree selected by the user as the base for a new worktree, or as the project-file template for one.

- In [`create`](requirements.md#3-create-operation) the same source worktree is both the base for the git operation (its branch is the start point for the new branch, or its existing branch is checked out) and the template for the project file.
- In [`open`](requirements.md#4-open-operation) the picked branch supplies the git base; a separate source worktree, picked from a second quick panel, supplies only the project-file template.

In both cases, the chosen source worktree's name is recorded in [`subtree_config.json`](schemas/subtree_config.md) as `worktrees[].created_from` of the new entry.

### Orphaned project/workspace file

A `.sublime-project` or `.sublime-workspace` file in [`sublime_projects/`](structure.md) that no `worktrees[]` entry of [`subtree_config.json`](schemas/subtree_config.md) references — left behind, for example, by a hand-edited config or a worktree deleted along with its config entry but not its files. [`prune`](requirements.md#8-prune-operation) deletes orphaned files ([R080011](requirements.md#8-prune-operation)). Unlike a [stale entry](#stale-entry), an orphaned file has no config entry at all. The [main worktree](#main-worktree)'s files are always referenced and never orphaned ([R010001](requirements.md#1-restrictions-and-general-requirements)).

### Stale entry

An entry in `worktrees[]` of [`subtree_config.json`](schemas/subtree_config.md) whose [worktree directory](#worktree-directory) no longer exists on disk — a dangling reference left behind when a worktree is deleted outside Subtree. [`prune`](requirements.md#8-prune-operation) removes stale entries and their leftover project/workspace files. The [main worktree](#main-worktree) is never treated as stale ([R010001](requirements.md#1-restrictions-and-general-requirements)).

### Path rewrite

Replacement, inside a file's contents, of the [source worktree](#source-worktree)'s absolute directory path with the new worktree's absolute directory path. Only the source worktree's own path is ever replaced; paths of other worktrees are left as they are.

[`create`](requirements.md#3-create-operation) and [`open`](requirements.md#4-open-operation) perform two path rewrites that differ in how a match is recognised:

- On the new sublime-project file ([R030017](requirements.md#3-create-operation) / [R040017](requirements.md#4-open-operation)) the match is a **naive substring swap**, so a sibling path such as `worktrees/master_old` is also rewritten when the source worktree is `master` (see the [sublime project schema](schemas/sublime_project.md)).
- On every [rewritable file](#rewritable-file) in the new worktree ([R030023](requirements.md#3-create-operation) / [R040023](requirements.md#4-open-operation)) the match is **boundary-aware**, so sibling paths are left intact.

### Rewritable file

A regular (non-symlink) file in a newly created [worktree directory](#worktree-directory) that is subject to the [path rewrite](#path-rewrite) of [R030023](requirements.md#3-create-operation): it is either tracked in the worktree's git index, lies inside a directory copied per `settings.copy_directories`, or was copied as an [uncommitted change](#uncommitted-change) per `settings.copy_uncommitted_changes`, and its name ends in one of the extensions listed in Subtree's source code. Files without an extension are never rewritable.

### Uncommitted change

A path in a [worktree directory](#worktree-directory) that `git status --porcelain` reports: a tracked file that is modified, staged, renamed, or deleted relative to `HEAD`, or an untracked file that is not gitignored. Gitignored files are never uncommitted changes (they are the domain of `settings.copy_directories`). Submodules are out of scope for Subtree ([R010004](requirements.md#1-restrictions-and-general-requirements)), so `create` ignores changed submodules when carrying uncommitted changes. [`remove`](requirements.md#6-remove-operation) refuses to delete a worktree that has uncommitted changes ([R060008](requirements.md#6-remove-operation)); [`create`](requirements.md#3-create-operation) can carry the [source worktree](#source-worktree)'s uncommitted changes into the new worktree when `settings.copy_uncommitted_changes` is enabled ([R030024](requirements.md#3-create-operation)).

### Protected directory

A directory, given as a path relative to a [worktree directory](#worktree-directory) in `settings.protected_directories` of the [Subtree config file](#subtree-config-file), whose non-empty presence blocks [`remove`](requirements.md#6-remove-operation) ([R060018](requirements.md#6-remove-operation)). None by default.

### Herdr workspace

The top-level container of [Herdr](https://herdr.dev), a terminal workspace manager: one workspace per repository, task, or investigation, owning tabs and panes. Identified by an opaque, per-server id such as `w1`. A workspace opened through herdr's worktree commands carries git provenance — a [checkout path](#checkout-path), a repository root, and a linked-worktree flag — and is grouped under the workspace of its repository's primary checkout (its *parent* workspace). Workspaces created any other way carry no path and are invisible to Subtree's [herdr integration](requirements.md#9-herdr-integration).

### Worktree workspace

The [herdr workspace](#herdr-workspace) backing a single non-main [worktree directory](#worktree-directory): its [checkout path](#checkout-path) is that worktree directory and its repository root is the [main worktree](#main-worktree). Subtree opens one under each parent workspace after [`create`](requirements.md#3-create-operation) / [`open`](requirements.md#4-open-operation) ([R090007](requirements.md#9-herdr-integration)), lays out its tabs when it is newly created ([R090011](requirements.md#9-herdr-integration)), and closes it after [`remove`](requirements.md#6-remove-operation) ([R090008](requirements.md#9-herdr-integration)). Distinct from the [source worktree](#source-worktree), which is a git worktree, not a herdr workspace.

### Checkout path

The filesystem path of the git checkout backing a [herdr workspace](#herdr-workspace), as reported by `herdr workspace list` under `worktree.checkout_path`. Subtree's [herdr integration](requirements.md#9-herdr-integration) selects a workspace by comparing its checkout path with the [main worktree](#main-worktree) directory ([R090006](requirements.md#9-herdr-integration)) or with a removed [worktree directory](#worktree-directory) ([R090008](requirements.md#9-herdr-integration)).

### Saved machine

A remote host that a herdr client knows how to reach over SSH and that runs its own, independent herdr server with its own [workspaces](#herdr-workspace) and ids. Subtree addresses each enabled saved machine separately through `herdr --machine <profile-id>` ([R090004](requirements.md#9-herdr-integration)) and assumes its filesystem mirrors the local layout when comparing paths ([R090006](requirements.md#9-herdr-integration)).

### Subtree config file

[`subtree_config.json`](schemas/subtree_config.md) at the root directory; the source of truth for Subtree's view of the repository.
