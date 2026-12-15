"""Git utility functions for repository operations."""

import multiprocessing
import re
import subprocess
from multiprocessing.managers import DictProxy

import pygit2

from .constants import CacheFlags


def oid(repo: pygit2.Repository, revision: str) -> pygit2.Oid:
    """Return oid from human parsable revision: HEAD, <sha1>, <branch_name>."""
    return repo.revparse_single(revision).id


def is_ancestor(
    repo: pygit2.Repository, potential_ancestor: pygit2.Commit, of_commit: pygit2.Commit
) -> bool:
    return repo.merge_base(potential_ancestor.id, of_commit.id) == potential_ancestor.id


def rev_list(
    repo: pygit2.Repository, start: pygit2.Oid, end: pygit2.Oid, paths: list[str]
) -> list[pygit2.Commit]:
    """Return the non-merge commits of start..end touching the given paths, newest first.

    Runs the git command line rather than libgit2, as path limiting is orders of magnitude faster
    with the commit-graph and its changed-path Bloom filters. --full-history keeps the commits of
    side branches which a merge resolved to the other side."""
    command = ["git", "-C", repo.path, "rev-list", "--full-history", "--no-merges"]
    command += [str(end), f"^{start}", "--", *paths]
    output = subprocess.run(command, capture_output=True, text=True, check=True).stdout
    commits: list[pygit2.Commit] = []
    for sha1 in output.split():
        commit = repo.get(sha1)
        assert isinstance(commit, pygit2.Commit)
        commits.append(commit)
    return commits


def commit_title(commit: pygit2.Commit) -> str:
    """Given a Commit object, return the commit title."""
    return (commit.message.splitlines() or [""])[0]


def normalized_message(commit: pygit2.Commit) -> str:
    """Commit message without trailing whitespace nor surrounding blank lines."""
    return "\n".join(line.rstrip() for line in commit.message.strip().splitlines())


def message_changed(left_commit: pygit2.Commit, right_commit: pygit2.Commit) -> bool:
    """Return True if both commits do not share the same message."""
    return normalized_message(left_commit) != normalized_message(right_commit)


def cached_patchid_ref(revision: str) -> str:
    """Poor man's cache in git refs directly using merkle trees."""
    return f"refs/patchids/from_revision/" f"{revision[:2]}/{revision[2:4]}/{revision[4:]}"


_repo: None | pygit2.Repository = None
_commit_by_patchid_str: None | DictProxy = None


def patchid(repo: pygit2.Repository, commit: pygit2.Commit, cache_flags: CacheFlags) -> pygit2.Oid:
    cached_ref = cached_patchid_ref(str(commit.id))
    try:
        if CacheFlags.READ_FROM_CACHE not in cache_flags:
            raise KeyError("Do not use the cache")
        blob = repo.revparse_single(cached_ref)
        assert isinstance(blob, pygit2.Blob)
        o = pygit2.Oid(blob.read_raw())
    except KeyError:
        diff = repo.diff(commit, commit.parents[0])
        o = diff.patchid
        if CacheFlags.WRITE_TO_CACHE in cache_flags:
            blob_oid = repo.create_blob(diff.patchid.raw)
            repo.references.create(cached_ref, blob_oid, force=True)
    return o


def patchid_map_fn(
    revision: str, cache_flags: CacheFlags = CacheFlags.READ_FROM_CACHE | CacheFlags.WRITE_TO_CACHE
) -> None:
    """Given a revision stuff the commits_patchid dict with its patchid."""
    if _repo is None:
        raise RuntimeError("_repo needs to be defined")
    if _commit_by_patchid_str is None:
        raise RuntimeError("_commit_by_patchid_str needs to be defined")
    commit = _repo.get(pygit2.Oid(hex=revision))
    assert isinstance(commit, pygit2.Commit)
    _commit_by_patchid_str[str(patchid(_repo, commit, cache_flags))] = revision


def patchids(
    repo: pygit2.Repository,
    commits_oids: list[pygit2.Oid],
    cache_flags: CacheFlags,
) -> dict[str, str]:
    """Return a dict[Commit] -> Patchid."""
    global _repo, _commit_by_patchid_str
    _repo = repo
    # Use 'fork' explicitly: forkserver (Python 3.14+ default) fails with -1 fds
    # when Manager() is called from within asyncio.to_thread().
    ctx = multiprocessing.get_context("fork")
    with ctx.Manager() as manager:
        _commit_by_patchid_str = manager.dict()
        with ctx.Pool(multiprocessing.cpu_count()) as p:
            p.starmap(
                patchid_map_fn,
                # Oids objects cannot be pickled so use string representation
                [(str(oid), cache_flags) for oid in commits_oids],
            )
        return dict(_commit_by_patchid_str)


_CHERRY_PICK_PATTERN = re.compile(
    r"\(cherry picked from commit ([0-9a-f]{40})\)"
    r"|[Cc]ommit ([0-9a-f]{40}) [Uu]pstream"
    r"|\[ *[Uu]pstream commit ([0-9a-f]{40}) *\]"
)


def cherry_pick_references(message: str) -> list[str]:
    """Return sha1 strings from cherry-pick references, in message order."""
    return [
        next(sha1 for sha1 in match.groups() if sha1)
        for match in _CHERRY_PICK_PATTERN.finditer(message)
    ]


def cherry_pick_parents(commit: pygit2.Commit) -> list[str]:
    """Return sha1 strings from cherry-pick references, in commit message order."""
    return cherry_pick_references(commit.message)


# Fixes: 123456789abc ("some commit title")
_FIXES_PATTERN = re.compile(
    r'^\s*Fixes:\s*([0-9a-f]{7,40})\b(?:\s*\("(.*)"\))?', re.IGNORECASE | re.MULTILINE
)


def fixes_references(message: str) -> list[tuple[str, str]]:
    """Return the (lowercase sha1 prefix, title) of each Fixes: tag, title being "" if absent."""
    return [(sha1.lower(), title) for sha1, title in _FIXES_PATTERN.findall(message)]


def git_log_messages(
    repo: pygit2.Repository, revisions: list[str], paths: list[str], grep: None | str = None
) -> list[tuple[str, str]]:
    """Return the (sha1, message) of the commits listed by git log, newest first.

    Runs the git command line rather than libgit2, as it is much faster on large histories thanks
    to the commit-graph and its changed-path Bloom filters. The grep pattern is a case insensitive
    extended regular expression, matched against each line of the message."""
    command = ["git", "-C", repo.workdir, "log", "-z", "--format=%H%n%B"]
    if grep is not None:
        command += ["-i", "-E", f"--grep={grep}"]
    command += [*revisions, "--", *paths]
    output = subprocess.run(
        command, capture_output=True, text=True, errors="replace", check=True
    ).stdout
    commits = []
    for entry in output.split("\0"):
        if entry:
            sha1, _, message = entry.partition("\n")
            commits.append((sha1, message))
    return commits


def abbrev(oid: pygit2.Oid):
    return str(oid)[:12]
