# SPDX-License-Identifier: Apache-2.0
"""Implementer's tests for git pairmerge, run against real temporary git repositories."""

import hashlib
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

# The footprint suite's helpers: one way to build fixtures and run commands.
from test_impl_footprint import ROOT, git, tool, write


def git_version():
    """Return git's (major, minor), e.g. (2, 50) for "git version 2.50.1 (Apple Git-155)".

    SPEC: "Merge mechanism" (version floor).
    """
    out = subprocess.run(["git", "version"], stdout=subprocess.PIPE).stdout
    # search, not match: vendor builds wrap the number in extra text.
    match = re.search(rb"(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2)))


# git pairmerge needs git 2.43 (SPEC "Version floor"); older hosts run the floor test only.
HAS_FLOOR = git_version() >= (2, 43)


def object_store(repo):
    """Return {relative path: sha256 of bytes} for every file under .git/objects, packs included.

    SPEC: "Merge mechanism" (nothing is written to the repository).
    """
    base = os.path.join(repo, ".git", "objects")
    snapshot = {}
    for root, _, files in os.walk(base):
        for name in files:
            full = os.path.join(root, name)
            with open(full, "rb") as handle:
                # Hash contents, not just names: a rewritten pack could keep its name.
                snapshot[os.path.relpath(full, base)] = hashlib.sha256(handle.read()).hexdigest()
    return snapshot


@unittest.skipUnless(HAS_FLOOR, "git pairmerge needs git 2.43 or later")
class PairmergeTest(unittest.TestCase):
    """main has CHANGELOG.md and lib.txt; a and b each append to CHANGELOG.md; c edits lib.txt.

    SPEC: "git pairmerge" and "Merge mechanism".
    """

    def setUp(self):
        """Build the fixture and pack it, so the object store has loose and packed objects."""
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        repo = self.repo
        git(repo, "init", "-q", "-b", "main")
        write(repo, "CHANGELOG.md", "# log\n")
        write(repo, "lib.txt", "lib\n")
        git(repo, "add", "CHANGELOG.md", "lib.txt")
        git(repo, "commit", "-q", "-m", "base")
        for branch in ("a", "b"):
            git(repo, "switch", "-q", "-c", branch, "main")
            write(repo, "CHANGELOG.md", "# log\n- %s\n" % branch)
            git(repo, "add", "CHANGELOG.md")
            git(repo, "commit", "-q", "-m", branch)
        git(repo, "switch", "-q", "-c", "c", "main")
        write(repo, "lib.txt", "lib c\n")
        git(repo, "add", "lib.txt")
        git(repo, "commit", "-q", "-m", "c")
        git(repo, "switch", "-q", "main")
        # Packed objects must be readable through the alternates entry as well as loose ones.
        git(repo, "repack", "-adq")
        # Outside the repository, so FILE cannot be mistaken for a committed attributes file.
        self.attrs = os.path.join(repo, "..", os.path.basename(repo) + "-attrs")
        with open(self.attrs, "wb") as handle:
            handle.write(b"CHANGELOG.md merge=union\n")
        self.addCleanup(os.remove, self.attrs)

    def pairmerge(self, args, stdin):
        """Run git pairmerge in the fixture; return (exit code, stdout, stderr)."""
        return tool("pairmerge", self.repo, args, stdin)

    def test_clean_conflict_dedup_and_input_order(self):
        """Pairs keep input order and refs as given; reversed repeats and extra fields are ignored.

        SPEC: "git pairmerge" (Input, Output).
        """
        # c/a stays as given (not sorted); b/a repeats a/b; c/c is a self-pair; field 3 is ignored.
        code, out, err = self.pairmerge([], b"c\ta\tCHANGELOG.md\na\tb\nb\ta\nc\tc\n")
        self.assertEqual((code, err), (1, b""))
        self.assertEqual(out, b"c\ta\tclean\t\na\tb\tconflict\tCHANGELOG.md\nc\tc\tclean\t\n")

    def test_attributes_fix_union_conflict(self):
        """CHANGELOG.md merge=union in --attributes turns the conflict clean; nothing found = 0.

        SPEC: "git pairmerge" (`--attributes FILE`) and "Exit status".
        """
        code, out, _ = self.pairmerge(["--attributes", self.attrs], b"a\tb\n")
        self.assertEqual((code, out), (0, b"a\tb\tclean\t\n"))

    def test_worktree_gitattributes_do_not_apply(self):
        """A worktree .gitattributes with merge=union does not change the default result.

        SPEC: "Merge mechanism" (the attribute source is always pinned).
        """
        # Uncommitted, in the worktree: without the pinned empty attribute tree git would use it.
        write(self.repo, ".gitattributes", "CHANGELOG.md merge=union\n")
        code, out, _ = self.pairmerge([], b"a\tb\n")
        self.assertEqual((code, out), (1, b"a\tb\tconflict\tCHANGELOG.md\n"))

    def test_object_store_unchanged(self):
        """Merging, with and without --attributes, leaves .git/objects byte-identical.

        SPEC: "Merge mechanism" (nothing is written to the repository).
        """
        before = object_store(self.repo)
        self.pairmerge([], b"a\tb\na\tc\n")
        # --attributes writes a blob and a tree: they must land in the private directory only.
        self.pairmerge(["--attributes", self.attrs], b"a\tb\n")
        self.assertEqual(object_store(self.repo), before)

    def test_a_missing_object_is_not_fetched(self):
        """In a partial clone git would run the remote's uploadpack command to fetch it."""
        git(self.repo, "switch", "-q", "a")
        write(self.repo, "CHANGELOG.md", "# log\n- a2\n")
        git(self.repo, "commit", "-q", "-a", "-m", "a2")
        oid = git(self.repo, "rev-parse", "a:CHANGELOG.md").strip()
        side = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, side, ignore_errors=True)
        script, ran = (os.path.join(side, name).replace("\\", "/") for name in ("f", "ran"))
        with open(script, "w", newline="\n") as handle:
            handle.write("#!/bin/sh\ntouch '%s'\nexit 1\n" % ran)
        os.chmod(script, 0o755)
        for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "o"),
                           ("remote.o.promisor", "true"), ("remote.o.url", side),
                           ("remote.o.uploadpack", script)):
            git(self.repo, "config", key, value)
        blob = os.path.join(self.repo, ".git", "objects", oid[:2], oid[2:])
        os.chmod(blob, 0o600)
        os.remove(blob)
        code, out, err = self.pairmerge([], b"a\tb\n")
        self.assertFalse(os.path.exists(ran), "the remote's uploadpack command ran")
        self.assertEqual((code, out), (2, b""))
        self.assertIn(b"partial clone", err)
        self.assertEqual(err.count(b"\n"), 1, err)

    def test_errors_exit_2(self):
        """Unknown ref, malformed record and unreadable FILE exit 2 before any output.

        SPEC: "git pairmerge", "Malformed input" and "Errors".
        """
        for args, stdin in (([], b"a\tb\na\tnosuch\n"), ([], b"a\n"),
                            # The first case fails on record 2, after record 1 parsed: still no output at all.
                            (["--attributes", self.attrs + ".missing"], b"a\tb\n")):
            code, out, err = self.pairmerge(args, stdin)
            self.assertEqual((code, out), (2, b""), (args, stdin))
            self.assertTrue(err.startswith(b"git-pairmerge: "), err)
            self.assertEqual(err.count(b"\n"), 1, err)

    def test_dash_ref_and_z_mode(self):
        """A ref named -x is a ref; -z ends input and output records with NUL.

        SPEC: "Refs" and "Records".
        """
        # update-ref, because git branch refuses a name starting with -.
        git(self.repo, "update-ref", "refs/heads/-x", "b")
        code, out, _ = self.pairmerge(["-z"], b"a\t-x\0")
        self.assertEqual((code, out), (1, b"a\t-x\tconflict\tCHANGELOG.md\0"))

    def test_footprint_overlap_pairmerge_pipe(self):
        """git footprint | git overlap | git pairmerge works end to end.

        SPEC: "git pairmerge" (Input: overlap output pipes in).
        """
        # Each stage's real output is the next stage's input: the SPEC's documented pipeline.
        _, footprint, _ = tool("footprint", self.repo, ["main"], b"a\nb\nc\n")
        code, overlap, _ = tool("overlap", self.repo, [], footprint)
        self.assertEqual((code, overlap), (1, b"a\tb\tCHANGELOG.md\n"))
        self.assertEqual(self.pairmerge([], overlap)[:2], (1, b"a\tb\tconflict\tCHANGELOG.md\n"))


    def test_paths_are_root_relative_from_a_subdirectory_and_bare(self):
        """Run from a subdirectory, and in a bare clone, conflicted paths stay root-relative.

        SPEC: "Paths are relative to the repository root" and "Merge mechanism".
        """
        repo = self.repo
        for branch in ("d1", "d2"):
            git(repo, "switch", "-q", "-c", branch, "main")
            write(repo, "dir/f", branch + "\n")
            git(repo, "add", "dir/f")
            git(repo, "commit", "-q", "-m", branch)
        git(repo, "switch", "-q", "main")
        # An empty subdirectory to run from: merge-tree must still be run at the root.
        os.makedirs(os.path.join(repo, "other"))
        expected = (1, b"d1\td2\tconflict\tdir/f\n")
        self.assertEqual(tool("pairmerge", os.path.join(repo, "other"), [], b"d1\td2\n")[:2],
                         expected)
        bare = repo + "-bare.git"
        self.addCleanup(shutil.rmtree, bare, ignore_errors=True)
        # A bare clone has no worktree, so the root is the git directory itself.
        git(repo, "clone", "-q", "--bare", repo, bare)
        self.assertEqual(tool("pairmerge", bare, [], b"d1\td2\n")[:2], expected)

    def test_user_merge_config_does_not_flip_verdict(self):
        """merge.renames=false would make rename-vs-edit a conflict; the pin keeps it clean.

        SPEC: "Merge mechanism" (merge settings are pinned).
        """
        repo = self.repo
        # Large enough that git sees the edited, moved file as a rename (similarity >= 50%).
        write(repo, "big.txt", "".join("line %d\n" % i for i in range(40)))
        git(repo, "add", "big.txt")
        git(repo, "commit", "-q", "-m", "big")
        git(repo, "switch", "-q", "-c", "mv", "main")
        git(repo, "mv", "big.txt", "moved.txt")
        git(repo, "commit", "-q", "-m", "mv")
        git(repo, "switch", "-q", "-c", "ed", "main")
        write(repo, "big.txt", "".join("line %d\n" % i for i in range(39)) + "edited\n")
        git(repo, "commit", "-q", "-am", "ed")
        git(repo, "switch", "-q", "main")
        # Every setting that could turn rename detection off or starve it, set hostile.
        for key, value in (("merge.renames", "false"), ("diff.renames", "false"),
                           ("merge.directoryRenames", "false"), ("merge.renameLimit", "1")):
            git(repo, "config", key, value)
        self.assertEqual(self.pairmerge([], b"mv\ted\n")[:2], (0, b"mv\ted\tclean\t\n"))

    def test_user_merge_config_does_not_hide_a_conflict(self):
        """merge.default and merge.renormalize would make a conflict clean; the pins keep it.

        SPEC: "Merge mechanism" (merge settings are pinned).
        """
        repo = self.repo
        # crlf rewrites the line ending of lib.txt and c edits the same line: a conflict in
        # git's plain line merge. The fixture writes text, so lib.txt already ends in CRLF on
        # Windows: flip whichever line ending it has, as bytes, to change only the ending.
        git(repo, "switch", "-q", "-c", "crlf", "main")
        path = os.path.join(repo, "lib.txt")
        with open(path, "rb") as handle:
            old = handle.read()
        with open(path, "wb") as handle:
            handle.write(old.replace(b"\r\n", b"\n") if b"\r\n" in old else old.replace(b"\n", b"\r\n"))
        git(repo, "commit", "-q", "-am", "crlf")
        git(repo, "switch", "-q", "main")
        self.assertEqual(self.pairmerge([], b"a\tb\ncrlf\tc\n")[:2],
                         (1, b"a\tb\tconflict\tCHANGELOG.md\ncrlf\tc\tconflict\tlib.txt\n"))
        # union resolves every conflict by keeping both sides; renormalize with autocrlf
        # treats the line-ending change as no change.
        for key, value in (("merge.default", "union"), ("merge.renormalize", "true"),
                           ("core.autocrlf", "true")):
            git(repo, "config", key, value)
        self.assertEqual(self.pairmerge([], b"a\tb\ncrlf\tc\n")[:2],
                         (1, b"a\tb\tconflict\tCHANGELOG.md\ncrlf\tc\tconflict\tlib.txt\n"))
        git(repo, "config", "--unset", "merge.default")
        self.assertEqual(self.pairmerge([], b"crlf\tc\n")[:2],
                         (1, b"crlf\tc\tconflict\tlib.txt\n"))

    @unittest.skipIf(os.name == "nt", "Windows paths cannot contain ':' after the drive")
    def test_repository_path_with_separator(self):
        """A repository directory whose name holds ':' still works (C-quoted alternates).

        SPEC: "Merge mechanism" (GIT_ALTERNATE_OBJECT_DIRECTORIES quoting).
        """
        parent = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        # ":" is the path separator in GIT_ALTERNATE_OBJECT_DIRECTORIES on POSIX.
        repo = os.path.join(parent, "col:on")
        git(self.repo, "clone", "-q", self.repo, repo)
        for branch in ("a", "b"):
            # A clone has only main locally; the pair needs local branches a and b.
            git(repo, "branch", "-q", branch, "origin/" + branch)
        self.assertEqual(tool("pairmerge", repo, [], b"a\tb\n")[:2],
                         (1, b"a\tb\tconflict\tCHANGELOG.md\n"))

    def test_single_revision_refs_only(self):
        """"^a" and ranges are exit 2 before any merge; ":/message" is a ref.

        SPEC: "Resolving a ref".
        """
        for stdin in (b"^a\tb\n", b"a\ta..b\n"):
            code, out, err = self.pairmerge([], stdin)
            self.assertEqual((code, out), (2, b""), stdin)
            self.assertIn(b"unknown ref or not a commit", err)
        # :/^c names the commit whose message starts with c: a single revision.
        self.assertEqual(self.pairmerge([], b":/^c\ta\n")[:2], (0, b":/^c\ta\tclean\t\n"))

    def test_malformed_unterminated_and_self_pair(self):
        """Empty first or second field is malformed; an unterminated record and a self-pair work.

        SPEC: "git pairmerge", "Malformed input" and "Unterminated last record".
        """
        for stdin in (b"a\t\n", b"\tb\n", b"a\n"):
            code, _, err = self.pairmerge([], stdin)
            self.assertEqual(code, 2, stdin)
            self.assertTrue(err.startswith(b"git-pairmerge: record 1: "), err)
        # No final LF, and a ref paired with itself: merged like any pair, clean.
        self.assertEqual(self.pairmerge([], b"a\ta")[:2], (0, b"a\ta\tclean\t\n"))

    def test_temp_object_dir_removed_on_success(self):
        """With TMPDIR/TEMP/TMP pointed at a private dir, that dir is empty afterwards.

        SPEC: "Merge mechanism" (the temporary directory is removed).
        """
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        # tempfile.mkdtemp reads TMPDIR on POSIX and TEMP or TMP on Windows: set all three.
        env = {"TMPDIR": tmp, "TEMP": tmp, "TMP": tmp}
        self.assertEqual(tool("pairmerge", self.repo, [], b"a\tb\na\tc\n", env)[0], 1)
        self.assertEqual(os.listdir(tmp), [])

    def test_relative_git_environment_from_subdirectory(self):
        """Relative GIT_DIR, GIT_WORK_TREE and GIT_OBJECT_DIRECTORY still work from a subdir.

        SPEC: "Merge mechanism" (merge-tree runs at the repository root).
        """
        sub = os.path.join(self.repo, "other")
        os.makedirs(sub)
        before = object_store(self.repo)
        # Relative to the subdirectory: wrong if merge-tree, run at the root, read them as given.
        env = {"GIT_DIR": "../.git", "GIT_WORK_TREE": "..",
               "GIT_OBJECT_DIRECTORY": os.path.join("..", ".git", "objects")}
        code, out, err = tool("pairmerge", sub, [], b"a\tb\na\tc\n", env)
        self.assertEqual((code, out, err),
                         (1, b"a\tb\tconflict\tCHANGELOG.md\na\tc\tclean\t\n", b""))
        self.assertEqual(object_store(self.repo), before)

    def test_no_merge_base_names_both_refs(self):
        """Unrelated histories: exit 2, `record N: no merge base for A and B`.

        SPEC: "Shallow or unrelated histories".
        """
        git(self.repo, "switch", "-q", "--orphan", "orphan")
        write(self.repo, "o.txt", "o\n")
        git(self.repo, "add", "o.txt")
        git(self.repo, "commit", "-q", "-m", "orphan")
        code, out, err = self.pairmerge([], b"a\tb\na\torphan\n")
        self.assertEqual(code, 2)
        self.assertEqual(err, b"git-pairmerge: record 2: no merge base for a and orphan\n")

    def test_reader_closing_early_is_exit_0_and_cleans_up(self):
        """EPIPE (the reader left) is a quiet exit 0, and the private temp dir is still removed.

        SPEC: "Standard streams" and "Merge mechanism".
        """
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        env = dict(os.environ, PYTHONPATH=ROOT, TMPDIR=tmp, TEMP=tmp, TMP=tmp)
        read_end, write_end = os.pipe()
        # Close the reading end before git pairmerge writes anything: every write is EPIPE.
        os.close(read_end)
        proc = subprocess.Popen([sys.executable, "-m", "git_overlap.pairmerge"], cwd=self.repo,
                                env=env, stdin=subprocess.PIPE, stdout=write_end,
                                stderr=subprocess.PIPE)
        os.close(write_end)
        # communicate feeds stdin and collects stderr without risking a pipe deadlock.
        _, err = proc.communicate(b"a\tb\na\tc\nb\tc\n")
        self.assertEqual((proc.returncode, err), (0, b""))
        self.assertEqual(os.listdir(tmp), [])


