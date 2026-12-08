import copy
import glob
import json
import os
import re
import shutil
import subprocess
import time

import sublime
import sublime_plugin


CONFIG_FILENAME = "subtree_config.json"
WORKTREES_DIRNAME = "worktrees"
SUBLIME_PROJECTS_DIRNAME = "sublime_projects"
RESERVED_DIRNAMES = (WORKTREES_DIRNAME, SUBLIME_PROJECTS_DIRNAME)

_INVALID_REPO_NAME_RE = re.compile(r"[\\/]|[\x00-\x1f]")

# R090011: default tab labels for a newly created herdr worktree workspace.
DEFAULT_HERDR_TABS = ("agent", "files", "review")

# Every documented `settings` key with its default. `init` writes all of them
# (R020003.4) and every config rewrite fills absent ones back in (R010005).
SETTINGS_DEFAULTS = (
    ("copy_directories", lambda: []),
    ("protected_directories", lambda: []),
    ("copy_uncommitted_changes", lambda: True),
    ("herdr_integration", lambda: True),
    ("herdr_tabs", lambda: list(DEFAULT_HERDR_TABS)),
)
_BOOLEAN_SETTINGS = ("copy_uncommitted_changes", "herdr_integration")
_COPY_GLOB_MAGIC = re.compile(r"[*?\[]")

# R090003: where to look for the herdr executable when it is not on PATH
# (Sublime's PATH often lacks per-user install dirs).
HERDR_FALLBACK_DIRS = ("~/.local/bin", "~/.cargo/bin")
# R090005: seconds per herdr invocation, local server vs. SSH-attached machine.
HERDR_LOCAL_TIMEOUT = 5
HERDR_REMOTE_TIMEOUT = 15

# R030023: filename suffixes eligible for a path rewrite in a new worktree.
# Edit this tuple to widen or narrow the rewrite; matching is case-sensitive
# and files without an extension are never rewritten.
REWRITE_FILE_EXTENSIONS = (".md", ".txt", ".sh", ".bash", ".py")

# A worktree path occurrence is only replaced when the byte that follows it
# cannot continue a path component, so `.../master` never matches inside
# `.../master2`, `.../master-old`, or `.../master.bak` (R030023).
_PATH_CONTINUATION_RE = re.compile(rb"[A-Za-z0-9_.\-]")


class GitError(RuntimeError):
    pass


def _git_branch(cwd):
    """Return the current branch name in `cwd`, or None if HEAD is detached."""
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "branch", "--show-current"],
            capture_output=True,
            text=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        raise GitError("git failed: " + (result.stderr.strip() or "unknown error"))
    branch = result.stdout.strip()
    return branch or None


def _validate_repo_name(name):
    """Return an error message if `name` is invalid (R020006), else None."""
    if not name:
        return "Repository name must not be empty."
    if _INVALID_REPO_NAME_RE.search(name):
        return "Repository name must not contain '/', '\\', or control characters."
    return None


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4)
        f.write("\n")


def _normalize_settings(config):
    """R010005: fill absent `settings` keys with their defaults, in place.

    Present keys (including unknown ones) are left untouched.
    """
    settings = config.get("settings")
    if not isinstance(settings, dict):
        settings = {}
        config["settings"] = settings
    for key, default in SETTINGS_DEFAULTS:
        if key not in settings:
            settings[key] = default()
    return config


def _write_config(root, config):
    """Rewrite subtree_config.json with absent settings normalised in (R010005)."""
    _normalize_settings(config)
    _write_json(os.path.join(root, CONFIG_FILENAME), config)


def _preflight(target):
    """Validate `target` for init. Returns (error_message, r_code) or (None, None)."""
    if not os.path.isdir(os.path.join(target, ".git")):
        return ("Not a git working tree: no .git directory at {}.".format(target), "R020001")
    if os.path.exists(os.path.join(target, CONFIG_FILENAME)):
        return ("Already initialized: {} exists.".format(CONFIG_FILENAME), "R020007")
    for name in RESERVED_DIRNAMES:
        if os.path.exists(os.path.join(target, name)):
            return ("Reserved name collision: {}/ already exists.".format(name), "R020008")
    return (None, None)


def _do_init(target, repo_name, branch):
    """Perform the conversion described by R020003. Returns the absolute path
    of the created sublime-project file. Raises OSError on failure."""
    entries = os.listdir(target)
    worktrees_dir = os.path.join(target, WORKTREES_DIRNAME)
    sublime_projects_dir = os.path.join(target, SUBLIME_PROJECTS_DIRNAME)
    main_worktree_dir = os.path.join(worktrees_dir, branch)

    os.mkdir(worktrees_dir)
    os.mkdir(sublime_projects_dir)
    os.makedirs(main_worktree_dir)

    for entry in entries:
        os.rename(
            os.path.join(target, entry),
            os.path.join(main_worktree_dir, entry),
        )

    project_filename = _branch_to_project_filename(repo_name, branch)  # R010003
    config = {
        "meta_information": {
            "repository_name": repo_name,
            "main_worktree": branch,
        },
        "settings": {},
        "worktrees": [
            {
                "name": branch,
                "created_from": None,
                "project_file": project_filename,
            },
        ],
    }
    _write_config(target, config)  # R020003.4: every settings key at its default

    project_path = os.path.join(sublime_projects_dir, project_filename)
    _write_json(project_path, {"folders": [{"path": main_worktree_dir}]})
    return project_path


def _validate_branch_name(name):
    """Return an error message if `name` is invalid (R030010), else None.

    The branch name is the worktree's path under `worktrees/` (R010002) and,
    with `/` substituted by `__`, the project-file filename component (R010003).
    Allow `/`, reject `\\` and control chars, and reject pathological segments.
    """
    if not name:
        return "Branch name must not be empty."
    if "\\" in name:
        return "Branch name must not contain '\\'."
    for ch in name:
        if ord(ch) < 0x20:
            return "Branch name must not contain control characters."
    for seg in name.split("/"):
        if seg == "":
            return "Branch name must not contain empty path segments (no leading, trailing, or doubled '/')."
        if seg in (".", ".."):
            return "Branch name must not contain '.' or '..' path segments."
    return None


def _branch_to_project_filename(repo_name, branch):
    """R010003: '<repo>_<branch>.sublime-project' with '/' in branch -> '__'."""
    return "{}_{}.sublime-project".format(repo_name, branch.replace("/", "__"))


def _is_valid_relative_subpath(path):
    """True iff `path` is a relative POSIX-style subpath usable inside a worktree.

    Used to validate `settings.copy_directories` entries. Rejects empty strings,
    leading '/', backslashes, control characters, and empty / '.' / '..' segments.
    Forward slashes are the only segment separator (per the schema).
    """
    if not isinstance(path, str) or not path:
        return False
    if path.startswith("/") or "\\" in path:
        return False
    for ch in path:
        if ord(ch) < 0x20:
            return False
    for seg in path.split("/"):
        if seg == "" or seg in (".", ".."):
            return False
    return True


def _find_root(start_dir):
    """Walk upward from `start_dir` until a directory containing CONFIG_FILENAME
    is found (R030002). Return its absolute path, or None if none is found
    before reaching the filesystem root."""
    current = os.path.abspath(start_dir)
    while True:
        if os.path.isfile(os.path.join(current, CONFIG_FILENAME)):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent


def _read_config(root):
    """Read and minimally validate subtree_config.json at `root` (R030004).

    Returns the parsed dict. Raises ValueError on JSON or structural errors;
    lets OSError bubble.
    """
    with open(os.path.join(root, CONFIG_FILENAME), "r", encoding="utf-8") as f:
        try:
            data = json.load(f)
        except json.JSONDecodeError as e:
            raise ValueError("subtree_config.json is not valid JSON: {}".format(e))
    if not isinstance(data, dict):
        raise ValueError("subtree_config.json must contain a JSON object.")
    meta = data.get("meta_information")
    if not isinstance(meta, dict):
        raise ValueError("subtree_config.json is missing 'meta_information'.")
    if not isinstance(meta.get("repository_name"), str):
        raise ValueError("subtree_config.json: meta_information.repository_name must be a string.")
    if not isinstance(meta.get("main_worktree"), str):
        raise ValueError("subtree_config.json: meta_information.main_worktree must be a string.")
    worktrees = data.get("worktrees")
    if not isinstance(worktrees, list):
        raise ValueError("subtree_config.json: 'worktrees' must be an array.")
    for i, entry in enumerate(worktrees):
        if not isinstance(entry, dict):
            raise ValueError("subtree_config.json: worktrees[{}] must be an object.".format(i))
        for key in ("name", "project_file"):
            if not isinstance(entry.get(key), str):
                raise ValueError(
                    "subtree_config.json: worktrees[{}].{} must be a string.".format(i, key)
                )
        if "created_from" not in entry:
            raise ValueError(
                "subtree_config.json: worktrees[{}].created_from is missing.".format(i)
            )
        cf = entry["created_from"]
        if cf is not None and not isinstance(cf, str):
            raise ValueError(
                "subtree_config.json: worktrees[{}].created_from must be string or null.".format(i)
            )
    settings = data.get("settings")
    if settings is not None:
        if not isinstance(settings, dict):
            raise ValueError("subtree_config.json: 'settings' must be an object.")
        for key in ("copy_directories", "protected_directories"):
            entries = settings.get(key)
            if entries is None:
                continue
            if not isinstance(entries, list):
                raise ValueError(
                    "subtree_config.json: settings.{} must be an array.".format(key)
                )
            for i, entry in enumerate(entries):
                if not isinstance(entry, str):
                    raise ValueError(
                        "subtree_config.json: settings.{}[{}] must be a string.".format(key, i)
                    )
                if not _is_valid_relative_subpath(entry):
                    raise ValueError(
                        "subtree_config.json: settings.{}[{}] is not a valid relative path: {!r}".format(key, i, entry)
                    )
        tabs = settings.get("herdr_tabs")
        if tabs is not None:
            if not isinstance(tabs, list) or not all(
                isinstance(t, str) and t.strip() for t in tabs
            ):
                raise ValueError(
                    "subtree_config.json: settings.herdr_tabs must be an array of non-empty strings."
                )
        for key in _BOOLEAN_SETTINGS:
            flag = settings.get(key)
            if flag is not None and not isinstance(flag, bool):
                raise ValueError(
                    "subtree_config.json: settings.{} must be a boolean.".format(key)
                )
    return data


