# Commands

git-overlap installs exactly three commands. They read records on standard input and write
records on standard output, so they combine with each other and with `sort`, `uniq`, `awk` and
`wc`:

- `git footprint BASE`: the files each ref changes.
- `git overlap`: pairs of refs that change the same file.
- `git pairmerge`: whether each pair of refs merges cleanly or conflicts, and on which files,
  computed in memory without writing to the repository.

Every [recipe](recipes.md) is a documented shell pipeline that combines them with standard Unix
tools; it is not a separate program. Merging a batch of pull requests and running their tests is
the job of [pr-merge-audit](https://github.com/jacob-adm/pr-merge-audit), a separate project.
Merge drivers that git can run during `git pairmerge`, such as Mergiraf, are third-party tools:
they are not part of git-overlap and are installed and configured separately.
[SPEC.md](../SPEC.md) is the full reference.

## When to use it

- Before merging a batch of branches: which pairs conflict, and on which files.
- Before an agent starts work on, or pushes, a branch: does it share a file with any other open
  branch (`git overlap --with`).
- To decide which files need a merge driver, a `merge=union` attribute or a different layout:
  rank the files that conflict most, and see what a driver would leave.
- To measure p for the branches of a repository.

It does not show whether merged code builds or passes its tests. A pair that merges cleanly
can still break; see [Using it with other tools](other-tools.md).

## Example repository

Every example in these pages runs in one repository, which the test suite builds: a `main`
branch and seven branches, `agent/a` to `agent/g`. All but `agent/g` are cut from the first
commit of `main`; `main` then changes `src/config.py`, and `agent/g` is cut from that later
commit. The shared files are one of each
typed-path kind: `tools/registry.py` is a set (one entry per line, order irrelevant),
`CHANGELOG.md` a log, `openapi.json` derived (generated) and `migrations/` a sequence (numbered
files).

| Branch | Changes |
| :--- | :--- |
| `agent/a` | registry, changelog, `openapi.json`, `src/app.py`; adds `src/fetch.py` |
| `agent/b` | registry, changelog, `openapi.json`, `src/app.py`; adds `src/lint.py` |
| `agent/c` | registry, changelog; adds `migrations/0002_users.sql` |
| `agent/d` | changelog, `openapi.json`; adds `migrations/0002_orders.sql` |
| `agent/e` | adds `docs/guide.md` only |
| `agent/f` | the `DEBUG` line of `src/config.py`, which `main` later changes too: stale |
| `agent/g` | the `LOG` line of `src/config.py` |

Among `agent/a` to `agent/d`, branches that share a file edit the same lines of it. One more branch, `odd`, outside
`refs/heads/agent/`, adds a file whose name contains a TAB; it is used only in the `-z` example.
Beside the repository, `../snapshots/2026-11-13.bundle` is a snapshot bundle in pr-merge-audit's
layout, used only in [Using it with other tools](other-tools.md).

## Records

Records are one per line, fields separated by one TAB. With `-z`, every command reads and writes
records ending in NUL instead of LF; use it when a path may contain TAB, LF or CR. In LF mode
such a name is an error (exit 2) whose message names `-z`; records sent to a pipe or file are
never quoted or escaped. When stdout is a terminal, LF-mode output is shown for a person instead:
control bytes and invalid UTF-8 appear as `\xHH` and a backslash as `\\`, so a file name cannot
recolour or retitle the terminal. Refs are printed exactly as given on input. Paths are relative to the repository root,
whatever directory the command runs in. The same repository and input give byte-identical
output, whatever the locale or time zone.

## git footprint BASE

Synopsis: `git footprint [-z] [--json] BASE`.

Reads one ref per record. For each ref, writes `ref TAB status TAB path` for every file the ref
changes compared with its merge base with BASE: the files a pull request's "files changed" shows.
Status is git's letter: `A`, `M`, `D` or `T`.

```sh
printf '%s\n' agent/c agent/d | git footprint main
```

```text
agent/c	M	CHANGELOG.md
agent/c	A	migrations/0002_users.sql
agent/c	M	tools/registry.py
agent/d	M	CHANGELOG.md
agent/d	A	migrations/0002_orders.sql
agent/d	M	openapi.json
```

- Paths are sorted bytewise within a ref; refs keep input order. A repeated ref is listed once.
- A submodule pointer change counts as a change.
- Does not detect renames: a rename is a `D` of the old path and an `A` of the new one.
- Does not compare with the tip of BASE: changes made on BASE after the branch point are not in
  the footprint.
- Does not read the worktree or the index: only committed refs.
- Writes nothing for a ref with no changes, and exits 0 on success; a footprint is not a finding.
- Runs no external diff or textconv command, whatever git config says.

## git overlap [--with REF]

Synopsis: `git overlap [-z] [--json | --audit-json] [--with REF]`.

Reads footprint records and writes `refA TAB refB TAB path` for every path that two refs both
change, with refA before refB bytewise, sorted by refA, refB, path.

```sh
printf '%s\n' agent/c agent/d | git footprint main | git overlap
```

```text
agent/c	agent/d	CHANGELOG.md
```

`--with REF` keeps only the pairs that include REF, spelled as it appears in the input. It is
the check for one branch against all others:

```sh
git for-each-ref --format='%(refname:short)' refs/heads/agent/ |
  git footprint main | git overlap --with agent/d
```

```text
agent/a	agent/d	CHANGELOG.md
agent/a	agent/d	openapi.json
agent/b	agent/d	CHANGELOG.md
agent/b	agent/d	openapi.json
agent/c	agent/d	CHANGELOG.md
```

- Exits 1 if it writes any pair, 0 if none.
- Ignores the status field. Needs no repository and runs no git, so it also works on saved
  footprint files.
- Does not look at file contents: two refs that change different lines of one file overlap.
- Compares paths exactly and case-sensitively; see
  [Limitations](limitations-and-security.md#limitations).

## git pairmerge [--attributes FILE] [--onto BASE]

Synopsis: `git pairmerge [-z] [--json | --audit-json] [--attributes FILE] [--onto BASE]`.

Reads records whose first two fields are refs (further fields are ignored, so `git overlap`
output pipes straight in) and merges each pair with each other, at the pair's own merge base,
with `git merge-tree --write-tree`. For a clean pair it writes `refA TAB refB TAB clean TAB`
(the fourth field is empty); for a conflicting pair, one `refA TAB refB TAB conflict TAB path`
per conflicted path, paths sorted bytewise. Pairs keep input order; a pair repeated in either
order is merged once.

```sh
printf 'agent/a\tagent/b\n' | git pairmerge
```

```text
agent/a	agent/b	conflict	CHANGELOG.md
agent/a	agent/b	conflict	openapi.json
agent/a	agent/b	conflict	src/app.py
agent/a	agent/b	conflict	tools/registry.py
```

Without `--onto` there is no BASE. To ask whether a branch still merges into `main`, pair it
with `main` (here `cut` drops the empty fourth field of the clean records):

```sh
printf '%s\t%s\n' main agent/a main agent/e | git pairmerge | cut -f1-3
```

```text
main	agent/a	clean
main	agent/e	clean
```

`--onto BASE` asks a different question: would the two refs conflict if both landed on BASE,
the first field first, then the second? Each ref is first merged into BASE on its own. A ref
that conflicts with BASE is stale, and a pair that includes a stale ref is written as one
`refA TAB refB TAB stale TAB path` per path on which the stale ref (or both) conflicts with
BASE. Any other pair is merged as the first landing would leave it and written as `clean` or
`conflict` records, as without `--onto`. At its own merge base, the pair `agent/f` and
`agent/g` conflicts, because `agent/g` carries the change to `main` that `agent/f` conflicts
with; onto `main` it is stale instead:

```sh
printf 'agent/f\tagent/g\n' | git pairmerge
printf '%s\t%s\n' agent/f agent/g agent/c agent/d | git pairmerge --onto main
```

```text
agent/f	agent/g	conflict	src/config.py
agent/f	agent/g	stale	src/config.py
agent/c	agent/d	conflict	CHANGELOG.md
```

A stale record does not say which ref is stale; pairing each ref with BASE, as above, does.
The landing of the first ref is computed in memory as a merge commit with a fixed author,
committer and date, so its id, and with it any `PATH~<id>` name in the output, is the same on
every run. Each ref is merged into BASE once per run, however many pairs it is in.

`--attributes FILE` merges as if FILE were the repository's root `.gitattributes`, without
committing it or changing any file. FILE replaces the committed `.gitattributes` files; it is
not combined with them. To start from the committed ones, run
`git show main:.gitattributes > FILE` and edit FILE. Here `merge=union` on the log and the set
leaves two of the four conflicts:

```sh
attrs=$(mktemp)
printf '%s\n' 'CHANGELOG.md merge=union' 'tools/registry.py merge=union' > "$attrs"
printf 'agent/a\tagent/b\n' | git pairmerge --attributes "$attrs"
rm -f "$attrs"
```

```text
agent/a	agent/b	conflict	openapi.json
agent/a	agent/b	conflict	src/app.py
```

- Exits 1 if any pair conflicts or, with `--onto`, is stale; 0 if none.
- Does not change BASE or any other branch (with `--onto`, the landing exists only in memory),
  and does not merge three or more refs together.
- Does not write to the repository: refs, index, worktree and object store are unchanged. See
  [Security](limitations-and-security.md#security).
- Without `--attributes`, ignores the `.gitattributes` files committed in the repository: the
  merge is git's plain line merge. `$GIT_DIR/info/attributes`, `core.attributesFile` and merge
  drivers defined in git config still apply, so a syntax-aware merge driver (a third-party tool
  such as Mergiraf) can be evaluated by configuring it in git config and naming it in FILE.
- Pins `merge.renames=true`, `merge.directoryRenames=conflict`, `merge.renameLimit=7000`,
  `merge.renormalize=false` and `merge.default=text` (git's documented defaults), so user
  configuration cannot change a verdict.
- Decides clean or conflict by git's exit status and never parses git's messages. A conflict for
  which git lists no path is written with an empty path field.

## worktree:PATH refs

A ref read from a record may be written `worktree:PATH`, where PATH is the top directory of a
worktree of this repository. It stands for the files in that worktree as they are now: changed
and deleted tracked files and untracked files that are not ignored, whether committed or not. A
worktree with nothing uncommitted stands for its HEAD commit.

`git footprint` then lists what the worktree changes, uncommitted work included, and
`git pairmerge` merges it against another worktree or branch. `git overlap` passes the ref
through like any other. So the usual pipeline, fed one `worktree:PATH` per worktree, shows where
work in progress collides before anything is committed. `git worktree list --porcelain` prints
the paths; each `worktree PATH` line becomes a `worktree:PATH` record.

Nothing in the repository changes. The snapshot is built in a private temporary object
directory, with a private copy of the worktree's index, and removed before the command exits.
BASE and `--onto BASE` take ordinary refs only.

A path that is not the top directory of a worktree of this repository is an error (exit 2), as
is a worktree with no commit checked out. `git add` runs to build the snapshot, so configured
clean filters and line-ending settings apply as they would for a commit.

## -z

In LF mode, a path containing a TAB stops the command:

```sh
echo odd | git footprint main 2>&1; echo "exit $?"
```

```text
git-footprint: record 1: path contains TAB, LF or CR and cannot be written as a line; use -z: notes\tdraft.txt
exit 2
```

With `-z` the record is written. In a `-z` record the path is everything after the second TAB,
so it may hold a TAB itself. Below, `tr` turns the NUL into a line end and `sed -n l` shows each
TAB as `\t` and the line end as `$`:

```sh
printf 'odd\0' | git footprint -z main | tr '\0' '\n' | sed -n l
```

```text
odd\tA\tnotes\tdraft.txt$
```

## JSON output

`--json` writes the same records, in the same order, as one JSON array of objects instead of
TAB-separated records. It changes the output only: the input is still records, so put it on the
last command of a pipeline.

| Command | Keys |
| --- | --- |
| `git footprint` | `ref`, `status`, `path` |
| `git overlap` | `ref_a`, `ref_b`, `path` |
| `git pairmerge` | `ref_a`, `ref_b`, `result` (`clean`, `conflict` or `stale`), `path` (empty for `clean`) |

The path with a TAB from the `-z` section above, which LF mode refuses, is written as JSON:

```sh
echo odd | git footprint --json main
```

```text
[
  {
    "path": "notes\tdraft.txt",
    "ref": "odd",
    "status": "A"
  }
]
```

- Nothing found is `[]`. The exit status is the same as without `--json`.
- The output is ASCII: control characters and characters outside ASCII are escaped, so it is
  safe on a terminal. JSON escapes TAB, LF and CR, so a path that LF mode refuses is written.
- A ref or path that is not valid UTF-8 keeps every byte: each byte that is not part of valid
  UTF-8 is written as `\udc80` to `\udcff` (Python's `surrogateescape`). In Python,
  `path.encode("utf-8", "surrogateescape")` gives back the original bytes.
- The array is written after the last record. `git pairmerge --json` therefore shows no
  progress, and a run that is stopped writes nothing. On exit 2 nothing is written; see
  [Audit result output](#audit-result-output) for the one output that is written on an error.

## Audit result output

`git overlap --audit-json` and `git pairmerge --audit-json` write one JSON object in the audit
result format (`audit-result/1`), for a CI job or an agent that runs several audit tools and
reads their results the same way. Each record becomes a finding with what a reader needs to act
on it: a rule id, a severity, one sentence and the evidence to check it. `git footprint` has no
such output: its records are the input to the other two, not findings. In a repository directory
named `demo` where `b1` and `b2` change the same line of `a.txt` and `b3` adds `c.txt`
(`printf 'b1\tb2\nb1\tb3\n' | git pairmerge --audit-json`):

```
{
  "errors": [],
  "exit": 1,
  "findings": [
    {
      "evidence": {
        "path": "a.txt",
        "ref": "b1"
      },
      "message": "b1 and b2 conflict in a.txt",
      "record": {
        "paths": [
          "a.txt"
        ],
        "ref_a": "b1",
        "ref_b": "b2",
        "result": "conflict"
      },
      "rule": "git-overlap.pairmerge.conflict",
      "severity": "high"
    },
    {
      "evidence": {
        "ref": "b1"
      },
      "message": "b1 and b3 merge cleanly",
      "record": {
        "path": "",
        "ref_a": "b1",
        "ref_b": "b3",
        "result": "clean"
      },
      "rule": "git-overlap.pairmerge.clean",
      "severity": "info"
    }
  ],
  "format": "audit-result/1",
  "target": {
    "kind": "repository",
    "name": "demo"
  },
  "tool": {
    "name": "git-overlap",
    "version": "0.7.0"
  }
}
```

| Key | Value |
| --- | --- |
| `format` | `audit-result/1`. |
| `tool` | `git-overlap` and its version. |
| `target` | `kind` `repository`; `name`, the name of the current directory (`git overlap` needs no repository); `ref`, REF of `--with`; `base`, BASE of `--onto`. |
| `exit` | The exit status of the run, 0, 1 or 2. |
| `findings` | One object per record, in the order of `--json`; for `git pairmerge`, one per conflicting or stale pair, however many paths it has. |
| `errors` | One object per error, with the `message` also written to standard error. |

Each finding has:

| Record | `rule` | `severity` | `message` |
| --- | --- | --- | --- |
| `git overlap` pair | `git-overlap.overlap` | `low` | `refA and refB both change PATH` |
| `conflict` | `git-overlap.pairmerge.conflict` | `high` | `refA and refB conflict in PATH`, or with several paths `in N paths: P1, P2, P3 and M more`; with `--onto`, `when both land on BASE, refA first` |
| `stale` | `git-overlap.pairmerge.stale` | `high` | `refA or refB no longer merges into BASE: conflict in PATH`, or `in N paths: ...` as above |
| `clean` | `git-overlap.pairmerge.clean` | `info` | `refA and refB merge cleanly`, with the same `--onto` words |

The severity is fixed by the record, never by the files: two refs that change one file may still
merge, while a conflict or a stale ref stops a merge. A `clean` record is `info`, so the exit
status is the same as with the other outputs. `evidence` holds `path` (none for `clean`) and
`ref`: REF of `--with` for `git overlap` when given, else refA; for a pair with several paths,
`path` is the first. `record` is the `--json` record, unchanged, except for a conflicting or
stale pair: the records of one pair (one per path) become one record with `ref_a`, `ref_b`,
`result` and `paths`, the paths in `--json` order. On a busy repository this keeps one finding
per pair that clashes, where one per path made hundreds. The default and `--json` outputs keep
one record per path.

The object is written once the run ends, also on an error, so a reader always gets one object.
On an error (a malformed record, an unknown ref, a usage error such as `--json` with
`--audit-json`), `findings` is empty, `errors` holds the message and the exit status is 2. `-h`
and `--version` print what they always print.

## Exit status

Like `grep` and `diff`:

| Status | `git footprint` | `git overlap` | `git pairmerge` |
| :--- | :--- | :--- | :--- |
| 0 | success | no pair shares a path | every pair merges cleanly |
| 1 | not used | at least one pair written | at least one pair conflicts or is stale |
| 2 | error | error | error |

An error is one line on standard error, `git-<name>: <message>`, never a traceback. A message
about an input record starts with `record N: `. On exit 2, standard output may hold records
written before the error.

```sh
printf 'agent/a\tagent/e\n' | git pairmerge > /dev/null; echo "clean pair: $?"
printf 'agent/a\tagent/b\n' | git pairmerge > /dev/null; echo "conflicting pair: $?"
printf 'agent/a\tnosuch\n' | git pairmerge 2>&1; echo "unknown ref: $?"
```

```text
clean pair: 0
conflicting pair: 1
git-pairmerge: record 1: unknown ref or not a commit: nosuch
unknown ref: 2
```

`-h` and `--version` exit 0. A reader that closes the pipe early (`| head`) ends the command
quietly with exit 0. `git pairmerge` exits 128 plus the signal number on SIGINT, SIGTERM or
SIGHUP, after removing its temporary directory.

In scripts, exit 1 is a result, not a failure. Under `set -e`, capture it:

```sh
set -e
status=0
printf 'agent/c\tagent/d\n' | git pairmerge > /dev/null || status=$?
case $status in
  0) echo "merges cleanly" ;;
  1) echo "conflicts" ;;
  *) echo "error" >&2; exit 2 ;;
esac
```

```text
conflicts
```

The status of a pipeline is that of its last command. If an earlier stage fails, the next stage
reads partial input and may still exit 0. To catch that, run the stages one at a time into files
and check each status, or treat any output on standard error as a failure. The Pre-work check
recipe below uses the status of `git overlap --with` in a loop.
