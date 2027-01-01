# SPDX-License-Identifier: Apache-2.0
"""git footprint BASE: list every file each input ref changes since its merge base with BASE.

Reads one ref per record on stdin and writes `ref TAB status TAB path` records, the same
set of files a pull request's "files changed" tab shows. SPEC: "git footprint BASE".
"""

import collections
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

from ._common import (EXIT_NOTHING, Fail, check_safe, git, git_error, ignore_signals,
                      install_signal_handlers, parse_args, read_records, resolve, resolve_many,
                      run, show, usage_and_version, Records)
from ._worktree import is_worktree_ref, snapshot
from .pairmerge import private_object_env, remove_tree, repository_layout

NAME = "footprint"

# How many refs are compared at once. Each one runs one git process at a time.
WORKERS = 8
USAGE = """usage: git footprint [-z] [--json] BASE < refs

For each ref on stdin, list the files it changes compared with its merge base with BASE:
  ref TAB status TAB path      (status: A, M, D or T; renames are D + A)
A ref written worktree:PATH is the worktree at PATH as it is now, uncommitted work included.

  --json      write the records as a JSON array of objects (ref, status, path)
  -z          records end with NUL instead of LF, on input and output
  -h          show this help
  --version   show the version"""


def merge_base(base_sha, sha, ref, base, env=None):
    """Return the merge base of BASE and one ref.

    Args:
        base_sha: BASE's commit id (bytes).
        sha: The ref's commit id (bytes).
        ref: The ref as the caller wrote it, for messages.
        base: BASE as the caller wrote it, for messages.
        env: Environment variables for git (the private object directory), or None.

    Returns:
        The merge base commit id (bytes).

    Raises:
        Fail: The two share no history ("no merge base"), or git merge-base fails.

    SPEC: "Shallow or unrelated histories".
    """
    code, out, err = git(["merge-base", base_sha, sha], env)
    # merge-base exits 1 with no output when there is no common ancestor.
    if code == 1 and not out.strip():
        raise Fail("no merge base between %s and %s" % (show(base), show(ref)))
    if code != 0:
        raise Fail("git merge-base failed for %s: %s" % (show(ref), git_error(err, code)))
    # Without --all, merge-base prints one best common ancestor; keep just its id.
    return out.split(b"\n")[0].strip()


def changed_files(mb, sha, env=None):
    """Return [(status, path)] of what `sha` changes relative to `mb`, sorted by path bytewise.

    Renames and copies are off, so a rename is D of the old path plus A of the new one.
    External diff drivers and textconv are off: only names are wanted. Paths are relative to
    the repository root whatever diff.relative says, and a submodule pointer change counts
    whatever diff.ignoreSubmodules says.

    Args:
        mb: The merge base commit id (bytes).
        sha: The ref's commit id (bytes).
        env: Environment variables for git (the private object directory), or None.

    Returns:
        A list of (status, path) bytes tuples, sorted by path bytewise.

    Raises:
        Fail: git diff fails or prints output that is not status/path pairs.

    SPEC: "git footprint BASE" (the pinned diff) and "Determinism".
    """
    # Each flag overrides a config setting that could otherwise change the file list.
    code, out, err = git(["diff", "--name-status", "-z", "--no-renames", "--no-ext-diff",
                          "--no-textconv", "--no-relative", "--ignore-submodules=none", mb, sha],
                         env)
    if code != 0:
        raise Fail("git diff failed: %s" % git_error(err, code))
    # -z name-status output is "STATUS NUL PATH NUL" repeated; drop the final empty tail.
    parts = out.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    # An odd count means the output is not status/path pairs: refuse rather than misalign.
    if len(parts) % 2:
        raise Fail("unexpected git diff output")
    pairs = [(parts[i], parts[i + 1]) for i in range(0, len(parts), 2)]
    # Sort by path bytewise (SPEC "Determinism"); git's own order may follow diff.orderFile.
    pairs.sort(key=lambda pair: pair[1])
    return pairs


