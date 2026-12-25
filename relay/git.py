"""Git plumbing for job branches, machine placement and the repository digest.

Relay.jobs also uses this module to check and clean a job worktree at teardown.
"""

import os
import signal
import subprocess
import time
from fnmatch import fnmatchcase
from pathlib import Path

from .common import RelayError


class Unreachable(RelayError):
    """Origin didn't answer, so nothing is known about its branches."""


def git(repo, *args, check=True, data=None, timeout=None):
    # Ignore inherited repository selectors. Relay always operates on the
    # checkout explicitly passed by its caller.
    env = dict(os.environ)
    for key in (
        "GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
        "GIT_NAMESPACE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    ):
        env.pop(key, None)
    env.update(GIT_NO_LAZY_FETCH="1", GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0")
    argv = ["git", "-C", str(repo), *args]
    if timeout is None:
        result = subprocess.run(argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    else:
        result = limited(argv, env, timeout)
    if check and result.returncode:
        detail = result.stderr or result.stdout
        raise RelayError(detail.decode(errors="replace").strip() or f"git {args[0]} failed.")
    return result


def limited(argv, env, timeout):
    # Git talks to a remote through child processes that keep its pipes open.
    # Give it a process group of its own, so that the time limit ends all of them.
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=env, start_new_session=True) as child:
        try:
            output, errors = child.communicate(timeout=max(timeout, 0))
        except BaseException as error:
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            if isinstance(error, subprocess.TimeoutExpired):
                raise Unreachable("Git ran out of time while it waited for origin.") from None
            raise
    return subprocess.CompletedProcess(argv, child.returncode, output, errors)


def value(repo, *args):
    return os.fsdecode(git(repo, *args).stdout.rstrip(b"\n"))


def checkout(path):
    path = Path(path).expanduser().resolve()
    result = git(path, "rev-parse", "--show-toplevel", check=False)
    if result.returncode:
        raise RelayError(f"Expected a Git checkout at {path}.")
    return Path(os.fsdecode(result.stdout.rstrip(b"\n"))).resolve()


def branch(repo):
    result = git(repo, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    return os.fsdecode(result.stdout.rstrip(b"\n")) if result.returncode == 0 else None


def common_dir(repo):
    return Path(value(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def git_idle(repo):
    # A merge, rebase or sequencer job owns the checkout until it finishes.
    for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        path = Path(value(repo, "rev-parse", "--git-path", name))
        if (repo / path).exists():
            raise RelayError(f"Finish the Git operation in {repo} ({name}) first.")
    if git(repo, "ls-files", "-u", "-z").stdout:
        raise RelayError(f"Resolve the unmerged paths in {repo} first.")


def dirty_paths(repo, ignored=False):
    # Overlap checks use Git's compact view of ignored directories.
    return {path for _, path in status_paths(repo, "matching" if ignored else None)}


def status_paths(repo, ignored, *, untracked="all", paths=()):
    # Disable rename detection so both endpoints are checked independently.
    # A scoped lookup treats every path as literal, even when it contains glob characters.
    args = ["--literal-pathspecs", "-c", "status.renames=false", "status", "--porcelain=v1", "-z",
            f"--untracked-files={untracked}"]
    if ignored:
        args.append(f"--ignored={ignored}")
    if paths:
        args.extend(("--", *paths))
    return [(field[:2], os.fsdecode(field[3:])) for field in git(repo, *args).stdout.split(b"\0") if field]


def refuse_worktree_paths(paths):
    names = ", ".join(repr(path) for path in sorted(paths)[:5])
    raise RelayError(f"Job worktree has uncommitted or ignored files: {names}. "
                     "Commit them on the job branch, move them, or delete them, then run this again.")


def worktree_disposables(worktree, config):
    # Git lists a folder as one entry when nothing inside it is tracked and either
    # an ignore rule covers the folder itself or it holds an untracked file. If its
    # name is on a list, the folder goes whole and its contents are never listed.
    worktree = Path(worktree)
    entries = status_paths(worktree, "matching", untracked="normal")
    ignored = {path for state, path in entries if state == b"!!"}
    disposable, blocked = [], []
    while entries:
        state, path = entries.pop()
        patterns = config["disposable"]
        if state == b"!!":
            patterns = patterns + config["disposable_if_ignored"]
        # A tracked change blocks removal even when its path matches a pattern.
        if state not in (b"??", b"!!"):
            blocked.append(path)
        elif any(fnmatchcase(part, pattern) for part in Path(path).parts for pattern in patterns):
            disposable.append(path)
        elif not path.endswith("/"):
            blocked.append(path)
        elif os.path.lexists(worktree / path / ".git"):
            # Git names a repository of its own as one entry, and that blocks. It
            # lists the files instead when this .git is no working repository.
            for entry in status_paths(worktree, "traditional", paths=(path,)):
                if entry[1] == path:
                    blocked.append(path)
                else:
                    entries.append(entry)
        else:
            # The folder's own name is on no list, but names inside it may be. An
            # ignored folder's contents are all ignored. In an untracked folder,
            # Git has already listed whatever is ignored as entries of its own.
            entries.extend((state, child) for child in folder_entries(worktree, path) if child not in ignored)
    if blocked:
        refuse_worktree_paths(blocked)
    return disposable


def folder_entries(worktree, folder):
    # Name entries as Git does: a slash ends a folder and never a symlink. Git
    # reports no pipes or sockets, so they can't block a cleanup.
    with os.scandir(worktree / folder) as children:
        for child in children:
            if child.is_dir(follow_symlinks=False):
                yield f"{folder}{child.name}/"
            elif child.is_file(follow_symlinks=False) or child.is_symlink():
                yield folder + child.name


def clean_disposables(worktree, config):
    # Recheck just before removing anything. Git clean preserves tracked files
    # and unlinks symlinks. Bound the size of each list of literal pathspecs.
    paths = worktree_disposables(worktree, config)
    batch, size = [], 0
    for path in paths:
        width = len(os.fsencode(path)) + 1
        if size + width > 32_768 and batch:
            git(worktree, "--literal-pathspecs", "clean", "-qfdx", "--", *batch)
            batch, size = [], 0
        batch.append(path)
        size += width
    if batch:
        git(worktree, "--literal-pathspecs", "clean", "-qfdx", "--", *batch)
    # Git clean skips embedded repositories. Also check for files written
    # during cleanup, since worktree remove can discard ignored files.
    remaining = status_paths(worktree, "traditional")
    if remaining:
        refuse_worktree_paths({path for _, path in remaining})


def changed_paths(repo, before, after):
    data = git(repo, "diff", "--name-only", "-z", "--no-renames", before, after).stdout
    return {os.fsdecode(path) for path in data.split(b"\0") if path}


def overlaps(dirty, changed):
    # File/directory replacements can overlap without sharing an exact path.
    dirty = {path.rstrip("/") for path in dirty}
    changed = {path.rstrip("/") for path in changed}

    def ancestors(path):
        parts = path.split("/")
        return {"/".join(parts[:i]) for i in range(1, len(parts))}

    return sorted(path for path in dirty if (
        path in changed or ancestors(path) & changed
        or any(candidate.startswith(path + "/") for candidate in changed)
    ))


def other_checkouts(repo, ref=None):
    # Keep paths with spaces intact and include every recorded worktree when
    # relay.jobs checks whether a missing directory still needs pruning.
    records = git(repo, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0\0")
    return [
        Path(os.fsdecode(fields[0][len(b"worktree "):])).resolve()
        for fields in (record.split(b"\0") for record in records)
        if fields[0].startswith(b"worktree ") and (ref is None or b"branch " + os.fsencode(ref) in fields)
    ]


def push_job_branch(repo, branch, sha=None):
    # Only publish the named branch, even if the repo normally mirrors
    # refs, includes tags or pushes submodules. Require a newly created ref:
    # Git can return success for an already up-to-date ref despite the lease.
    # `sha` publishes a commit that has no local branch.
    ref = f"refs/heads/{branch}"
    result = git(repo, "-c", "remote.origin.mirror=false", "push", "--porcelain", "--no-follow-tags",
                 "--recurse-submodules=no", f"--force-with-lease={ref}:", "origin", f"{sha or ref}:{ref}")
    if not any(line.startswith(b"*\t") for line in result.stdout.splitlines()):
        raise RelayError(f"Origin already has {branch}. Choose a different job title and retry.")


def message_commit(repo, parent, message):
    # An empty commit that carries text to a cloud machine. Git reads the message
    # from stdin without cleaning it up, and no local ref points at the commit.
    result = git(repo, "-c", "i18n.commitEncoding=UTF-8", "commit-tree", f"{parent}^{{tree}}", "-p", parent,
                 data=message)
    return os.fsdecode(result.stdout.strip())


def remote_tip(repo, branch, timeout=None):
    # Return the branch's commit on origin, or None when origin has no such branch.
    result = git(repo, "ls-remote", "--exit-code", "--refs", "origin", f"refs/heads/{branch}",
                 check=False, timeout=timeout)
    if result.returncode == 2:
        return None
    if result.returncode:
        raise Unreachable(f"Could not look up {branch} on origin.")
    return os.fsdecode(result.stdout.split(b"\t", 1)[0])


def fetch_branch(repo, branch, timeout=None):
    """Fetch the commits of one branch and return its tip, or None when origin has no such branch.

    `timeout` covers both network calls. Naming the ref works in checkouts that
    track a subset of refs, and FETCH_HEAD stays as the user left it.
    """
    deadline = None if timeout is None else time.monotonic() + timeout
    tip = remote_tip(repo, branch, timeout)
    if tip is None or git(repo, "cat-file", "-e", f"{tip}^{{commit}}", check=False).returncode == 0:
        return tip
    result = git(repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules", "origin",
                 f"refs/heads/{branch}", check=False, timeout=None if deadline is None else deadline - time.monotonic())
    # A branch that moved between the two calls leaves the first tip unfetched.
    if result.returncode or git(repo, "cat-file", "-e", f"{tip}^{{commit}}", check=False).returncode:
        raise Unreachable(f"Could not fetch {branch} from origin.")
    return tip


def delete_job_branch(repo, branch):
    # An already absent remote ref is success, so cleanup remains retryable.
    # The lease protects an update made between the lookup and deletion.
    ref = f"refs/heads/{branch}"
    try:
        tip = remote_tip(repo, branch)
    except Unreachable:
        raise RelayError(f"Could not check {branch} on origin. Retry cleanup once origin is reachable.") from None
    if tip is None:
        return
    git(repo, "-c", "remote.origin.mirror=false", "push", "--no-follow-tags",
        "--recurse-submodules=no", f"--force-with-lease={ref}:{tip}", "origin", f":{ref}")


def merge_tip(repo, original, job, job_branch):
    # Compute conflicts in Git's object store without touching the checkout.
    if git(repo, "merge-base", "--is-ancestor", original, job, check=False).returncode == 0:
        return job
    if git(repo, "merge-base", "--is-ancestor", job, original, check=False).returncode == 0:
        return original
    result = git(repo, "merge-tree", "--write-tree", original, job, check=False)
    if result.returncode == 1:
        raise RelayError(f"Merge conflicts with {job_branch}. Both branches and the checkout are intact.")
    if result.returncode:
        raise RelayError("Git could not preview the merge: " + result.stderr.decode(errors="replace").strip())
    tree = os.fsdecode(result.stdout.splitlines()[0])
    # A prepared two-parent commit can be fast-forwarded onto the target. Git
    # then preserves unrelated staged edits, as it does for a regular fast-forward.
    return value(repo, "commit-tree", tree, "-p", original, "-p", job, "-m", f"Merge {job_branch}")
