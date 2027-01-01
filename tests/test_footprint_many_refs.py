# SPDX-License-Identifier: Apache-2.0
"""git footprint with many refs: one lookup for all names, a few comparisons at a time.

The process counts come from git's own trace (GIT_TRACE2_EVENT), not from a stand-in for git.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import unittest

from fixtures import PACKAGE_ROOT, Repo, Sandbox
from git_overlap.footprint import WORKERS

# More than twice WORKERS, so the queue of waiting comparisons fills and drains.
REFS = 40


class ManyRefsTest(unittest.TestCase):
    """A repository with REFS branches, each changing one file of its own."""

    def setUp(self):
        """Build the repository."""
        self.sandbox = Sandbox()
        self.addCleanup(self.sandbox.cleanup)
        self.repo = Repo(self.sandbox)
        self.base = self.repo.commit(None, {"a.txt": b"a\n"}, ref="refs/heads/main")
        self.names = ["b%02d" % i for i in range(REFS)]
        for name in self.names:
            self.repo.commit(self.base, {name + ".txt": b"x\n"}, ref="refs/heads/" + name)

    def footprint(self, refs, **env):
        """Run git footprint main on `refs` (str)."""
        data = "".join(ref + "\n" for ref in refs).encode()
        return self.repo.run("footprint", ["main"], stdin=data, env_extra=env)

    def traced(self, refs):
        """Return ([command of each git process], most git processes alive at once)."""
        # git writes one file per process when the trace target is a directory.
        trace = self.sandbox.mkdir("trace")
        self.assertEqual(self.footprint(refs, GIT_TRACE2_EVENT=trace).returncode, 0)
        commands, edges = [], []
        for entry in os.listdir(trace):
            with open(os.path.join(trace, entry), encoding="utf-8") as handle:
                events = [json.loads(line) for line in handle]
            commands += [e["name"] for e in events if e["event"] == "cmd_name"]
            # Alive from its first event to its last.
            edges += [(events[0]["time"], 1), (events[-1]["time"], -1)]
        # Ends sort before starts at the same instant, so touching processes do not overlap.
        alive = most = 0
        for _, step in sorted(edges):
            alive += step
            most = max(most, alive)
        return commands, most

    def test_records_come_in_input_order(self):
        """Whichever comparison finishes first, output follows the input."""
        # Reversed, so the order cannot come from sorting.
        refs = self.names[::-1]
        proc = self.footprint(refs)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.decode().splitlines(),
                         ["%s\tA\t%s.txt" % (ref, ref) for ref in refs])

    def test_names_are_looked_up_by_one_process(self):
        """BASE costs two rev-parse, all the branches together one cat-file."""
        commands, _ = self.traced(self.names)
        self.assertEqual(commands.count("cat-file"), 1)
        self.assertEqual(commands.count("rev-parse"), 2)
        # Then one merge-base and one diff for each branch, and nothing else.
        self.assertEqual(len(commands), 3 + 2 * REFS)

    def test_processes_at_once_are_limited(self):
        """Never more than WORKERS git processes alive, and more than one (it is not serial)."""
        _, most = self.traced(self.names)
        self.assertLessEqual(most, WORKERS)
        self.assertGreater(most, 1)

    def test_failure_after_good_refs(self):
        """A ref that fails late leaves the records before it, none after, and its number."""
        # A root commit shares no history with main, which only merge-base finds out.
        self.repo.commit(None, {"z.txt": b"z\n"}, ref="refs/heads/alone")
        refs = self.names[:20] + ["alone"] + self.names[20:]
        proc = self.footprint(refs)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(proc.stderr, b"git-footprint: record 21: no merge base between main "
                                      b"and alone\n")
        self.assertEqual(proc.stdout.decode().splitlines(),
                         ["%s\tA\t%s.txt" % (ref, ref) for ref in refs[:20]])

    def test_first_bad_name_is_the_one_reported(self):
        """Names looked up together still fail in input order, before any record is written."""
        proc = self.footprint(["b00", "nope-1", "b01", "nope-2"])
        self.assertEqual((proc.returncode, proc.stdout), (2, b""))
        self.assertEqual(proc.stderr, b"git-footprint: record 2: unknown ref or not a commit: "
                                      b"nope-1\n")

    def test_every_spelling_still_resolves_as_rev_parse_does(self):
        """Tags, ids, and names the shortcut leaves alone give the files of the same commit."""
        # b04 is both a branch and a tag; git prefers the tag, and so must the shortcut.
        sha = self.repo.rev("b03")
        self.repo.git("tag", "-a", "-m", "t", "annotated", "b03")
        self.repo.git("update-ref", "refs/heads/-dash", "b03")
        self.repo.git("update-ref", "refs/tags/b04", "b03")
        for ref in ("b03", "refs/heads/b03", "annotated", sha, sha.upper(), sha[:12], "-dash",
                    "b04", "b03~0", "b03^{commit}"):
            with self.subTest(ref=ref):
                proc = self.footprint([ref])
                self.assertEqual(proc.stdout.decode(), "%s\tA\tb03.txt\n" % ref, proc.stderr)
        # Not one commit: refused, whichever path they take.
        for ref in ("^b03", "b03..b04", "b03:b03.txt", "b03 ", "main:"):
            with self.subTest(ref=ref):
                proc = self.footprint([ref])
                self.assertEqual((proc.returncode, proc.stdout), (2, b""))

    @unittest.skipIf(os.name == "nt", "needs a shell script as git, and POSIX signals")
    def test_a_signal_does_not_wait_for_running_comparisons(self):
        """SIGTERM ends the git processes that run, and none starts afterwards."""
        # A git that never finishes a merge-base, and leaves a file for each one it starts.
        bin_dir, marks = self.sandbox.mkdir("bin"), self.sandbox.mkdir("marks")
        script = os.path.join(bin_dir, "git")
        with open(script, "w", encoding="utf-8") as handle:
            handle.write('#!/bin/sh\nif [ "$1" = merge-base ]; then : > "%s/$$"; '
                         'exec sleep 60; fi\nexec "%s" "$@"\n' % (marks, shutil.which("git")))
        os.chmod(script, 0o755)
        env = dict(os.environ, PYTHONPATH=PACKAGE_ROOT,
                   PATH=bin_dir + os.pathsep + os.environ["PATH"])
        proc = subprocess.Popen([sys.executable, "-m", "git_overlap.footprint", "main"],
                                cwd=self.repo.path, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.stderr.close)
        proc.stdin.write("".join(name + "\n" for name in self.names).encode())
        proc.stdin.close()
        deadline = time.time() + 30
        # Every worker is inside a merge-base before the signal arrives.
        while len(os.listdir(marks)) < WORKERS:
            self.assertLess(time.time(), deadline, "the comparisons did not start")
            time.sleep(0.05)
        proc.send_signal(signal.SIGTERM)
        # Far below the 60 seconds each merge-base would take.
        self.assertEqual(proc.wait(timeout=20), 128 + signal.SIGTERM)
        self.assertEqual(proc.stderr.read(), b"")
        self.assertEqual(len(os.listdir(marks)), WORKERS)


if __name__ == "__main__":
    unittest.main()