def in_order(pool, function, items):
    """Yield (item, future of function(item)) in input order, a few items ahead at a time.

    Only 2 * WORKERS items are ever started or waiting, so the results held in memory stay few
    and a failure leaves little started work behind.

    Args:
        pool: The ThreadPoolExecutor to run in.
        function: Called with one item.
        items: The items, as a list.

    Yields:
        (item, future); future.result() returns the value or raises what the call raised.
    """
    waiting = collections.deque()
    for item in items:
        waiting.append((item, pool.submit(function, item)))
        if len(waiting) >= 2 * WORKERS:
            yield waiting.popleft()
    while waiting:
        yield waiting.popleft()


def footprint(argv):
    """Run git footprint.

    Args:
        argv: The arguments, without the program name.

    Returns:
        EXIT_NOTHING: a footprint is not a finding.

    Raises:
        Fail: A usage error, an unknown BASE or ref, an unsafe name or no merge base.

    SPEC: "git footprint BASE".
    """
    opts, positionals = parse_args(argv, ("-z", "--json", "-h", "--version"), ())
    if usage_and_version(opts, NAME, USAGE):
        return EXIT_NOTHING
    if len(positionals) != 1:
        raise Fail("expected exactly one BASE argument (see -h)")
    zero = bool(opts.get("-z"))
    as_json = bool(opts.get("--json"))
    out = Records(("ref", "status", "path"), zero, as_json)
    safe = zero or as_json
    # Resolve BASE before reading stdin, so a bad BASE fails even with no input.
    base_sha = resolve(positionals[0])
    # First pass: check and resolve every ref, so a bad one fails before any diff runs.
    refs = []
    seen = set()
    # A worktree: ref is snapshotted into a private object directory, made on first use and
    # removed on the way out, so the repository itself is never written to.
    tempdir, env, counter = None, None, [0]
    pool = ThreadPoolExecutor(max_workers=WORKERS)
    install_signal_handlers()
    try:
        records = read_records(zero)
        known = resolve_many([ref for _, ref in records])
        for number, ref in records:
            # A repeated ref (same spelling) is processed once, at its first occurrence.
            if ref in seen:
                continue
            seen.add(ref)
            try:
                # A record is the whole ref; in LF mode a TAB or CR in it cannot round-trip.
                check_safe(ref, safe, "ref")
                if is_worktree_ref(ref):
                    if tempdir is None:
                        objects, _ = repository_layout()
                        tempdir = tempfile.mkdtemp(prefix="git-footprint-")
                        env = private_object_env(tempdir, objects)
                    refs.append((number, ref, snapshot(ref, env, tempdir, counter)))
                else:
                    refs.append((number, ref, known.get(ref) or resolve(ref)))
            except Fail as exc:
                raise Fail("record %d: %s" % (number, exc))

        def compare(item):
            """Return the changed files of one (number, ref, sha)."""
            _, ref, sha = item
            return changed_files(merge_base(base_sha, sha, ref, positionals[0], env), sha, env)

        # Second pass: list each ref's files, refs in input order whichever finishes first.
        for (number, ref, _), result in in_order(pool, compare, refs):
            try:
                for status, path in result.result():
                    check_safe(path, safe, "path")
                    # The ref is printed exactly as the caller wrote it.
                    out.write((ref, status, path))
            except Fail as exc:
                # Errors about this ref name its record (SPEC "Record errors").
                raise Fail("record %d: %s" % (number, exc))
    finally:
        # Nothing may interrupt the removal of the private directory, and no git process may
        # still be using it: drop what has not started and wait for what has.
        ignore_signals()
        pool.shutdown(wait=True, cancel_futures=True)
        if tempdir is not None:
            remove_tree(tempdir)
    out.finish()
    # A footprint is not a finding: success is always 0.
    return EXIT_NOTHING


def main():
    """Console-script entry point: run on sys.argv and exit with the SPEC's status.

    Raises:
        SystemExit: Always (0 or 2).

    SPEC: "Common rules" (console scripts) and "Exit status".
    """
    run(NAME, lambda: footprint(sys.argv[1:]))


if __name__ == "__main__":
    main()