def _get_copy_directories(config):
    """Return `settings.copy_directories` from the parsed config, or [] if absent."""
    settings = config.get("settings") or {}
    return settings.get("copy_directories") or []


def _get_protected_directories(config):
    """R060018. Return `settings.protected_directories`, or [] if absent."""
    settings = config.get("settings") or {}
    return settings.get("protected_directories") or []


def _get_copy_uncommitted_changes(config):
    """R030024. Return `settings.copy_uncommitted_changes`, or True if absent."""
    settings = config.get("settings") or {}
    return bool(settings.get("copy_uncommitted_changes", True))


def _get_herdr_tabs(config):
    """R090011. Return `settings.herdr_tabs`, or the default labels if absent."""
    settings = config.get("settings") or {}
    tabs = settings.get("herdr_tabs")
    return list(DEFAULT_HERDR_TABS) if tabs is None else list(tabs)


def _get_herdr_integration(config):
    """R090002. Return `settings.herdr_integration`, or True if absent."""
    settings = config.get("settings") or {}
    return bool(settings.get("herdr_integration", True))


def _is_gitignored(worktree_dir, relpath):
    """R030021: return True iff `relpath` is ignored by git in `worktree_dir`.

    Wraps `git -C <worktree_dir> check-ignore -q -- <relpath>`. Exit 0 means
    ignored, 1 means not ignored, any other exit code is treated as a git
    error and raised as GitError.
    """
    try:
        result = subprocess.run(
            ["git", "-C", worktree_dir, "check-ignore", "-q", "--", relpath],
            capture_output=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    stderr = result.stderr.decode("utf-8", "replace").strip() if result.stderr else ""
    raise GitError(
        "git check-ignore failed: " + (stderr or "exit {}".format(result.returncode))
    )


def _count_copyable_files(path):
    """Count non-symlink regular files under `path`.

    Matches the set of files `shutil.copytree(symlinks=True)` invokes its
    `copy_function` on (symlinked files and dirs are handled separately by
    `os.symlink`, so they're excluded here to keep `done/total` honest).
    """
    n = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for f in filenames:
            if not os.path.islink(os.path.join(dirpath, f)):
                n += 1
    return n


def _expand_copy_entry(source_dir, rel):
    """Expand a single `copy_directories` entry into concrete relative paths.

    Entries containing glob magic (`*`, `?`, `[...]`) are matched against
    `source_dir`; only matching directories are kept, sorted for deterministic
    ordering. A wildcard entry that matches nothing yields an empty list (a
    silent skip, mirroring a missing literal entry per R030021.1). Non-wildcard
    entries are returned verbatim as a single-element list regardless of whether
    they exist, so the caller's missing-entry handling still applies.

    Returned paths use `/` separators, matching the entry format.
    """
    if not _COPY_GLOB_MAGIC.search(rel):
        return [rel]
    pattern = os.path.join(source_dir, *rel.split("/"))
    expanded = []
    for match in sorted(glob.glob(pattern)):
        if os.path.isdir(match):
            expanded.append(os.path.relpath(match, source_dir).replace(os.sep, "/"))
    return expanded


def _copy_listed_directories(source_dir, new_dir, entries, progress=None,
                             on_copied=None):
    """R030021 / R040021: copy each gitignored entry from `source_dir` to `new_dir`.

    Returns a list of human-readable warning strings (empty if every entry was
    either copied or silently skipped). Never raises; collection-of-warnings
    is the only failure channel so the caller can continue past R030019 /
    R040019 (R030022 / R040022).

    Entries may contain glob wildcards (e.g. `build/_deps/*-src`); each is
    expanded against `source_dir` into the matching directories before copying
    (see `_expand_copy_entry`).

    If `progress` is a callable, it is invoked as `progress(entry, done, total)`
    before each entry starts (`done=0`), periodically while files are copied
    (at most ~10 Hz), and once at completion (`done==total`). Symlink files
    are not counted in `total` (see `_count_copyable_files`).

    If `on_copied` is a callable, it is invoked with the relative path of each
    entry that was copied successfully. Skipped entries never reach it, so the
    caller can scope a follow-up pass (R030023) to content Subtree itself put
    in the new worktree.
    """
    warnings = []
    expanded_entries = []
    for entry in entries:
        expanded_entries.extend(_expand_copy_entry(source_dir, entry))
    for rel in expanded_entries:
        parts = rel.split("/")
        src = os.path.join(source_dir, *parts)
        if not os.path.isdir(src):
            continue  # silent skip per R030021.1
        try:
            ignored = _is_gitignored(source_dir, rel)
        except GitError as e:
            warnings.append(
                "copy_directories: could not check gitignore for {!r}: {}".format(rel, e)
            )
            continue
        if not ignored:
            warnings.append(
                "copy_directories: skipped {!r} (not gitignored in source worktree).".format(rel)
            )
            continue
        dst = os.path.join(new_dir, *parts)
        if os.path.exists(dst):
            warnings.append(
                "copy_directories: skipped {!r} (already exists in new worktree).".format(rel)
            )
            continue
        parent = os.path.dirname(dst)
        if parent:
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError as e:
                warnings.append(
                    "copy_directories: failed to create parent for {!r}: {}".format(rel, e)
                )
                continue
        try:
            if progress is None:
                shutil.copytree(src, dst, symlinks=True)
            else:
                total = _count_copyable_files(src)
                done = [0]
                last = [0.0]
                progress(rel, 0, total)

                def _copy(s, d, **kw):
                    shutil.copy2(s, d, **kw)
                    done[0] += 1
                    now = time.monotonic()
                    # Throttle to ~10 Hz; always emit the final tick.
                    if now - last[0] > 0.1 or done[0] == total:
                        last[0] = now
                        progress(rel, done[0], total)

                shutil.copytree(src, dst, symlinks=True, copy_function=_copy)
                # Ensure callers see done==total even when the throttle suppressed
                # the last in-loop tick (e.g. zero-file or symlink-only trees).
                progress(rel, total, total)
        except OSError as e:
            warnings.append(
                "copy_directories: failed to copy {!r}: {}".format(rel, e)
            )
            continue
        if on_copied is not None:
            on_copied(rel)
    return warnings


def _git_uncommitted_paths(worktree_dir):
    """R030024.1: list the worktree's uncommitted changes as relative paths.

    Wraps `git status --porcelain -z -uall --ignore-submodules=all`, so
    untracked files are listed one by one, gitignored files are absent, and
    submodules are ignored (R010004). A rename or copy entry contributes both
    its new path and its original path. Raises GitError if git is missing or
    the invocation fails.
    """
    try:
        result = subprocess.run(
            ["git", "-C", worktree_dir, "status", "--porcelain=v1", "-z",
             "-uall", "--ignore-submodules=all"],
            capture_output=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise GitError(
            "git status failed: " + (stderr or "exit {}".format(result.returncode))
        )
    tokens = [t for t in result.stdout.split(b"\0") if t]
    paths = []
    i = 0
    while i < len(tokens):
        status = tokens[i][:2]
        paths.append(tokens[i][3:].decode("utf-8", "surrogateescape"))
        i += 1
        # Porcelain v1 with -z emits the original path as a separate token
        # right after a rename/copy entry.
        if (b"R" in status or b"C" in status) and i < len(tokens):
            paths.append(tokens[i].decode("utf-8", "surrogateescape"))
            i += 1
    return paths


def _copy_uncommitted_changes(source_dir, new_dir, progress=None):
    """R030024: carry `source_dir`'s uncommitted changes into `new_dir`.

    For each path git reports: if it exists in `source_dir` it is copied over
    (symlinks reproduced, mode preserved, any existing file overwritten); if
    it is gone from `source_dir` it is deleted from `new_dir`, silently when
    already absent. Directories (e.g. an embedded repository) are skipped.
    Only working-tree content moves; nothing is staged in `new_dir`.

    Returns `(copied, deleted, warnings)` where `copied` lists the relative
    paths that now exist in `new_dir` because of this step (R030023 candidates)
    and `deleted` is the number of paths removed. Never raises: a git failure
    or a per-path OSError becomes a warning (R030022).

    `progress`, if given, follows the `_copy_listed_directories` contract.
    """
    warnings = []
    try:
        paths = _git_uncommitted_paths(source_dir)
    except GitError as e:
        warnings.append("uncommitted changes: could not list changes: {}".format(e))
        return [], 0, warnings

    copied = []
    deleted = 0
    seen = set()
    total = len(paths)
    if progress is not None and total:
        progress("uncommitted changes", 0, total)
    for done, rel in enumerate(paths, 1):
        if rel in seen:
            continue
        seen.add(rel)
        parts = rel.split("/")
        src = os.path.join(source_dir, *parts)
        dst = os.path.join(new_dir, *parts)
        try:
            if os.path.islink(src):
                _replace_with_symlink(dst, os.readlink(src))
                copied.append(rel)
            elif os.path.isfile(src):
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                if os.path.islink(dst):
                    os.remove(dst)  # never write through a checkout's symlink
                shutil.copy2(src, dst)
                copied.append(rel)
            elif os.path.isdir(src):
                continue  # R030024.2: directories (embedded repos) are skipped
            elif os.path.lexists(dst):
                os.remove(dst)
                deleted += 1
        except OSError as e:
            warnings.append("uncommitted changes: failed on {!r}: {}".format(rel, e))
        if progress is not None:
            progress("uncommitted changes", done, total)
    return copied, deleted, warnings


def _replace_with_symlink(dst, target):
    """Create symlink `dst` -> `target`, replacing any existing file or link."""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst):
        os.remove(dst)
    os.symlink(target, dst)


def _has_rewritable_extension(name):
    """Return True iff `name` ends in one of `REWRITE_FILE_EXTENSIONS` (R030023).

    Matching is case-sensitive, so `NOTES.MD` is not rewritten. A name with no
    extension never matches, which includes a dotfile named exactly like one of
    the extensions (`.py` is a whole filename, not a `.py` file).
    """
    return any(
        name.endswith(ext) and len(name) > len(ext)
        for ext in REWRITE_FILE_EXTENSIONS
    )


def _rewrite_path_bytes(data, old, new):
    """Return `data` with boundary-terminated occurrences of `old` replaced by `new`.

    Operates on bytes so encodings, line endings, and binary content pass
    through untouched. An occurrence is replaced only when the byte after it
    cannot continue a path component (see `_PATH_CONTINUATION_RE`); end of
    data counts as a boundary. This is stricter than the naive substring swap
    of R030017 and keeps sibling worktree paths intact (R030023).
    """
    if not old or old not in data:
        return data
    out = bytearray()
    i = 0
    while True:
        j = data.find(old, i)
        if j < 0:
            out += data[i:]
            return bytes(out)
        end = j + len(old)
        if _PATH_CONTINUATION_RE.match(data[end:end + 1]):
            out += data[i:end]
        else:
            out += data[i:j] + new
        i = end


def _git_tracked_files(worktree_dir):
    """Return the worktree's index entries as relative `/`-separated paths (R030023).

    Wraps `git -C <worktree_dir> ls-files -z`. Raises GitError if git is
    missing or the invocation fails.
    """
    try:
        result = subprocess.run(
            ["git", "-C", worktree_dir, "ls-files", "-z"],
            capture_output=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        raise GitError(
            "git ls-files failed: " + (stderr or "exit {}".format(result.returncode))
        )
    return [
        entry.decode("utf-8", "surrogateescape")
        for entry in result.stdout.split(b"\0")
        if entry
    ]


def _walk_relative_files(new_dir, rel_dir):
    """Yield `/`-separated paths of every file under `<new_dir>/<rel_dir>`.

    Supplies the copied-directory half of the R030023 candidate set. Symlinked
    subdirectories are not followed; symlinked files are filtered by the caller.
    """
    base = os.path.join(new_dir, *rel_dir.split("/"))
    for dirpath, _dirnames, filenames in os.walk(base, followlinks=False):
        for name in filenames:
            full = os.path.join(dirpath, name)
            yield os.path.relpath(full, new_dir).replace(os.sep, "/")


def _rewrite_worktree_paths(new_dir, source_dir, copied_dirs=(), copied_files=()):
    """R030023: swap `source_dir` for `new_dir` inside the new worktree's files.

    Candidates are the new worktree's tracked files, every file under each
    directory in `copied_dirs` (relative paths of entries copied per R030021),
    and every relative path in `copied_files` (carried per R030024).
    A candidate is a rewritable file only if it is a regular non-symlink file
    whose name satisfies `_has_rewritable_extension`; the substitution follows
    `_rewrite_path_bytes`, and a file is written back only when it changed.

    Returns `(count, warnings)`. Never raises: a failure to enumerate tracked
    files or to read/write one file yields a warning and the pass continues,
    mirroring the warning contract of `_copy_listed_directories`
    (R030022 / R040022). Rewritten tracked files show up as modified in
    `git status`, which is expected.
    """
    warnings = []
    candidates = []
    try:
        candidates.extend(_git_tracked_files(new_dir))
    except GitError as e:
        warnings.append("path rewrite: could not list tracked files: {}".format(e))
    for rel_dir in copied_dirs:
        candidates.extend(_walk_relative_files(new_dir, rel_dir))
    candidates.extend(copied_files)

    old_bytes = source_dir.encode("utf-8", "surrogateescape")
    new_bytes = new_dir.encode("utf-8", "surrogateescape")
    count = 0
    seen = set()
    for rel in candidates:
        if rel in seen:
            continue
        seen.add(rel)
        if not _has_rewritable_extension(rel.rsplit("/", 1)[-1]):
            continue
        path = os.path.join(new_dir, *rel.split("/"))
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            warnings.append("path rewrite: could not read {!r}: {}".format(rel, e))
            continue
        rewritten = _rewrite_path_bytes(data, old_bytes, new_bytes)
        if rewritten == data:
            continue
        try:
            with open(path, "wb") as f:
                f.write(rewritten)
        except OSError as e:
            warnings.append("path rewrite: could not write {!r}: {}".format(rel, e))
            continue
        count += 1
    return count, warnings


def _local_branch_exists(repo_cwd, branch):
    """Return True iff `branch` resolves as a local git branch from `repo_cwd` (R030014)."""
    try:
        result = subprocess.run(
            ["git", "-C", repo_cwd, "show-ref", "--verify", "--quiet",
             "refs/heads/" + branch],
            capture_output=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    return result.returncode == 0


def _git_worktree_add(source_cwd, new_path, branch, base_branch):
    """Invoke `git worktree add` (R030014 / R030015).

    If `base_branch` is None, check out the existing local `branch` into
    `new_path`. Otherwise, create branch `branch` from `base_branch` at
    `new_path`. Raises GitError(stderr) on non-zero exit.
    """
    if base_branch is None:
        cmd = ["git", "-C", source_cwd, "worktree", "add", new_path, branch]
    else:
        cmd = ["git", "-C", source_cwd, "worktree", "add", "-b", branch, new_path, base_branch]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "git worktree add failed.")


def _load_source_template(project_path):
    """Read and validate the source sublime-project file (R030008).

    Returns the parsed dict. Raises ValueError if the file does not exist,
    is unparseable, lacks a `folders` array, or `folders` does not contain
    exactly one entry.
    """
    try:
        with open(project_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        raise ValueError("Source sublime-project file not found: {}".format(project_path))
    except json.JSONDecodeError as e:
        raise ValueError("Source sublime-project file is not valid JSON: {}".format(e))
    if not isinstance(data, dict):
        raise ValueError("Source sublime-project file must contain a JSON object.")
    folders = data.get("folders")
    if not isinstance(folders, list):
        raise ValueError("Source sublime-project file has no 'folders' array.")
    if len(folders) != 1:
        raise ValueError(
            "Source sublime-project file must have exactly one folder entry "
            "(found {}).".format(len(folders))
        )
    if not isinstance(folders[0], dict):
        raise ValueError("Source sublime-project file: folders[0] must be an object.")
    return data


def _rewrite_template(source_data, source_worktree_path, new_worktree_path):
    """Return a deep copy of `source_data` with every string value's occurrences
    of `source_worktree_path` replaced by `new_worktree_path` (R030017).

    Find/replace is a naive substring swap applied recursively to every string
    value (not key) in the JSON. Strings that don't contain the source path
    are left untouched; relative paths are ignored as a consequence (they
    cannot contain an absolute path as a substring).
    """
    def _rewrite(value):
        if isinstance(value, str):
            return value.replace(source_worktree_path, new_worktree_path)
        if isinstance(value, list):
            return [_rewrite(v) for v in value]
        if isinstance(value, dict):
            return {k: _rewrite(v) for k, v in value.items()}
        return value
    return _rewrite(copy.deepcopy(source_data))


def _resolve_base_branch(source_dir, branch):
    """Decide the `base_branch` argument for `_git_worktree_add`.

    Returns (base_branch, error_message). `base_branch` is None when an
    existing local branch should be checked out (R030014). Otherwise it is
    the source worktree's current branch, used as the start point for a new
    branch (R030015). On detached HEAD with no existing branch match,
    returns (None, <R030016 error>).
    """
    if _local_branch_exists(source_dir, branch):
        return None, None  # R030014: existing branch path
    current = _git_branch(source_dir)
    if current is None:
        return None, (
            "Source worktree has detached HEAD; cannot derive a new branch."
        )
    return current, None


def _do_create(git_cwd, source_name, source_template,
               new_worktree_dir, new_project_path,
               branch, base_branch, project_filename, root, config,
               copy_directories=(), copy_progress=None, on_rewritten=None,
               copy_uncommitted=False, on_changes_carried=None):
    """Side-effecting orchestration. Order matters:

    1. `git worktree add` (R030014 / R030015) — failure leaves Subtree state untouched.
    2. Write new sublime-project file (R030017).
    3. Append config entry and rewrite subtree_config.json (R030018).
    4. Copy gitignored directories from the source worktree (R030021 / R040021).
    5. If `copy_uncommitted`, carry the source worktree's uncommitted changes
       (R030024). Only `create` sets this; `open` never does (R040024).
    6. Rewrite the source worktree path inside the new worktree (R030023 / R040023).

    `git_cwd` is only the working directory for git: `open` passes the main
    worktree because that is where its base ref resolves (R040015 / R040016).
    Steps 2, 4, 5, and 6 all key off `<root>/worktrees/<source_name>`, which
    is the source worktree for `create` and the template-source worktree for
    `open`.

    Raises GitError on git failure (no Subtree files written), OSError on a
    later write failure (worktree dir already exists on disk). Returns a list
    of warnings from steps 4-6 — non-empty lists do not roll back steps 1-3
    (R030022 / R040022). `on_changes_carried`, if given, receives the number
    of paths step 5 copied or deleted; `on_rewritten` receives the number of
    files step 6 changed.
    """
    # R010002: branches with '/' produce nested paths under worktrees/. Ensure
    # the parent directory exists before invoking git (git already does this,
    # but be defensive against undocumented behaviour).
    parent = os.path.dirname(new_worktree_dir)
    if parent:
        os.makedirs(parent, exist_ok=True)
    _git_worktree_add(git_cwd, new_worktree_dir, branch, base_branch)

    template_worktree_dir = os.path.join(root, WORKTREES_DIRNAME, source_name)
    new_project = _rewrite_template(
        source_template, template_worktree_dir, new_worktree_dir,
    )
    _write_json(new_project_path, new_project)

    config["worktrees"].append({
        "name": branch,
        "created_from": source_name,
        "project_file": project_filename,
    })
    _write_config(root, config)

    copied = []
    warnings = _copy_listed_directories(
        template_worktree_dir, new_worktree_dir, copy_directories,
        progress=copy_progress, on_copied=copied.append,
    )

    copied_files = []
    if copy_uncommitted:
        copied_files, deleted, change_warnings = _copy_uncommitted_changes(
            template_worktree_dir, new_worktree_dir, progress=copy_progress,
        )
        warnings += change_warnings
        if on_changes_carried is not None:
            on_changes_carried(len(copied_files) + deleted)

    count, rewrite_warnings = _rewrite_worktree_paths(
        new_worktree_dir, template_worktree_dir,
        copied_dirs=copied, copied_files=copied_files,
    )
    if on_rewritten is not None:
        on_rewritten(count)
    return warnings + rewrite_warnings


def _find_main_worktree(root, config):
    """Return absolute path of the main worktree's directory, or raise ValueError."""
    main_name = config["meta_information"]["main_worktree"]
    main_dir = os.path.join(root, WORKTREES_DIRNAME, main_name)
    if not os.path.isdir(main_dir):
        raise ValueError("Main worktree directory missing: {}".format(main_dir))
    return main_dir


def _list_openable_branches(git_cwd):
    """R040005 / R040006: enumerate branch candidates via `git for-each-ref`.

    Returns a list of dicts:
        {"display": str, "local_name": str, "remote": str or None, "ref": str}

    `ref` is what to pass to `git worktree add`:
        - local:  ref == local_name (used without -b)
        - remote: ref == "<remote>/<local_name>" (used with -b <local_name>)

    Symref entries (e.g. `refs/remotes/origin/HEAD`) are skipped.
    Raises GitError if git is missing or fails.
    """
    try:
        result = subprocess.run(
            ["git", "-C", git_cwd, "for-each-ref",
             "--format=%(refname)%09%(refname:short)%09%(symref)",
             "refs/heads/", "refs/remotes/"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        raise GitError("git for-each-ref failed: " + (result.stderr.strip() or "unknown error"))

    candidates = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        refname, shortname, symref = parts[0], parts[1], parts[2]
        if symref:
            continue  # R040005: skip HEAD pointers and other symrefs.
        if refname.startswith("refs/heads/"):
            candidates.append({
                "display": shortname,
                "local_name": shortname,
                "remote": None,
                "ref": shortname,
            })
        elif refname.startswith("refs/remotes/"):
            # R040006: split on first '/'.
            if "/" not in shortname:
                continue
            remote, local_name = shortname.split("/", 1)
            candidates.append({
                "display": "{}  ({})".format(local_name, remote),
                "local_name": local_name,
                "remote": remote,
                "ref": shortname,
            })
    return candidates


def _filter_openable(candidates, existing_worktree_names, local_branch_names):
    """R040007: drop candidates already managed and remote duplicates of locals."""
    result = []
    for c in candidates:
        if c["local_name"] in existing_worktree_names:
            continue
        if c["remote"] is not None and c["local_name"] in local_branch_names:
            continue
        result.append(c)
    return result


def _check_protected_dirs(worktree_dir, protected_dirs):
    """R060018. Return error message if any protected directory is non-empty, else None."""
    blocking = []
    for rel in protected_dirs:
        path = os.path.join(worktree_dir, *rel.split("/"))
        if not os.path.isdir(path):
            continue
        try:
            has_entries = any(True for _ in os.scandir(path))
        except OSError as e:
            return "Could not inspect {}: {}".format(path, e)
        if has_entries:
            blocking.append(rel)
    if blocking:
        return (
            "Worktree has non-empty protected director{} {} in {}. Empty or move "
            "{} before removing the worktree.".format(
                "y" if len(blocking) == 1 else "ies",
                ", ".join(blocking),
                worktree_dir,
                "it" if len(blocking) == 1 else "them",
            )
        )
    return None


def _check_uncommitted_changes(worktree_dir):
    """R060008. Run `git status --porcelain`. Return error message or None.

    Catches modified tracked files, staged changes, and untracked
    non-`.gitignore`d files. Ignored files are not flagged.
    """
    try:
        result = subprocess.run(
            ["git", "-C", worktree_dir, "status", "--porcelain"],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        return "`git` was not found on PATH."
    if result.returncode != 0:
        return "git status failed: " + (result.stderr.strip() or "unknown error")
    if result.stdout.strip():
        return "Worktree has uncommitted changes:\n" + result.stdout.rstrip()
    return None


def _check_upstream(worktree_dir):
    """R060009 / R060010. Inspect upstream tracking of the current branch.

    Returns one of:
      {"status": "ok"}                                      -- no warning needed
      {"status": "ahead", "ahead_count": int}               -- ahead of upstream
      {"status": "no_upstream", "has_unique_commits": bool} -- no upstream set
    """
    # Probe upstream existence.
    upstream = subprocess.run(
        ["git", "-C", worktree_dir, "rev-parse", "--abbrev-ref",
         "--symbolic-full-name", "@{u}"],
        capture_output=True, text=True,
    )
    if upstream.returncode != 0:
        # No upstream. Check whether HEAD has any commits unreachable from
        # other refs (excluding this branch itself so its presence doesn't
        # mask the check).
        branch = _git_branch(worktree_dir)
        if branch is None:
            # Detached HEAD with no upstream — treat conservatively as at-risk.
            return {"status": "no_upstream", "has_unique_commits": True}
        # `--exclude` patterns must drop the `refs/heads/` prefix when paired
        # with `--branches` (likewise for remotes/tags). The exclusion only
        # applies to the next ref-set option, so we exclude the current branch
        # under --branches and leave --remotes / --tags fully included.
        unique = subprocess.run(
            ["git", "-C", worktree_dir, "rev-list", "--count", "HEAD",
             "--not", "--exclude=" + branch, "--branches",
             "--remotes", "--tags"],
            capture_output=True, text=True,
        )
        if unique.returncode != 0:
            # Defensive: rev-list errors -> treat as at-risk.
            return {"status": "no_upstream", "has_unique_commits": True}
        count = int((unique.stdout.strip() or "0"))
        return {"status": "no_upstream", "has_unique_commits": count > 0}

    # Upstream exists. Count ahead commits.
    ahead = subprocess.run(
        ["git", "-C", worktree_dir, "rev-list", "--count", "@{u}..HEAD"],
        capture_output=True, text=True,
    )
    if ahead.returncode != 0:
        return {"status": "ok"}  # safe default
    count = int((ahead.stdout.strip() or "0"))
    if count > 0:
        return {"status": "ahead", "ahead_count": count}
    return {"status": "ok"}


# R060017: Docker Compose files whose presence marks a directory as a stack
# root. `docker compose down` in the directory auto-detects and applies any
# override file, so we only need to know a directory holds one of these.
COMPOSE_FILENAMES = (
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
)


def _find_pipfile_dirs(worktree_dir):
    """Yield every directory under `worktree_dir` that contains a `Pipfile`.

    Pure file walk -- no subprocess invocation. Separated so the cleanup
    logic can be unit-tested independently of pipenv.
    """
    for dirpath, _dirnames, filenames in os.walk(worktree_dir):
        if "Pipfile" in filenames:
            yield dirpath


def _find_compose_dirs(worktree_dir):
    """Yield every directory under `worktree_dir` that contains a Docker
    Compose file (any name in `COMPOSE_FILENAMES`).

    Pure file walk -- no subprocess invocation. Separated so the cleanup
    logic can be unit-tested independently of docker.
    """
    compose_names = frozenset(COMPOSE_FILENAMES)
    for dirpath, _dirnames, filenames in os.walk(worktree_dir):
        if compose_names.intersection(filenames):
            yield dirpath


def _cleanup_pipenv_envs(worktree_dir):
    """R060012. Tear down pipenv envs for every Pipfile under `worktree_dir`.

    Returns True if cleanup ran (pipenv invocations performed for any
    Pipfiles found, or none were found), False if `pipenv` is not on PATH and
    cleanup was skipped. Non-zero exit from `pipenv --rm` is ignored (treated
    as 'no env for this Pipfile').
    """
    for pipfile_dir in _find_pipfile_dirs(worktree_dir):
        try:
            subprocess.run(
                ["pipenv", "--rm"],
                cwd=pipfile_dir,
                capture_output=True, text=True, check=False,
            )
        except FileNotFoundError:
            return False
    return True


def _cleanup_compose_stacks(worktree_dir):
    """R060017. Tear down the Docker Compose stack for every compose file under
    `worktree_dir` by running `docker compose down` in each containing
    directory.

    `down` is run with `-v`, so named volumes (and the data they hold) are
    removed along with the stack -- this is destructive and not reversible.
    Returns True if cleanup ran (docker invocations performed for any compose
    files found, or none were found), False if `docker` is not on PATH and
    cleanup was skipped. Non-zero exit from `docker compose down` is ignored
    (treated as 'no running stack to remove').
    """
    for compose_dir in _find_compose_dirs(worktree_dir):
        try:
            subprocess.run(
                ["docker", "compose", "down", "-v"],
                cwd=compose_dir,
                capture_output=True, text=True, check=False,
            )
        except FileNotFoundError:
            return False
    return True


def _cleanup_worktree(worktree_dir):
    """R060012 / R060017. Best-effort teardown of local dev state under
    `worktree_dir`: pipenv environments and Docker Compose stacks.

    Returns a dict ``{"pipenv": bool, "docker": bool}``. Each flag is True when
    that tool's cleanup ran (including the no-op case where nothing was found),
    and False when the tool is not on PATH and its cleanup was skipped. The two
    are independent -- a missing `pipenv` does not skip the compose teardown,
    and a missing `docker` does not skip the pipenv teardown.
    """
    return {
        "pipenv": _cleanup_pipenv_envs(worktree_dir),
        "docker": _cleanup_compose_stacks(worktree_dir),
    }


def _git_worktree_remove(git_cwd, worktree_dir):
    """R060013. `git -C <git_cwd> worktree remove <worktree_dir>` (no --force)."""
    try:
        result = subprocess.run(
            ["git", "-C", git_cwd, "worktree", "remove", worktree_dir],
            capture_output=True, text=True,
        )
    except FileNotFoundError:
        raise GitError("`git` was not found on PATH.")
    if result.returncode != 0:
        raise GitError(result.stderr.strip() or "git worktree remove failed.")


def _confirm_safe_removal(worktree_dir, worktree_name, protected_dirs):
    """Run all pre-removal checks. Returns (ok: bool, error_message_or_None).

    Wraps R060018, R060008, R060009, R060010 (per R060011 — single entry point for
    every pre-check and approval prompt). May open synchronous
    `sublime.ok_cancel_dialog` boxes for the no-upstream and ahead prompts.
    """
    # R060018: non-empty protected directories are a hard block; they are usually
    # gitignored, so R060008 would not catch them and `git worktree remove` would
    # delete them.
    err = _check_protected_dirs(worktree_dir, protected_dirs)
    if err is not None:
        return False, err

    # R060008: uncommitted changes are a hard block.
    err = _check_uncommitted_changes(worktree_dir)
    if err is not None:
        return False, err

    upstream = _check_upstream(worktree_dir)
    if upstream["status"] == "no_upstream" and upstream["has_unique_commits"]:
        # R060009: branch has no upstream and commits are at risk.
        if not sublime.ok_cancel_dialog(
            "Worktree '{}' tracks a branch with no upstream, and it has commits "
            "not reachable from any other ref. Removing it may lose work. "
            "Continue?".format(worktree_name),
            "Remove anyway",
        ):
            return False, "Aborted by user (branch has no upstream and unique commits)."
    elif upstream["status"] == "ahead":
        # R060010: branch is ahead of its upstream.
        if not sublime.ok_cancel_dialog(
            "Worktree '{}' is {} commit(s) ahead of its upstream. Removing it "
            "may lose work that hasn't been pushed. Continue?".format(
                worktree_name, upstream["ahead_count"]
            ),
            "Remove anyway",
        ):
            return False, "Aborted by user (branch is ahead of upstream)."

    return True, None


def _do_remove(root, config, entry, worktree_dir, main_dir):
    """Side-effecting orchestrator for Remove.

    Order matters:
      1. _cleanup_worktree(worktree_dir)         # R060012 / R060017 (best effort)
      2. _git_worktree_remove(main_dir, ...)     # R060013
      3. os.remove(<project file>)               # R060014
      4. drop entry from config and _write_json  # R060015

    Returns the ``{"pipenv": bool, "docker": bool}`` dict from
    `_cleanup_worktree` so the caller can message which cleanups actually ran.
    Raises GitError or OSError on failure.
    """
    cleanup = _cleanup_worktree(worktree_dir)
    _git_worktree_remove(main_dir, worktree_dir)

    project_path = os.path.join(root, SUBLIME_PROJECTS_DIRNAME, entry["project_file"])
    os.remove(project_path)

    workspace_path = project_path.replace(".sublime-project", ".sublime-workspace")
    if os.path.isfile(workspace_path):
        os.remove(workspace_path)

    config["worktrees"] = [
        wt for wt in config["worktrees"] if wt["name"] != entry["name"]
    ]
    _write_config(root, config)
    return cleanup


def _find_stale_worktrees(root, config):
    """R080005: return the `worktrees[]` entries whose worktree directory is
    missing on disk, excluding the main worktree (R010001 — never pruned).

    Order follows `worktrees[]`; the main worktree is skipped even if its own
    directory is missing.
    """
    main_name = config["meta_information"]["main_worktree"]
    stale = []
    for wt in config["worktrees"]:
        if wt["name"] == main_name:
            continue  # R010001: never prune the main worktree.
        wt_dir = os.path.join(root, WORKTREES_DIRNAME, wt["name"])
        if not os.path.isdir(wt_dir):
            stale.append(wt)
    return stale


def _do_prune(root, config, stale_entries):
    """R080007 / R080008: delete each stale entry's sublime-project (and matching
    sublime-workspace) file, drop the entries from `worktrees[]`, and rewrite
    subtree_config.json.

    Returns (results, warnings):
      results  -- list of {"name": str, "removed_files": [abs path, ...]} per
                  pruned entry, in `stale_entries` order.
      warnings -- human-readable strings for files that could not be deleted.

    Config entries are dropped regardless of file-deletion outcome: the worktree
    directory is already gone (R080005), so the entry is stale by definition.
    File-deletion failures are collected as warnings, not aborts (R080010).
    Raises OSError only if rewriting subtree_config.json fails.
    """
    results = []
    warnings = []
    projects_dir = os.path.join(root, SUBLIME_PROJECTS_DIRNAME)
    for entry in stale_entries:
        removed_files = []
        project_path = os.path.join(projects_dir, entry["project_file"])
        workspace_path = project_path.replace(".sublime-project", ".sublime-workspace")
        for path in (project_path, workspace_path):
            if os.path.isfile(path):
                try:
                    os.remove(path)
                    removed_files.append(path)
                except OSError as e:
                    warnings.append("prune: failed to delete {}: {}".format(path, e))
        results.append({"name": entry["name"], "removed_files": removed_files})

    stale_names = {e["name"] for e in stale_entries}
    config["worktrees"] = [
        wt for wt in config["worktrees"] if wt["name"] not in stale_names
    ]
    _write_config(root, config)
    return results, warnings


def _find_orphan_files(root, config):
    """R080011: return absolute paths of files directly under sublime_projects/
    that no `worktrees[]` entry references.

    A `.sublime-project` file is referenced iff its basename equals some
    `worktrees[].project_file`; a `.sublime-workspace` file is referenced iff the
    matching `.sublime-project` basename is. The main worktree's files stay
    referenced (its entry is never stale, R010001), so they are never orphaned.

    Only the top level of sublime_projects/ is scanned — the directory is flat.
    Paths are returned sorted for stable reporting.
    """
    referenced = {wt["project_file"] for wt in config["worktrees"]}
    projects_dir = os.path.join(root, SUBLIME_PROJECTS_DIRNAME)
    if not os.path.isdir(projects_dir):
        return []
    orphans = []
    for name in os.listdir(projects_dir):
        path = os.path.join(projects_dir, name)
        if not os.path.isfile(path):
            continue
        if name.endswith(".sublime-project"):
            project_name = name
        elif name.endswith(".sublime-workspace"):
            project_name = name[: -len(".sublime-workspace")] + ".sublime-project"
        else:
            continue  # not a project/workspace file — leave it alone.
        if project_name not in referenced:
            orphans.append(path)
    return sorted(orphans)


def _delete_orphan_files(orphan_paths):
    """R080012: delete each orphaned file. Returns (removed, warnings):

      removed   -- list of abs paths successfully deleted.
      warnings  -- human-readable strings for files that could not be deleted.

    A failed delete is a warning, not an abort (as in R080010). Touches only
    sublime_projects/; subtree_config.json is not involved.
    """
    removed = []
    warnings = []
    for path in orphan_paths:
        try:
            os.remove(path)
            removed.append(path)
        except OSError as e:
            warnings.append("prune: failed to delete {}: {}".format(path, e))
    return removed, warnings


def _identify_current_worktree(folder, root, config):
    """R050005: return the name of the worktree containing `folder`, or None.

    Matches the longest `worktrees[].name` whose `worktrees/<name>/` directory
    is a prefix of (or equal to) `folder`. Branch names with `/` segments are
    matched as path components, so a branch `feature/foo` is preferred over
    a branch `feature` when the folder lives under `worktrees/feature/foo/`.
    """
    worktrees_root = os.path.join(root, WORKTREES_DIRNAME)
    try:
        rel = os.path.relpath(os.path.abspath(folder), worktrees_root)
    except ValueError:
        return None
    if rel == "." or rel.startswith(".."):
        return None
    rel_parts = rel.split(os.sep)
    names = [wt["name"] for wt in config["worktrees"]]
    # Try the longest names first so 'feature/foo' beats 'feature' when both exist.
    for name in sorted(names, key=lambda n: -len(n.split("/"))):
        name_parts = name.split("/")
        if len(rel_parts) >= len(name_parts) and rel_parts[:len(name_parts)] == name_parts:
            return name
    return None


def _status_progress_callback(op_label):
    """Return a `progress(entry, done, total)` callback that posts a fraction
    plus a simple ASCII bar to Sublime's status bar. `op_label` prefixes the
    message (e.g. "Create" → "Subtree (Create): copying .venv [###  ] 60/100").
    """
    bar_width = 12

    def _cb(entry, done, total):
        if total > 0:
            filled = (done * bar_width) // total
        else:
            filled = bar_width
        bar = "[" + ("#" * filled) + (" " * (bar_width - filled)) + "]"
        sublime.status_message(
            "Subtree ({}): copying {} {} {}/{}".format(
                op_label, entry, bar, done, total,
            )
        )
    return _cb


def _status_rewrite_callback(op_label):
    """Return an `on_rewritten(count)` callback that reports the R030023 rewrite
    on the status bar. Silent when nothing was rewritten, which is the common
    case for repositories that hold no absolute paths.
    """
    def _cb(count):
        if count > 0:
            sublime.status_message(
                "Subtree ({}): rewrote worktree path in {} file(s)".format(
                    op_label, count,
                )
            )
    return _cb


def _status_changes_callback(op_label):
    """Return an `on_changes_carried(count)` callback for R030024.5. Silent
    when the source worktree was clean."""
    def _cb(count):
        if count > 0:
            sublime.status_message(
                "Subtree ({}): carried {} uncommitted change(s) from source worktree".format(
                    op_label, count,
                )
            )
    return _cb


class HerdrError(RuntimeError):
    pass


def _find_herdr_executable():
    """R090003: resolve the herdr binary from PATH, then the fallback dirs."""
    found = shutil.which("herdr")
    if found:
        return found
    for directory in HERDR_FALLBACK_DIRS:
        candidate = os.path.join(os.path.expanduser(directory), "herdr")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _herdr_error_text(stderr):
    """herdr reports server errors as JSON on stderr; CLI errors as plain text."""
    text = (stderr or "").strip()
    try:
        payload = json.loads(text)
        error = payload.get("error") or {}
        return "{}: {}".format(error.get("code", "error"), error.get("message", text))
    except (ValueError, AttributeError):
        return text or "herdr exited with a non-zero status"


def _herdr_call(executable, args, machine=None):
    """Run one herdr CLI invocation and return its parsed JSON stdout.

    `machine` is a saved-machine profile id (R090004); None targets the local
    server. Raises HerdrError on a missing binary, a timeout (R090005), a
    non-zero exit, or unparseable output.
    """
    cmd = [executable]
    if machine is not None:
        cmd.extend(["--machine", machine])
    cmd.extend(args)
    timeout = HERDR_REMOTE_TIMEOUT if machine is not None else HERDR_LOCAL_TIMEOUT
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise HerdrError("`herdr` executable not found at {}".format(executable))
    except subprocess.TimeoutExpired:
        raise HerdrError("timed out after {}s".format(timeout))
    if proc.returncode != 0:
        raise HerdrError(_herdr_error_text(proc.stderr))
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise HerdrError("unparseable output: {!r}".format((proc.stdout or "")[:200]))


def _herdr_list_machines(executable):
    """R090004: enabled saved-machine profiles as (id, label) tuples."""
    payload = _herdr_call(executable, ["machine", "list", "--json"])
    if not isinstance(payload, list):
        raise HerdrError("unexpected `machine list` output")
    machines = []
    for profile in payload:
        if not isinstance(profile, dict) or not profile.get("enabled", False):
            continue
        machine_id = profile.get("id")
        if not machine_id:
            continue
        machines.append((machine_id, profile.get("label") or machine_id))
    return machines


def _herdr_list_workspaces(executable, machine=None):
    payload = _herdr_call(executable, ["workspace", "list"], machine=machine)
    try:
        workspaces = payload["result"]["workspaces"]
    except (KeyError, TypeError):
        raise HerdrError("unexpected `workspace list` output")
    return [ws for ws in workspaces if isinstance(ws, dict)]


def _herdr_norm_path(path, local):
    """R090006: realpath locally; plain normalisation for a remote machine,
    whose filesystem we cannot inspect (assumed to mirror the local layout)."""
    if local:
        return os.path.realpath(path)
    return os.path.normpath(path)


def _herdr_workspace_paths(workspace, local):
    """Return (checkout_path, repo_root) normalised, or None when the
    workspace carries no worktree provenance (R090006)."""
    worktree = workspace.get("worktree")
    if not isinstance(worktree, dict):
        return None
    checkout = worktree.get("checkout_path")
    if not isinstance(checkout, str) or not checkout:
        return None
    repo_root = worktree.get("repo_root")
    repo_root = _herdr_norm_path(repo_root, local) if isinstance(repo_root, str) else None
    return _herdr_norm_path(checkout, local), repo_root


def _herdr_match_parents(workspaces, main_dir, local):
    """R090006: ids of workspaces whose checkout path is the main worktree."""
    wanted = _herdr_norm_path(main_dir, local)
    matched = []
    for ws in workspaces:
        paths = _herdr_workspace_paths(ws, local)
        if paths is not None and paths[0] == wanted and ws.get("workspace_id"):
            matched.append(ws["workspace_id"])
    return matched


def _herdr_match_linked(workspaces, main_dir, worktree_dir, local):
    """R090008: ids of workspaces open on `worktree_dir` whose repo root is
    the main worktree."""
    wanted_main = _herdr_norm_path(main_dir, local)
    wanted_dir = _herdr_norm_path(worktree_dir, local)
    matched = []
    for ws in workspaces:
        paths = _herdr_workspace_paths(ws, local)
        if paths is None or not ws.get("workspace_id"):
            continue
        if paths[0] == wanted_dir and paths[1] == wanted_main:
            matched.append(ws["workspace_id"])
    return matched


def _herdr_layout_tabs(executable, machine, opened, worktree_dir, tabs):
    """R090011: rename the new worktree workspace's initial tab to `tabs[0]`
    and create one tab per further label. Raises HerdrError on the first
    failing call; nothing already made is rolled back."""
    workspace = opened.get("workspace") or {}
    workspace_id = workspace.get("workspace_id")
    first_tab = workspace.get("active_tab_id")
    if not workspace_id or not first_tab:
        raise HerdrError("`worktree open` response lacks workspace or active tab id")
    _herdr_call(executable, ["tab", "rename", first_tab, tabs[0]], machine=machine)
    for label in tabs[1:]:
        _herdr_call(
            executable,
            ["tab", "create", "--workspace", workspace_id, "--cwd", worktree_dir,
             "--label", label, "--no-focus"],
            machine=machine,
        )


def _herdr_sync(main_dir, worktree_dir, action, tabs=()):
    """Mirror a Subtree worktree change into herdr (section 9 of the requirements).

    `action` is "open" (R090007) or "close" (R090008). `tabs` are the tab
    labels for a newly created worktree workspace (R090011). Never raises; returns a
    dict with `available` (bool), `reason` (str, when unavailable), `acted`
    (workspaces opened/closed), `failed` (herdr calls that failed),
    `skipped` (targets that could not be listed) and `lines` (console log).
    """
    result = {
        "available": False, "reason": "", "acted": 0, "failed": 0, "skipped": 0,
        "lines": [],
    }
    executable = _find_herdr_executable()
    if executable is None:
        result["reason"] = "`herdr` not found on PATH or in {}".format(
            ", ".join(HERDR_FALLBACK_DIRS)
        )
        return result
    try:
        local_workspaces = _herdr_list_workspaces(executable)
    except HerdrError as e:
        result["reason"] = "local herdr server unavailable ({})".format(e)
        return result
    result["available"] = True

    targets = [(None, "local", local_workspaces)]
    try:
        machines = _herdr_list_machines(executable)
    except HerdrError as e:
        result["lines"].append("herdr: could not list saved machines ({})".format(e))
        machines = []
    for machine_id, label in machines:
        try:
            workspaces = _herdr_list_workspaces(executable, machine=machine_id)
        except HerdrError as e:
            result["skipped"] += 1
            result["lines"].append("herdr [{}]: skipped ({})".format(label, e))
            continue
        targets.append((machine_id, label, workspaces))

    for machine_id, label, workspaces in targets:
        local = machine_id is None
        if action == "open":
            ids = _herdr_match_parents(workspaces, main_dir, local)
        else:
            ids = _herdr_match_linked(workspaces, main_dir, worktree_dir, local)
        if not ids:
            result["lines"].append("herdr [{}]: no matching workspace".format(label))
            continue
        for workspace_id in ids:
            try:
                if action == "open":
                    payload = _herdr_call(
                        executable,
                        ["worktree", "open", "--workspace", workspace_id,
                         "--path", worktree_dir, "--no-focus"],
                        machine=machine_id,
                    )
                    opened = (payload.get("result") or {}) if isinstance(payload, dict) else {}
                    verb = "already open" if opened.get("already_open") else "opened"
                    opened_id = (opened.get("workspace") or {}).get("workspace_id", "?")
                    result["lines"].append(
                        "herdr [{}]: {} {} in workspace {} (parent {})".format(
                            label, verb, worktree_dir, opened_id, workspace_id,
                        )
                    )
                    if tabs and opened.get("already_open") is False:
                        try:
                            _herdr_layout_tabs(
                                executable, machine_id, opened, worktree_dir, list(tabs),
                            )
                            result["lines"].append(
                                "herdr [{}]: laid out tabs {} in workspace {}".format(
                                    label, ", ".join(tabs), opened_id,
                                )
                            )
                        except HerdrError as e:
                            result["failed"] += 1
                            result["lines"].append(
                                "herdr [{}]: tab layout failed for workspace {} ({})".format(
                                    label, opened_id, e,
                                )
                            )
                else:
                    _herdr_call(
                        executable, ["workspace", "close", workspace_id],
                        machine=machine_id,
                    )
                    result["lines"].append(
                        "herdr [{}]: closed workspace {} ({})".format(
                            label, workspace_id, worktree_dir,
                        )
                    )
                result["acted"] += 1
            except HerdrError as e:
                result["failed"] += 1
                result["lines"].append(
                    "herdr [{}]: {} failed for workspace {} ({})".format(
                        label, action, workspace_id, e,
                    )
                )
    return result


def _herdr_after_operation(config, main_dir, worktree_dir, action, op_label):
    """R090001 / R090009 / R090010: run the herdr sync for a finished
    operation and report it. Best-effort: nothing here can fail the caller."""
    if not _get_herdr_integration(config):
        return None
    result = _herdr_sync(main_dir, worktree_dir, action, tabs=_get_herdr_tabs(config))
    prefix = "Subtree ({}): ".format(op_label)
    if not result["available"]:
        print(prefix + "herdr integration skipped: " + result["reason"])
        return result
    for line in result["lines"]:
        print(prefix + line)
    if result["acted"] or result["failed"] or result["skipped"]:
        verb = "opened in" if action == "open" else "closed in"
        parts = ["{} {} herdr workspace(s)".format(verb, result["acted"])]
        if result["failed"]:
            parts.append("{} call(s) failed".format(result["failed"]))
        if result["skipped"]:
            parts.append("{} machine(s) unreachable".format(result["skipped"]))
        sublime.status_message(prefix + ", ".join(parts))
    return result


def _open_project_and_close(window, project_path, op_label, close_window=True):
    """Open `project_path` via `subl --project`.

    Closes the originating `window` only when `close_window` is True (R020010
    for `init`, R050009 for `switch`). `create` (R030019) and `open` (R040019)
    open the new project in a new window and leave the originating window open.
    """
    try:
        subprocess.Popen(["subl", "--project", project_path])
    except FileNotFoundError:
        sublime.error_message(
            "Subtree: {} complete, but `subl` was not found on PATH. "
            "Open the new project manually:\n{}".format(op_label, project_path)
        )
        return
    if close_window:
        window.run_command("close_window")


class SubtreeInitCommand(sublime_plugin.WindowCommand):
    def run(self):
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Init requires a folder open in the window (R020004)."
            )
            return
        target = folders[0]

        err, rcode = _preflight(target)
        if err is not None:
            sublime.error_message("Subtree: {} ({})".format(err, rcode))
            return

        try:
            branch = _git_branch(target)
        except GitError as e:
            sublime.error_message("Subtree: {}".format(e))
            return
        if branch is None:
            sublime.error_message(
                "Subtree: Cannot determine current branch (detached HEAD?). "
                "Check out a branch before running Init (R020009)."
            )
            return

        default_name = os.path.basename(os.path.normpath(target))
        self.window.show_input_panel(
            "Repository name:",
            default_name,
            lambda value: self._on_name(target, branch, value),
            None,
            None,
        )

    def _on_name(self, target, branch, value):
        name = value.strip()
        err = _validate_repo_name(name)
        if err is not None:
            sublime.error_message("Subtree: {} (R020006)".format(err))
            return
        sublime.set_timeout_async(
            lambda: self._run_conversion(target, name, branch), 0
        )

    def _run_conversion(self, target, repo_name, branch):
        try:
            project_path = _do_init(target, repo_name, branch)
        except OSError as e:
            sublime.error_message(
                "Subtree: Init failed mid-conversion: {}.\n\n"
                "The repository may be in a partial state; inspect {} manually.".format(
                    e, target
                )
            )
            return
        sublime.set_timeout(
            lambda: _open_project_and_close(self.window, project_path, "Init"), 0
        )


class SubtreeCreateCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R030001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Create requires a folder open in the window (R030001)."
            )
            return

        # R030002 / R030003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R030003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R030004: read + validate config.
        try:
            config = _read_config(root)
        except (OSError, ValueError) as e:
            sublime.error_message("Subtree: {} (R030004)".format(e))
            return

        # R030005: source worktree quick panel.
        names = [wt["name"] for wt in config["worktrees"]]
        self.window.show_quick_panel(
            names,
            lambda idx: self._on_source_picked(root, config, idx),
            placeholder="Pick source worktree (its branch is the start point and its project file is the template)",
        )

    def _on_source_picked(self, root, config, idx):
        if idx < 0:
            return  # R030006: user dismissed.

        source_entry = config["worktrees"][idx]
        source_name = source_entry["name"]
        source_dir = os.path.join(root, WORKTREES_DIRNAME, source_name)

        # R030007: source dir must exist.
        if not os.path.isdir(source_dir):
            sublime.error_message(
                "Subtree: Source worktree directory missing: {} (R030007).".format(source_dir)
            )
            return

        # R030008: validate source template up-front (before prompting for a name).
        source_project_path = os.path.join(
            root, SUBLIME_PROJECTS_DIRNAME, source_entry["project_file"]
        )
        try:
            source_template = _load_source_template(source_project_path)
        except ValueError as e:
            sublime.error_message("Subtree: {} (R030008)".format(e))
            return

        # R030009: prompt for branch name.
        self.window.show_input_panel(
            "New branch / worktree name:",
            "",
            lambda value: self._on_branch_entered(
                root, config, source_name, source_dir, source_template, value
            ),
            None,
            None,
        )

    def _on_branch_entered(self, root, config, source_name, source_dir, source_template, value):
        branch = value.strip()

        # R030010: charset validation.
        err = _validate_branch_name(branch)
        if err is not None:
            sublime.error_message("Subtree: {} (R030010)".format(err))
            return

        # R030011: duplicate name.
        existing = {wt["name"] for wt in config["worktrees"]}
        if branch in existing:
            sublime.error_message(
                "Subtree: A worktree named '{}' already exists in {} (R030011).".format(
                    branch, CONFIG_FILENAME
                )
            )
            return

        repo_name = config["meta_information"]["repository_name"]
        new_worktree_dir = os.path.join(root, WORKTREES_DIRNAME, branch)
        project_filename = _branch_to_project_filename(repo_name, branch)  # R010003
        new_project_path = os.path.join(root, SUBLIME_PROJECTS_DIRNAME, project_filename)

        # R030012 / R030013: filesystem collisions.
        if os.path.exists(new_worktree_dir):
            sublime.error_message(
                "Subtree: Worktree directory already exists: {} (R030012).".format(new_worktree_dir)
            )
            return
        if os.path.exists(new_project_path):
            sublime.error_message(
                "Subtree: Sublime-project file already exists: {} (R030013).".format(new_project_path)
            )
            return

        sublime.set_timeout_async(
            lambda: self._run_create(
                root, config, source_name, source_dir, source_template,
                branch, new_worktree_dir, new_project_path, project_filename,
            ),
            0,
        )

    def _run_create(self, root, config, source_name, source_dir, source_template,
                    branch, new_worktree_dir, new_project_path, project_filename):
        # R030014 / R030015 / R030016: pick base branch strategy.
        try:
            base_branch, err = _resolve_base_branch(source_dir, branch)
        except GitError as e:
            sublime.error_message("Subtree: {}".format(e))
            return
        if err is not None:
            sublime.error_message("Subtree: {} (R030016)".format(err))
            return

        try:
            warnings = _do_create(
                source_dir, source_name, source_template,
                new_worktree_dir, new_project_path,
                branch, base_branch, project_filename, root, config,
                copy_directories=_get_copy_directories(config),
                copy_progress=_status_progress_callback("Create"),
                on_rewritten=_status_rewrite_callback("Create"),
                copy_uncommitted=_get_copy_uncommitted_changes(config),
                on_changes_carried=_status_changes_callback("Create"),
            )
        except GitError as e:
            sublime.error_message(
                "Subtree: git worktree add failed: {} (R030020)".format(e)
            )
            return
        except OSError as e:
            sublime.error_message(
                "Subtree: Create succeeded in git but failed writing Subtree files: {}.\n\n"
                "Inspect {} manually.".format(e, root)
            )
            return

        if warnings:
            sublime.message_dialog(
                "Subtree: Create finished with warnings (R030022):\n\n" + "\n".join(warnings)
            )
        sublime.set_timeout(
            lambda: _open_project_and_close(
                self.window, new_project_path, "Create", close_window=False
            ),
            0,
        )
        # R030025: mirror into herdr after the window is on its way (R090007).
        try:
            main_dir = _find_main_worktree(root, config)
        except ValueError as e:
            print("Subtree (Create): herdr integration skipped: {}".format(e))
            return
        _herdr_after_operation(config, main_dir, new_worktree_dir, "open", "Create")


class SubtreeOpenCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R040001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Open requires a folder open in the window (R040001)."
            )
            return

        # R040002 / R040003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R040003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R040004: read + validate config.
        try:
            config = _read_config(root)
        except (OSError, ValueError) as e:
            sublime.error_message("Subtree: {} (R040004)".format(e))
            return

        try:
            main_dir = _find_main_worktree(root, config)
        except ValueError as e:
            sublime.error_message("Subtree: {}".format(e))
            return

        # R040005 / R040006: enumerate candidates.
        try:
            candidates = _list_openable_branches(main_dir)
        except GitError as e:
            sublime.error_message("Subtree: {}".format(e))
            return

        # R040007: filter already-managed and remote-shadowing-local.
        existing_names = {wt["name"] for wt in config["worktrees"]}
        local_names = {c["local_name"] for c in candidates if c["remote"] is None}
        candidates = _filter_openable(candidates, existing_names, local_names)

        if not candidates:
            sublime.error_message(
                "Subtree: No openable branches found (every branch either already "
                "has a worktree or its local form is already listed)."
            )
            return

        # R040008: branch quick panel.
        displays = [c["display"] for c in candidates]
        self.window.show_quick_panel(
            displays,
            lambda idx: self._on_branch_picked(root, config, main_dir, candidates, idx),
            placeholder="Pick a branch to open as a worktree",
        )

    def _on_branch_picked(self, root, config, main_dir, candidates, idx):
        if idx < 0:
            return  # R040009: user dismissed.

        candidate = candidates[idx]
        branch = candidate["local_name"]

        # R040010: defensive branch-name validation.
        err = _validate_branch_name(branch)
        if err is not None:
            sublime.error_message("Subtree: {} (R040010)".format(err))
            return

        repo_name = config["meta_information"]["repository_name"]
        new_worktree_dir = os.path.join(root, WORKTREES_DIRNAME, branch)
        project_filename = _branch_to_project_filename(repo_name, branch)  # R010003
        new_project_path = os.path.join(root, SUBLIME_PROJECTS_DIRNAME, project_filename)

        # R040011 / R040012: filesystem collisions.
        if os.path.exists(new_worktree_dir):
            sublime.error_message(
                "Subtree: Worktree directory already exists: {} (R040011).".format(new_worktree_dir)
            )
            return
        if os.path.exists(new_project_path):
            sublime.error_message(
                "Subtree: Sublime-project file already exists: {} (R040012).".format(new_project_path)
            )
            return

        # R040013: template-source quick panel.
        names = [wt["name"] for wt in config["worktrees"]]
        self.window.show_quick_panel(
            names,
            lambda tpl_idx: self._on_template_picked(
                root, config, main_dir, candidate,
                branch, new_worktree_dir, new_project_path, project_filename,
                tpl_idx,
            ),
            placeholder="Pick worktree whose project file will be used as the template",
        )

    def _on_template_picked(self, root, config, main_dir, candidate,
                            branch, new_worktree_dir, new_project_path, project_filename,
                            idx):
        if idx < 0:
            return  # R040013: user dismissed template panel.

        template_entry = config["worktrees"][idx]
        template_name = template_entry["name"]
        template_project_path = os.path.join(
            root, SUBLIME_PROJECTS_DIRNAME, template_entry["project_file"]
        )

        # R040014: validate template before doing any git work.
        try:
            source_template = _load_source_template(template_project_path)
        except ValueError as e:
            sublime.error_message("Subtree: {} (R040014)".format(e))
            return

        sublime.set_timeout_async(
            lambda: self._run_open(
                root, config, main_dir, candidate, template_name, source_template,
                branch, new_worktree_dir, new_project_path, project_filename,
            ),
            0,
        )

    def _run_open(self, root, config, main_dir, candidate, template_name, source_template,
                  branch, new_worktree_dir, new_project_path, project_filename):
        # R040015 / R040016: base ref is None for local, the remote ref for remote-only.
        base_branch = None if candidate["remote"] is None else candidate["ref"]

        try:
            # R040021 / R040023: `_do_create` keys copying and the path rewrite off
            # `template_name`, so both use the template-source worktree even though
            # git runs in `main_dir` (R040015 / R040016).
            warnings = _do_create(
                main_dir, template_name, source_template,
                new_worktree_dir, new_project_path,
                branch, base_branch, project_filename, root, config,
                copy_directories=_get_copy_directories(config),
                copy_progress=_status_progress_callback("Open"),
                on_rewritten=_status_rewrite_callback("Open"),
            )
        except GitError as e:
            sublime.error_message(
                "Subtree: git worktree add failed: {} (R040020)".format(e)
            )
            return
        except OSError as e:
            sublime.error_message(
                "Subtree: Open succeeded in git but failed writing Subtree files: {}.\n\n"
                "Inspect {} manually.".format(e, root)
            )
            return

        if warnings:
            sublime.message_dialog(
                "Subtree: Open finished with warnings (R040022):\n\n" + "\n".join(warnings)
            )
        sublime.set_timeout(
            lambda: _open_project_and_close(
                self.window, new_project_path, "Open", close_window=False
            ),
            0,
        )
        # R040025: mirror into herdr after the window is on its way (R090007).
        _herdr_after_operation(config, main_dir, new_worktree_dir, "open", "Open")


class SubtreeSwitchCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R050001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Switch requires a folder open in the window (R050001)."
            )
            return

        # R050002 / R050003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R050003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R050004: read + validate config.
        try:
            config = _read_config(root)
        except (OSError, ValueError) as e:
            sublime.error_message("Subtree: {} (R050004)".format(e))
            return

        # R050005: identify the current worktree (may be None).
        current = _identify_current_worktree(folders[0], root, config)

        # R050006: build the candidate list, excluding the current worktree.
        candidates = [wt for wt in config["worktrees"] if wt["name"] != current]
        if not candidates:
            sublime.error_message(
                "Subtree: No other worktrees to switch to "
                "(only the current worktree is managed) (R050006)."
            )
            return

        names = [wt["name"] for wt in candidates]
        self.window.show_quick_panel(
            names,
            lambda idx: self._on_picked(root, candidates, idx),
            placeholder="Pick worktree to switch to",
        )

    def _on_picked(self, root, candidates, idx):
        if idx < 0:
            return  # R050007: user dismissed.

        entry = candidates[idx]
        project_path = os.path.join(
            root, SUBLIME_PROJECTS_DIRNAME, entry["project_file"]
        )

        # R050008: project file must exist.
        if not os.path.isfile(project_path):
            sublime.error_message(
                "Subtree: Sublime-project file missing: {} (R050008).".format(project_path)
            )
            return

        # R050009: open the new project and close this window.
        _open_project_and_close(self.window, project_path, "Switch")


class SubtreeEditConfigCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R070001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Edit Config requires a folder open in the window (R070001)."
            )
            return

        # R070002 / R070003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R070003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R070004: open the config file for editing in this window.
        self.window.open_file(os.path.join(root, CONFIG_FILENAME))


class SubtreeRemoveCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R060001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Remove requires a folder open in the window (R060001)."
            )
            return

        # R060002 / R060003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R060003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R060004: read + validate config.
        try:
            config = _read_config(root)
        except (OSError, ValueError) as e:
            sublime.error_message("Subtree: {} (R060004)".format(e))
            return

        # R060005: list excludes the main worktree (R010001 forbids removing it).
        main_name = config["meta_information"]["main_worktree"]
        candidates = [wt for wt in config["worktrees"] if wt["name"] != main_name]
        if not candidates:
            sublime.error_message(
                "Subtree: No removable worktrees (only the main worktree is managed) (R060005)."
            )
            return

        names = [wt["name"] for wt in candidates]
        self.window.show_quick_panel(
            names,
            lambda idx: self._on_picked(root, config, candidates, idx),
            placeholder="Pick worktree to remove",
        )

    def _on_picked(self, root, config, candidates, idx):
        if idx < 0:
            return  # R060006: user dismissed.

        entry = candidates[idx]
        worktree_name = entry["name"]
        worktree_dir = os.path.join(root, WORKTREES_DIRNAME, worktree_name)

        # R060007: reject if user picked their own currently-open worktree.
        current = _identify_current_worktree(self.window.folders()[0], root, config)
        if current == worktree_name:
            sublime.error_message(
                "Subtree: Cannot remove the currently opened worktree '{}'. "
                "Switch to another worktree first (R060007).".format(worktree_name)
            )
            return

        # R060018 / R060008 / R060009 / R060010 / R060011: all pre-checks under one roof.
        ok, reason = _confirm_safe_removal(
            worktree_dir, worktree_name, _get_protected_directories(config)
        )
        if not ok:
            sublime.error_message("Subtree: {}".format(reason))
            return

        # Slow work off the UI thread.
        sublime.set_timeout_async(
            lambda: self._run_remove(root, config, entry, worktree_dir),
            0,
        )

    def _run_remove(self, root, config, entry, worktree_dir):
        try:
            main_dir = _find_main_worktree(root, config)
        except ValueError as e:
            sublime.error_message("Subtree: {}".format(e))
            return

        try:
            cleanup = _do_remove(root, config, entry, worktree_dir, main_dir)
        except GitError as e:
            sublime.error_message(
                "Subtree: git worktree remove failed: {} (R060016)".format(e)
            )
            return
        except OSError as e:
            sublime.error_message(
                "Subtree: Remove failed mid-operation: {}.\n\n"
                "Inspect {} manually (R060016).".format(e, root)
            )
            return

        skipped = [
            tool for tool in ("pipenv", "docker") if not cleanup[tool]
        ]
        suffix = ""
        if skipped:
            suffix = " ({} not installed; cleanup skipped)".format(
                " and ".join(skipped)
            )
        sublime.status_message(
            "Subtree: removed worktree '{}'{}".format(entry["name"], suffix)
        )
        # R060019: close the worktree in herdr once it is gone (R090008).
        _herdr_after_operation(config, main_dir, worktree_dir, "close", "Remove")