# Seven settings: lines 1, 4 and 7 (DEBUG, PORT, LOG) are two unchanged lines apart, so edits to
# different ones merge cleanly.
CONFIG = "DEBUG = False\nA = 1\nB = 2\nPORT = 8000\nC = 3\nD = 4\nLOG = 'info'\n"


@unittest.skipUnless(HAS_FLOOR, "git pairmerge needs git 2.43 or later")
class OntoTest(unittest.TestCase):
    """git pairmerge --onto main, against a main that moved on after most branches were cut.

    Cut from the first commit: a and b (same line of shared.txt), e (adds e.txt), f (DEBUG
    line, which main then changes: stale), k (notes.txt, which main then changes: stale), x
    (the PORT line, later squash-merged into main as the same change), old (merged into main),
    df1 (adds the file d) and df2 (adds d/x), a2 (on top of a), m (e with a merged in). Cut
    from the moved main: g (LOG line) and y (PORT line again, after x's change).

    SPEC: "--onto BASE".
    """

    def setUp(self):
        """Build the fixture; main moves on with DEBUG, notes.txt, x's change and old merged."""
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        git(self.repo, "init", "-q", "-b", "main")
        self.commit("main", "main", {"config.txt": CONFIG, "shared.txt": "shared\n",
                                     "notes.txt": "notes\n"})
        for name, files in (("a", {"shared.txt": "a\n"}), ("b", {"shared.txt": "b\n"}),
                            ("e", {"e.txt": "e\n"}), ("k", {"notes.txt": "k\n"}),
                            ("f", {"config.txt": CONFIG.replace("False", "None")}),
                            ("x", {"config.txt": CONFIG.replace("8000", "9000")}),
                            ("old", {"old.txt": "old\n"}), ("df1", {"d": "file\n"}),
                            ("df2", {"d/x": "dir\n"})):
            self.commit(name, "main", files)
        self.commit("a2", "a", {"shared.txt": "a2\n"})
        git(self.repo, "switch", "-q", "-c", "m", "e")
        git(self.repo, "merge", "-q", "--no-edit", "a")
        # main moves on: f and k go stale; x lands as a squash (same content, other commit).
        git(self.repo, "switch", "-q", "main")
        moved = CONFIG.replace("False", "True")
        self.commit("main", "main", {"config.txt": moved, "notes.txt": "main\n"})
        self.commit("main", "main", {"config.txt": moved.replace("8000", "9000")})
        git(self.repo, "merge", "-q", "--no-ff", "--no-edit", "old")
        self.commit("g", "main", {"config.txt": moved.replace("8000", "9000")
                                  .replace("'info'", "'debug'")})
        self.commit("y", "main", {"config.txt": moved.replace("8000", "9001")})
        git(self.repo, "switch", "-q", "main")

    def commit(self, branch, start, files):
        """Commit `files` ({path: text}) on `branch`, created from `start` unless it is `start`
        (then `branch` must be checked out already, or be the unborn first branch)."""
        if branch != start:
            git(self.repo, "switch", "-q", "-c", branch, start)
        for path, text in files.items():
            write(self.repo, path, text)
            git(self.repo, "add", path)
        git(self.repo, "commit", "-q", "-m", branch)

    def pairmerge(self, args, stdin, extra_env=None):
        """Run git pairmerge in the fixture; return (exit code, stdout, stderr)."""
        return tool("pairmerge", self.repo, args, stdin, extra_env)

    def test_stale_ref_is_stale_and_its_partner_is_fine(self):
        """f is stale: its pairs are `stale` (not `conflict`); e and g land cleanly together.

        SPEC: "--onto BASE" (Stale refs, Output per pair, Exit status).
        """
        # f no longer merges into main: the single-ref check the SPEC points to.
        self.assertEqual(self.pairmerge([], b"main\tf\n")[:2],
                         (1, b"main\tf\tconflict\tconfig.txt\n"))
        code, out, err = self.pairmerge(["--onto", "main"], b"f\tg\ne\tf\ne\tg\n")
        self.assertEqual((code, err), (1, b""))
        self.assertEqual(out, b"f\tg\tstale\tconfig.txt\ne\tf\tstale\tconfig.txt\ne\tg\tclean\t\n")
        # Without f, nothing is found: exit 0.
        self.assertEqual(self.pairmerge(["--onto=main"], b"e\tg\n")[:2], (0, b"e\tg\tclean\t\n"))

    def test_stale_paths_are_the_union_of_both_sides(self):
        """Both refs stale on different files: both paths, sorted; one path listed once.

        SPEC: "--onto BASE" (Output per pair).
        """
        code, out, _ = self.pairmerge(["--onto", "main"], b"k\tf\nf\tf\n")
        self.assertEqual((code, out), (1, b"k\tf\tstale\tconfig.txt\nk\tf\tstale\tnotes.txt\n"
                                           b"f\tf\tstale\tconfig.txt\n"))

    def test_fresh_refs_conflict_only_when_both_land(self):
        """a and b each land cleanly on main; together they conflict on shared.txt.

        SPEC: "--onto BASE" (Output per pair).
        """
        code, out, _ = self.pairmerge(["--onto", "main"], b"a\te\nb\te\na\tb\nb\ta\n")
        # b/a repeats a/b in the other order: computed once, at its first occurrence.
        self.assertEqual((code, out), (1, b"a\te\tclean\t\nb\te\tclean\t\n"
                                           b"a\tb\tconflict\tshared.txt\n"))

    def test_conflict_at_own_merge_base_but_clean_onto_base(self):
        """x (behind main, its change already squashed in) and y (a later edit of that line)
        conflict at their own merge base, and land cleanly one after the other; the stale f
        and g conflict at their own merge base, and onto main are stale, not a conflict.

        SPEC: "--onto BASE" (the question it answers) and "git pairmerge".
        """
        stdin = b"x\ty\nf\tg\n"
        self.assertEqual(self.pairmerge([], stdin)[:2],
                         (1, b"x\ty\tconflict\tconfig.txt\nf\tg\tconflict\tconfig.txt\n"))
        self.assertEqual(self.pairmerge(["--onto", "main"], stdin)[:2],
                         (1, b"x\ty\tclean\t\nf\tg\tstale\tconfig.txt\n"))

    def test_ancestry_edge_cases_are_clean(self):
        """A ancestor of B (either order), B containing A by a merge, A merged into BASE, and A
        paired with itself are all clean.

        SPEC: "--onto BASE" (Edge cases).
        """
        stdin = b"a\ta2\na2\ta\na\tm\nm\ta\nold\ta\nold\tmain\na\ta\n"
        code, out, err = self.pairmerge(["--onto", "main"], stdin)
        self.assertEqual((code, err), (0, b""))
        # "a2\ta" repeats "a\ta2" and "m\ta" repeats "a\tm": each pair is written once.
        self.assertEqual(out, b"a\ta2\tclean\t\na\tm\tclean\t\nold\ta\tclean\t\n"
                              b"old\tmain\tclean\t\na\ta\tclean\t\n")

    def test_directory_file_name_is_deterministic(self):
        """The PATH~<id> name of a directory/file conflict is the same on every run, whatever
        identity and date the caller's environment sets.

        SPEC: "--onto BASE" (Mechanism, Order) and "Determinism".
        """
        runs = []
        for stamp in ("@1000000000 +0100", "@2000000000 -0700"):
            # Caller variables that would change M_df1's id if the landing commit used them.
            env = {"GIT_AUTHOR_NAME": stamp, "GIT_AUTHOR_EMAIL": "a@b", "GIT_AUTHOR_DATE": stamp,
                   "GIT_COMMITTER_NAME": stamp, "GIT_COMMITTER_DATE": stamp, "TZ": "Asia/Tokyo"}
            runs.append(self.pairmerge(["--onto", "main"], b"df1\tdf2\n", env)[:2])
        self.assertEqual(runs[0], runs[1])
        code, out = runs[0]
        self.assertEqual(code, 1)
        # The file d is reported under git's generated name, carrying the landing commit's id.
        self.assertRegex(out, rb"\Adf1\tdf2\tconflict\td~[0-9a-f]{40}\n")

    def test_object_store_unchanged(self):
        """Landing commits and every merge go to the private directory: .git/objects is as before.

        SPEC: "--onto BASE" (Mechanism) and "Merge mechanism" (nothing is written).
        """
        before = object_store(self.repo)
        self.pairmerge(["--onto", "main"], b"a\tb\nf\tg\nx\ty\ndf1\tdf2\n")
        self.assertEqual(object_store(self.repo), before)

    def test_usage_errors(self):
        """An empty or missing BASE is a usage error; an unknown BASE fails before stdin is read.

        SPEC: "--onto BASE", "Options", "Record errors" and "Resolving a ref".
        """
        for args in (["--onto="], ["--onto", ""], ["--onto"]):
            code, out, err = self.pairmerge(args, b"a\tb\n")
            self.assertEqual((code, out), (2, b""), args)
            self.assertRegex(err, rb"\Agit-pairmerge: [^\n]*--onto[^\n]*\n\Z")
        # The record is malformed too, but BASE is resolved first: no "record N: " prefix.
        code, out, err = self.pairmerge(["--onto", "nosuch"], b"a\n")
        self.assertEqual((code, out, err),
                         (2, b"", b"git-pairmerge: unknown ref or not a commit: nosuch\n"))
        # -h is the value here, not the help option: it is an unknown BASE.
        self.assertEqual(self.pairmerge(["--onto", "-h"], b"a\tb\n")[0], 2)
        code, out, _ = self.pairmerge(["-h"], b"")
        self.assertEqual(code, 0)
        self.assertIn(b"--onto BASE", out)

    def test_unrelated_base_names_the_record(self):
        """A ref with no merge base with BASE: exit 2 naming BASE, the ref and the record.

        SPEC: "Shallow or unrelated histories" and "Record errors".
        """
        git(self.repo, "switch", "-q", "--orphan", "orphan")
        write(self.repo, "o.txt", "o\n")
        git(self.repo, "add", "o.txt")
        git(self.repo, "commit", "-q", "-m", "orphan")
        code, out, err = self.pairmerge(["--onto", "main"], b"a\tb\na\torphan\n")
        self.assertEqual(code, 2)
        self.assertEqual(err, b"git-pairmerge: record 2: no merge base for main and orphan\n")

    def test_z_mode(self):
        """-z applies to --onto records as to any other.

        SPEC: "Records" and "--onto BASE".
        """
        code, out, _ = self.pairmerge(["-z", "--onto", "main"], b"f\tg\0a\tb\0")
        self.assertEqual((code, out), (1, b"f\tg\tstale\tconfig.txt\0a\tb\tconflict\tshared.txt\0"))


@unittest.skipUnless(HAS_FLOOR, "git pairmerge needs git 2.43 or later")
class StreamingTest(unittest.TestCase):
    """Many clean pairs whose records together fit in one stdout buffer: without a flush per
    pair, nothing would reach the reader until the run ended.

    SPEC: "git pairmerge" (output timing).
    """

    BRANCHES = 25

    def setUp(self):
        """Build branches s00..s24, each adding its own file, so every pair merges cleanly."""
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        repo = self.repo
        git(repo, "init", "-q", "-b", "main")
        write(repo, "base.txt", "base\n")
        git(repo, "add", "base.txt")
        git(repo, "commit", "-q", "-m", "base")
        self.names = ["s%02d" % i for i in range(self.BRANCHES)]
        for name in self.names:
            # One file per branch: no pair touches a common path, so all pairs are clean.
            git(repo, "switch", "-q", "-c", name, "main")
            write(repo, name + ".txt", name + "\n")
            git(repo, "add", name + ".txt")
            git(repo, "commit", "-q", "-m", name)
        git(repo, "switch", "-q", "main")

    def test_first_pair_reaches_the_reader_long_before_the_run_ends(self):
        """The first record arrives early in the run, not when the run ends.

        Timing, not process state, is the evidence: a process that has written everything can
        still look alive for an instant before it is reaped.
        """
        # 300 pairs of about 18 bytes each: under the 8 KB buffer, so only a flush releases them.
        pairs = [(a, b) for i, a in enumerate(self.names) for b in self.names[i + 1:]]
        stdin = b"".join(b"%s\t%s\n" % (a.encode(), b.encode()) for a, b in pairs)
        proc = subprocess.Popen([sys.executable, "-m", "git_overlap.pairmerge"], cwd=self.repo,
                                env=dict(os.environ, PYTHONPATH=ROOT), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        proc.stdin.write(stdin)
        proc.stdin.close()
        start = time.time()
        first = proc.stdout.readline()
        first_at = time.time() - start
        rest = proc.stdout.read()
        end_at = time.time() - start
        proc.wait(timeout=60)
        self.assertEqual(first, b"s00\ts01\tclean\t\n")
        self.assertEqual(rest.count(b"\n"), len(pairs) - 1)
        # Flushed per pair, the first record comes after one pair's work; buffered, at the end.
        self.assertLess(first_at, end_at / 2, "first record %.2fs, run %.2fs" % (first_at, end_at))


@unittest.skipUnless(HAS_FLOOR, "git pairmerge needs git 2.43 or later")
@unittest.skipIf(os.name == "nt", "signals and blocked pipes are tested on POSIX only")
class BlockedWriterTest(unittest.TestCase):
    """A pair conflicting in many long paths: its output overfills the pipe, so git pairmerge
    blocks writing while its private object directory exists.

    SPEC: "Merge mechanism" (removal on SIGINT, SIGTERM and SIGHUP).
    """

    COUNT = 1500

    def setUp(self):
        """Build branches big1 and big2 that edit the same COUNT files differently."""
        self.repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        repo = self.repo
        git(repo, "init", "-q", "-b", "main")
        # About 190 KB of conflict records, far more than a pipe buffer holds (64 KB on Linux).
        names = ["p/%s%04d" % ("n" * 100, i) for i in range(self.COUNT)]
        for name in names:
            write(repo, name, "base\n")
        git(repo, "add", "p")
        git(repo, "commit", "-q", "-m", "base")
        for branch in ("big1", "big2"):
            git(repo, "switch", "-q", "-c", branch, "main")
            for name in names:
                write(repo, name, branch + "\n")
            git(repo, "commit", "-q", "-am", branch)
        git(repo, "switch", "-q", "main")
        # The private TMPDIR whose contents are checked; restored writable before removal.
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Runs before rmtree (cleanups are LIFO), undoing the chmod 555 of the leftover test.
        self.addCleanup(os.chmod, self.tmp, 0o700)

    def start_blocked(self):
        """Start git pairmerge on big1/big2, never reading stdout; wait for its temp dir."""
        env = dict(os.environ, PYTHONPATH=ROOT, TMPDIR=self.tmp, TEMP=self.tmp, TMP=self.tmp)
        proc = subprocess.Popen([sys.executable, "-m", "git_overlap.pairmerge"], cwd=self.repo,
                                env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE)
        self.addCleanup(proc.stderr.close)
        self.addCleanup(proc.stdout.close)
        proc.stdin.write(b"big1\tbig2\n")
        proc.stdin.close()
        deadline = time.time() + 30
        # Poll: the directory appearing is the only outside sign the merge has begun.
        while not [n for n in os.listdir(self.tmp) if n.startswith("git-pairmerge-")]:
            self.assertLess(time.time(), deadline, "no git-pairmerge-* directory appeared")
            time.sleep(0.05)
        # Let it get past the merge and fill the pipe: it is then blocked writing.
        time.sleep(1.0)
        self.assertIsNone(proc.poll())
        return proc

    def check_signal(self, name):
        """Signal the blocked writer: exit 128 + signum, private TMPDIR left empty."""
        signum = getattr(signal, name)
        proc = self.start_blocked()
        # 128 + signum is the shell convention the SPEC adopts for a signal exit.
        proc.send_signal(signum)
        self.assertEqual(proc.wait(timeout=30), 128 + signum)
        self.assertEqual(proc.stderr.read(), b"")
        self.assertEqual(os.listdir(self.tmp), [])

    def test_sigterm(self):
        """SIGTERM unwinds through the cleanup.

        SPEC: "Merge mechanism".
        """
        self.check_signal("SIGTERM")

    def test_sigint(self):
        """SIGINT unwinds through the cleanup.

        SPEC: "Merge mechanism".
        """
        self.check_signal("SIGINT")

    @unittest.skipUnless(hasattr(signal, "SIGHUP"), "no SIGHUP on this platform")
    def test_sighup(self):
        """SIGHUP unwinds through the cleanup.

        SPEC: "Merge mechanism".
        """
        self.check_signal("SIGHUP")

    @unittest.skipIf(hasattr(os, "geteuid") and os.geteuid() == 0, "root ignores permissions")
    def test_leftover_temp_dir_is_a_warning(self):
        """If the temp dir cannot be removed: one warning line naming it, exit status kept.

        SPEC: "Merge mechanism" (only SIGKILL can leave the directory behind).
        """
        proc = self.start_blocked()
        leftover = os.path.join(self.tmp, os.listdir(self.tmp)[0])
        # The temp dir's contents can still go, but not its own entry in TMPDIR.
        os.chmod(self.tmp, 0o555)
        out = proc.stdout.read()
        self.assertEqual(proc.wait(timeout=30), 1)
        self.assertEqual(out.count(b"\tconflict\t"), self.COUNT)
        self.assertEqual(proc.stderr.read(),
                         b"git-pairmerge: warning: could not remove temporary directory "
                         + os.fsencode(leftover) + b"\n")


@unittest.skipIf(HAS_FLOOR, "only meaningful on git older than 2.43")
class PairmergeFloorTest(unittest.TestCase):
    """On git older than 2.43, git pairmerge refuses with exit 2 naming the floor.

    SPEC: "Merge mechanism" (version floor).
    """

    def test_old_git_is_exit_2_naming_243(self):
        """Exit 2 and a one-line message naming 2.43."""
        repo = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        git(repo, "init", "-q")
        # One commit is enough: the version check runs before any ref is read.
        git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        code, out, err = tool("pairmerge", repo, [], b"HEAD\tHEAD\n")
        self.assertEqual((code, out), (2, b""))
        self.assertIn(b"2.43", err)
        self.assertEqual(err.count(b"\n"), 1)


class GitErrorTest(unittest.TestCase):
    """A git failure with empty stderr still says what happened.

    SPEC: "Errors".
    """

    def test_exit_status_and_signal_are_named(self):
        """Empty stderr gives the exit status, or the signal for a negative status.

        SPEC: "Errors" (one line).
        """
        # Imported directly: an empty git stderr cannot be provoked reliably from outside.
        sys.path.insert(0, ROOT)
        from git_overlap._common import git_error
        self.assertEqual(git_error(b"", 3), "git exited with status 3")
        self.assertEqual(git_error(b"", -9), "git was killed by signal 9")
        self.assertEqual(git_error(b"fatal: x\nmore\n", 128), "fatal: x")


if __name__ == "__main__":
    unittest.main()