class SubtreePruneCommand(sublime_plugin.WindowCommand):
    def run(self):
        # R080001: must have a folder open.
        folders = self.window.folders()
        if not folders:
            sublime.error_message(
                "Subtree: Prune requires a folder open in the window (R080001)."
            )
            return

        # R080002 / R080003: locate root.
        root = _find_root(folders[0])
        if root is None:
            sublime.error_message(
                "Subtree: No {} found at or above {} (R080003).".format(
                    CONFIG_FILENAME, folders[0]
                )
            )
            return

        # R080004: read + validate config.
        try:
            config = _read_config(root)
        except (OSError, ValueError) as e:
            sublime.error_message("Subtree: {} (R080004)".format(e))
            return

        # R080005: find stale entries (missing worktree dir, excluding main).
        stale = _find_stale_worktrees(root, config)
        # R080011: find orphaned files (against the config as it is now — before
        # dropping stale entries — so stale entries' files are not double-counted).
        orphans = _find_orphan_files(root, config)

        # R080006: nothing to do.
        if not stale and not orphans:
            sublime.status_message(
                "Subtree: nothing to prune (config and sublime_projects/ are in sync)."
            )
            return

        # R080007 / R080008: drop stale entries and delete their files (rewrites
        # config). Skipped when there are no stale entries so the config is left
        # untouched for an orphan-only prune.
        results, warnings = [], []
        if stale:
            try:
                results, warnings = _do_prune(root, config, stale)
            except OSError as e:
                sublime.error_message(
                    "Subtree: Prune failed rewriting {}: {}.\n\n"
                    "Inspect {} manually (R080010).".format(CONFIG_FILENAME, e, root)
                )
                return

        # R080012: delete orphaned project/workspace files.
        orphans_removed, orphan_warnings = _delete_orphan_files(orphans)
        warnings.extend(orphan_warnings)

        # R080009: report every pruned entry and deleted file to the console log.
        for r in results:
            print("Subtree (Prune): removed stale worktree entry '{}'".format(r["name"]))
            for path in r["removed_files"]:
                print("Subtree (Prune):   deleted {}".format(path))
        for path in orphans_removed:
            print("Subtree (Prune): deleted orphaned file {}".format(path))
        for w in warnings:
            print("Subtree (Prune): {}".format(w))

        parts = []
        if results:
            names = ", ".join(r["name"] for r in results)
            parts.append(
                "pruned {} stale worktree entr{} ({})".format(
                    len(results), "y" if len(results) == 1 else "ies", names
                )
            )
        if orphans_removed:
            parts.append(
                "deleted {} orphaned file{}".format(
                    len(orphans_removed), "" if len(orphans_removed) == 1 else "s"
                )
            )
        summary = "Subtree: {}.".format("; ".join(parts) if parts else "nothing to prune")
        if warnings:
            sublime.message_dialog(summary + "\n\nWarnings:\n" + "\n".join(warnings))
        else:
            sublime.status_message(summary)
