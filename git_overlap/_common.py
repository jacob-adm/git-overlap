# SPDX-License-Identifier: Apache-2.0
"""Shared plumbing for the git-overlap commands: records, arguments, errors and git.

Everything that crosses a process boundary (stdin, stdout, git's output) is bytes. Nothing is
decoded except to build a human-readable error message for stderr, and for --json output.

SPEC: "Common rules (all three commands)".
"""

import errno
import json
import os
import re
import signal
import subprocess
import sys
import threading

from . import __version__

# Exit codes, as grep and diff use them (SPEC "Exit status").
EXIT_NOTHING = 0  # ran, nothing found
EXIT_FOUND = 1  # ran, something found
EXIT_ERROR = 2  # error

# Bytes that cannot appear inside a field of an LF-terminated record (SPEC "Unsafe names").
_UNSAFE_LF = (b"\t", b"\n", b"\r")

# One object id: 40 hex digits (SHA-1) or 64 (SHA-256). \A and \Z, not ^ and $, because $
# also matches before a trailing LF, which would let "oid\n" through as an object id.
OID = re.compile(rb"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")

# Escapes for error messages (SPEC "Errors"); other unprintable bytes become \xHH.
_ESCAPES = {0x09: "\\t", 0x0A: "\\n", 0x0D: "\\r", 0x5C: "\\\\"}


class Fail(Exception):
    """A user-facing error: `run` prints `git-<name>: <message>` and exits 2.

    SPEC: "Errors" and "Exit status".
    """


class PipeClosed(Exception):
    """Raised when a write to stdout finds the reader gone; `run` exits 0 quietly.

    SPEC: "Standard streams" (EPIPE is not an error).
    """


class Interrupted(BaseException):
    """Raised by a signal handler so `finally` blocks run; `run` exits 128 + signum.

    A BaseException, not an Exception, so the catch-all `except Exception` in `run` and any
    `except Fail` on the way up cannot swallow it before cleanup runs.

    Attributes:
        signum: The number of the signal that arrived.

    SPEC: "Merge mechanism" (cleanup on SIGINT, SIGTERM and SIGHUP).
    """

    def __init__(self, signum):
        """Remember which signal arrived.

        Args:
            signum: The signal number passed to the handler.
        """
        BaseException.__init__(self, signum)
        self.signum = signum


def show(data):
    """Escape a ref or path for an error message, so it stays on one line.

    TAB, LF, CR and backslash become backslash escapes; any other byte that is not printable
    ASCII becomes \\xHH. Used for stderr only, never for records.

    Args:
        data: The name, as bytes (from a record or git) or str (from the command line).

    Returns:
        A str of printable ASCII only.

    SPEC: "Errors" (a quoted ref or path is escaped).
    """
    if not isinstance(data, bytes):
        # Command-line text: os.fsencode gives back the bytes the caller typed.
        data = os.fsencode(data)
    out = []
    # bytearray iterates as ints, one per byte, so each byte is judged on its own.
    for byte in bytearray(data):
        if byte in _ESCAPES:
            out.append(_ESCAPES[byte])
        elif 0x20 <= byte < 0x7F:
            out.append(chr(byte))
        else:
            out.append("\\x%02x" % byte)
    return "".join(out)


def parse_args(argv, flags, valued):
    """Split argv into options and positionals without treating refs as options.

    Any argument that is not a documented option, even one starting with "-", is a
    positional: a ref starting with "-" is a ref, never an option. "--" ends option parsing.

    Args:
        argv: The arguments, without the program name.
        flags: Options that take no value, e.g. ("-z", "-h").
        valued: Options that take one value, as "--with REF" or "--with=REF".

    Returns:
        A tuple ({option: True or value}, [positionals]).

    Raises:
        Fail: A valued option is last with no value, and neither -h nor --version was given.

    SPEC: "Options" and "Refs".
    """
    opts = {}
    positionals = []
    missing = None
    i = 0
    # Walk the arguments by index, because a valued option consumes the next one.
    while i < len(argv):
        arg = argv[i]
        if arg == "--":
            # Everything after "--" is positional, whatever it looks like.
            positionals.extend(argv[i + 1:])
            break
        if arg in flags:
            opts[arg] = True
        elif arg in valued:
            # The value is the next argument verbatim, so "--with -x" means ref "-x".
            if i + 1 >= len(argv):
                # Raised after the loop, so a -h or --version anywhere still wins.
                missing = arg
                break
            opts[arg] = argv[i + 1]
            i += 1
        elif "=" in arg and arg.split("=", 1)[0] in valued:
            # The "--with=REF" spelling; split once, because REF itself may hold "=".
            key, value = arg.split("=", 1)
            opts[key] = value
        else:
            positionals.append(arg)
        i += 1
    # -h and --version take precedence over any other argument (SPEC "Standard streams").
    if missing and not (opts.get("-h") or opts.get("--version")):
        raise Fail("option %s needs a value (see -h)" % missing)
    return opts, positionals


def read_records(zero):
    """Read all of stdin and return its records, empty records skipped.

    LF mode splits on LF and removes one trailing CR; -z mode splits on NUL and removes
    nothing. Record numbers count every record, skipped ones included, from 1 (like line
    numbers), so an error message points at the line the caller sees in their file.

    Args:
        zero: True for -z mode (NUL-terminated records), False for LF mode.

    Returns:
        A list of (record number, record bytes) tuples, in input order.

    Raises:
        Fail: File descriptor 0 is not open.

    SPEC: "Records", "Input tolerance", "Unterminated last record", "Standard streams".
    """
    # Python sets sys.stdin to None when file descriptor 0 is not open at all.
    if sys.stdin is None:
        raise Fail("standard input is not open")
    # The binary buffer, so no decoding and no newline translation happen on any platform.
    data = sys.stdin.buffer.read()
    terminator = b"\0" if zero else b"\n"
    parts = data.split(terminator)
    # A final terminator leaves one empty tail, which is not a record. Without a final
    # terminator the last part is the unterminated last record, which is accepted.
    if parts and parts[-1] == b"":
        parts.pop()
    records = []
    for number, record in enumerate(parts, 1):
        # Input tolerance applies to LF mode only (SPEC "Input tolerance").
        if not zero and record.endswith(b"\r"):
            record = record[:-1]
        # Empty records are skipped in both modes.
        if record == b"":
            continue
        records.append((number, record))
    return records


def check_safe(field, zero, what):
    """Fail if `field` cannot be written in an LF record; in -z mode every field is safe.

    Args:
        field: The ref or path, as bytes.
        zero: True in -z mode, where nothing is unsafe.
        what: How to name the field in the message, e.g. "ref" or "path".

    Raises:
        Fail: In LF mode, `field` holds TAB, LF or CR; the message names -z.

    SPEC: "Unsafe names".
    """
    if zero:
        return
    for byte in _UNSAFE_LF:
        if byte in field:
            # Never quote or escape: point the caller at -z instead.
            raise Fail("%s contains TAB, LF or CR and cannot be written as a line; "
                       "use -z: %s" % (what, show(field)))


def write_stdout(data):
    """Write bytes to stdout, or flush it; a reader that went away becomes PipeClosed.

    EPIPE is the closed pipe; Windows reports the same as EINVAL. Only here, on stdout
    writes and flushes, are those errors read as "the reader left". (Not covered by a test:
    EINVAL from a closed pipe happens only on Windows, and provoking EINVAL from another
    call, to show it is not misread, would need a mock, which the test rules forbid.)

    Args:
        data: The bytes to write, or None to flush.

    Raises:
        PipeClosed: The reader closed the pipe.
        OSError: Any other write error, unchanged.

    SPEC: "Standard streams" (EPIPE is a quiet exit 0).
    """
    try:
        if data is None:
            sys.stdout.flush()
        else:
            # The binary buffer: records are bytes and must not be re-encoded.
            sys.stdout.buffer.write(data)
    except OSError as exc:
        # Python 3 raises BrokenPipeError for EPIPE; the errno check also covers EINVAL.
        if isinstance(exc, BrokenPipeError) or exc.errno in (errno.EPIPE, errno.EINVAL):
            raise PipeClosed()
        raise


def write_record(fields, zero):
    """Write one record to stdout, TAB-separated, LF- or NUL-terminated.

    Args:
        fields: The fields, as bytes.
        zero: True to end the record with NUL, False with LF.

    In LF mode on a terminal, each field is shown through `for_terminal` instead, so a name
    cannot drive the terminal; pipes, files and -z always get the raw bytes.

    Raises:
        PipeClosed: The reader closed the pipe.

    SPEC: "Records" and "Terminal output".
    """
    if not zero and _stdout_is_terminal():
        fields = [for_terminal(field) for field in fields]
    write_stdout(b"\t".join(fields) + (b"\0" if zero else b"\n"))


class Records(object):
    """Write records TAB-separated as they come, or keep them for one JSON array (--json).

    JSON escapes TAB, LF and CR, so callers check names with `check_safe(..., zero or as_json)`.
    Bytes that are not UTF-8 are decoded with surrogateescape (\\udc80-\\udcff), so a reader
    can recover every byte. The array is written by `finish`, after the last record.
    """

    def __init__(self, keys, zero, as_json):
        """KEYS name the fields in order; ZERO is -z; AS_JSON is --json."""
        self.keys = keys
        self.zero = zero
        self.as_json = as_json
        self.rows = []

    def write(self, fields):
        """Write one record, or keep it for the array."""
        if self.as_json:
            self.rows.append(dict(zip(self.keys, (field.decode("utf-8", "surrogateescape")
                                                  for field in fields))))
        else:
            write_record(fields, self.zero)

    def finish(self):
        """With --json, write the array (ASCII, one object per record) and a final LF."""
        if self.as_json:
            write_stdout(json.dumps(self.rows, indent=2, sort_keys=True).encode("ascii") + b"\n")


# Asked once per process: whether stdout is a terminal cannot change while the command runs.
_TERMINAL = []


def _stdout_is_terminal():
    """Return True if stdout is a terminal (a person reading), else False."""
    if not _TERMINAL:
        try:
            _TERMINAL.append(bool(sys.stdout is not None and sys.stdout.isatty()))
        except (OSError, ValueError):
            # A closed or odd stdout is not a terminal; the write will report it.
            _TERMINAL.append(False)
    return _TERMINAL[0]


def for_terminal(field):
    """Return FIELD with every byte a terminal could obey shown as a backslash escape.

    Printable UTF-8 text passes through. C0 controls, DEL, C1 controls (U+0080-U+009F) and
    bytes that are not valid UTF-8 become \\xHH, one per byte; a backslash is doubled so an
    escape on screen is never ambiguous.

    Args:
        field: A ref or path, as bytes.

    Returns:
        The display form, as bytes.
    """
    out = []
    # surrogateescape maps each invalid byte to one lone surrogate, U+DC80-U+DCFF.
    for char in field.decode("utf-8", "surrogateescape"):
        code = ord(char)
        if char == "\\":
            out.append("\\\\")
        elif 0xDC80 <= code <= 0xDCFF:
            out.append("\\x%02x" % (code - 0xDC00))
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            # One escape per encoded byte, so the original bytes can be read back off screen.
            out.extend("\\x%02x" % byte for byte in char.encode("utf-8"))
        else:
            out.append(char)
    return "".join(out).encode("utf-8")


# The git processes running now, so that stop_git can end those started by other threads.
_RUNNING = set()
_RUNNING_LOCK = threading.Lock()
_STOPPING = threading.Event()


def _communicate(proc, data):
    """Like subprocess.run on a started `proc`, and known to stop_git while it runs."""
    with proc:
        try:
            with _RUNNING_LOCK:
                _RUNNING.add(proc)
                # Started just as stop_git ran: it did not see this one.
                if _STOPPING.is_set():
                    proc.kill()
            return proc.communicate(data)
        except BaseException:
            # A signal handler raised: end git now, as subprocess.run does.
            proc.kill()
            raise
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(proc)


def stop_git(pool):
    """End the git processes that `pool` runs, and wait until its threads are done.

    Args:
        pool: The ThreadPoolExecutor; it takes no more work afterwards.

    SPEC: "Merge mechanism" (the temporary directory is removed on every exit path).
    """
    with _RUNNING_LOCK:
        _STOPPING.set()
        for proc in _RUNNING:
            proc.kill()
    pool.shutdown(wait=True, cancel_futures=True)
    _STOPPING.clear()


def git(args, extra_env=None, data=None, cwd=None):
    """Run git with list args (never a shell) and LC_ALL=C.

    git may not use any transport: fetching a missing object of a partial clone runs commands
    that the repository's config names, such as remote.NAME.uploadpack.

    Args:
        args: The arguments after "git", as str or bytes. Bytes are converted with
            os.fsdecode, which gives the original bytes back to git on POSIX and UTF-8 on
            Windows.
        extra_env: Environment variables to add, or None.
        data: Bytes fed to git's stdin, or None for an empty stdin.
        cwd: The directory git runs in, or None for ours.

    Returns:
        A tuple (exit code, stdout bytes, stderr bytes).

    Raises:
        Fail: git cannot be run, or (on Windows) an argument is not valid UTF-8.

    SPEC: "Common rules" (no shell, LC_ALL=C, git on PATH) and "Resolving a ref" (Windows).
    """
    env = dict(os.environ)
    env.update(extra_env or {})
    # A fixed locale keeps git's behaviour and messages independent of the user's settings.
    env["LC_ALL"] = "C"
    env["GIT_ALLOW_PROTOCOL"] = "none"
    argv = ["git"]
    for arg in args:
        if isinstance(arg, bytes):
            try:
                arg = os.fsdecode(arg)
            except UnicodeDecodeError:
                # Windows passes arguments as UTF-16, so other bytes cannot reach git there.
                raise Fail("cannot pass a name that is not valid UTF-8 to git on this "
                           "platform: %s" % show(arg))
        argv.append(arg)
    # DEVNULL, not inheritance, so git never reads the records meant for us.
    stdin = subprocess.DEVNULL if data is None else subprocess.PIPE
    try:
        proc = subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, env=env, cwd=cwd)
        out, err = _communicate(proc, data)
    except OSError as exc:
        # git missing from PATH, or not executable.
        raise Fail("cannot run git: %s" % exc)
    return proc.returncode, out, err


def resolve(ref, extra_env=None):
    """Return the commit id that `ref` names.

    Two steps: `rev-parse --verify` must print exactly one object id, which rejects "^a",
    ranges and other non-single revisions, and that id must then peel to a commit.
    --end-of-options makes a ref starting with "-" a ref, never an option.

    Args:
        ref: The ref as the caller wrote it (bytes or str).
        extra_env: Environment variables for git, or None.

    Returns:
        The commit id, as hex bytes.

    Raises:
        Fail: `ref` is unknown or not a commit.

    SPEC: "Resolving a ref" and "Refs".
    """
    error = Fail("unknown ref or not a commit: %s" % show(ref))
    code, out, _ = git(["rev-parse", "--verify", "--quiet", "--end-of-options", ref],
                       extra_env)
    # Strip exactly one LF: anything else left over (a second line) must fail the OID match.
    oid = out[:-1] if out.endswith(b"\n") else out
    if code != 0 or not OID.match(oid):
        raise error
    # Peel the id, not the spelling, so the ref is never parsed a second time.
    code, out, _ = git(["rev-parse", "--verify", "--quiet", oid + b"^{commit}"], extra_env)
    sha = out.strip()
    if code != 0 or not OID.match(sha):
        raise error
    return sha


PARTIAL_CLONE = ('the repository is a partial clone and an object is missing; run '
                 '"git fetch --refetch --no-filter" in it first')


def missing_object(stderr):
    """Whether git failed because it was not allowed to fetch an object."""
    return b"promisor remote" in stderr or (b"transport '" in stderr and b"not allowed" in stderr)


# Names resolve_many may look up: no revision syntax, no space, nothing a line cannot carry.
_PLAIN_NAME = re.compile(rb"\A[0-9A-Za-z_][0-9A-Za-z_./+#=,-]*\Z")
_COMMIT_LINE = re.compile(rb"\A([0-9a-f]{40}|[0-9a-f]{64}) commit\Z")


def resolve_many(refs):
    """Look up many refs with one git process; return {ref: commit id} for the plain ones.

    A shortcut for `resolve`, never a replacement: a ref is left out unless it is a plain name
    that git reports as a commit, and the caller resolves what is left out one at a time. So
    tags, revision expressions and every error still go through `resolve`.

    Args:
        refs: The refs as the caller wrote them, as bytes.

    Returns:
        A dict of the refs that were found, each with its commit id as hex bytes.

    Raises:
        Fail: git cannot be run.

    SPEC: "Resolving a ref".
    """
    names = [ref for ref in refs if _PLAIN_NAME.match(ref) and b".." not in ref]
    if not names:
        return {}
    code, out, _ = git(["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                       data=b"".join(name + b"\n" for name in names))
    lines = out.splitlines()
    # One line per name, in order; anything else is not understood, so nothing is taken from it.
    if code != 0 or len(lines) != len(names):
        return {}
    matches = [(name, _COMMIT_LINE.match(line)) for name, line in zip(names, lines)]
    return {name: match.group(1) for name, match in matches if match}


def git_error(stderr, code):
    """Describe a git failure for an error message: the first line of stderr, escaped.

    With nothing on stderr, the exit status is the only clue; a negative status from
    subprocess means git was killed by that signal number.

    Args:
        stderr: git's stderr, as bytes.
        code: git's exit status, as subprocess reports it.

    Returns:
        A one-line str, safe to put in an error message.

    SPEC: "Errors" (one line, escaped).
    """
    if missing_object(stderr):
        return PARTIAL_CLONE
    lines = stderr.strip().splitlines()
    if lines:
        # Only the first line: the SPEC's error is exactly one line.
        return show(lines[0])
    if code < 0:
        return "git was killed by signal %d" % -code
    return "git exited with status %d" % code


def usage_and_version(opts, name, usage):
    """Handle -h and --version by printing to stdout.

    Args:
        opts: The options from parse_args.
        name: The command name without "git-", e.g. "footprint".
        usage: The usage text, ASCII.

    Returns:
        True if -h or --version was handled and the command should stop, else False.

    SPEC: "Standard streams" and "-h prints usage and exits 0".
    """
    if opts.get("-h"):
        write_stdout((usage + "\n").encode("ascii"))
        return True
    if opts.get("--version"):
        write_stdout(("git-%s %s\n" % (name, __version__)).encode("ascii"))
        return True
    return False


def install_signal_handlers():
    """Turn SIGINT, SIGTERM and SIGHUP into Interrupted, so cleanup in `finally` runs.

    SIGHUP does not exist on Windows. SIGPIPE stays as Python sets it (ignored), so a reader
    closing the pipe arrives as EPIPE, which the SPEC treats as a quiet exit 0.

    SPEC: "Merge mechanism" (the temporary directory is removed on these signals).
    """
    def handler(signum, _frame):
        """Unwind the stack; `run` turns this into exit 128 + signum.

        Args:
            signum: The signal number.
            _frame: The interrupted stack frame (unused).

        Raises:
            Interrupted: Always.
        """
        raise Interrupted(signum)
    # getattr, because a signal missing on this platform is simply not installed.
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, handler)


def ignore_signals():
    """Ignore the signals install_signal_handlers catches, so cleanup is not cut short.

    SPEC: "Merge mechanism" (the temporary directory is removed on every exit path).
    """
    # Same names, same getattr guard as install_signal_handlers (no SIGHUP on Windows).
    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            signal.signal(signum, signal.SIG_IGN)


def write_stderr_line(text):
    """Write `text` and one LF to stderr as bytes, if stderr exists.

    Bytes, because a text-mode stderr on Windows turns LF into CR LF, and the SPEC's error
    is one line ending in LF on every platform.

    Args:
        text: The line, without its LF.

    SPEC: "Errors" (the line ends in LF on every platform).
    """
    # Python sets sys.stderr to None when file descriptor 2 is not open: nothing to say.
    if sys.stderr is None:
        return
    # Flush pending text first, so bytes written to the buffer cannot overtake it.
    sys.stderr.flush()
    stream = getattr(sys.stderr, "buffer", None)
    if stream is None:
        # A replaced stderr without a byte buffer: text is all it takes.
        sys.stderr.write(text + "\n")
        sys.stderr.flush()
        return
    # backslashreplace: a message must never fail to print because of its own encoding.
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
    stream.write((text + "\n").encode(encoding, "backslashreplace"))
    stream.flush()


def _error(name, message):
    """Write `git-<name>: <message>` to stderr as exactly one line, if stderr exists.

    Args:
        name: The command name without "git-".
        message: The message, or an exception whose str() is the message.

    SPEC: "Errors".
    """
    # Belt and braces: messages are built escaped, but never let one span two lines.
    message = str(message).replace("\r", "\\r").replace("\n", "\\n")
    write_stderr_line("git-%s: %s" % (name, message))


def _discard_stdout():
    """Point file descriptor 1 at the null device, so leftover buffered output goes nowhere.

    SPEC: "Standard streams" (a closed pipe ends quietly).
    """
    # dup2 onto the descriptor itself, so Python's own exit-time flush also lands there.
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, sys.stdout.fileno())


def run(name, body):
    """Call body() and exit with its code; map every failure to the SPEC's exit and message.

    Fail -> one stderr line and exit 2. A closed stdout pipe -> quiet exit 0. A signal ->
    exit 128 + signum. Anything else unexpected -> one stderr line and exit 2, never a
    traceback.

    Args:
        name: The command name without "git-", for error messages.
        body: A callable taking no arguments and returning the exit code.

    Raises:
        SystemExit: Always, with the exit code.

    SPEC: "Exit status", "Errors" and "Standard streams".
    """
    # Python sets sys.stdout to None when file descriptor 1 is not open at all.
    if sys.stdout is None:
        _error(name, "standard output is not open")
        sys.exit(EXIT_ERROR)
    try:
        code = body()
        # Flush inside the try, so a pipe closed during the final flush is caught here.
        write_stdout(None)
    except Fail as exc:
        _error(name, exc)
        code = EXIT_ERROR
    except Interrupted as exc:
        # Drop unwritten output: the exit-time flush must not block on a reader that stalls.
        _discard_stdout()
        code = 128 + exc.signum
    except KeyboardInterrupt:
        # SIGINT where no handler was installed: same exit status as a handled one.
        code = 128 + 2
    except PipeClosed:
        # Python's exit-time flush would hit the closed pipe again; send it nowhere instead.
        _discard_stdout()
        code = EXIT_NOTHING
    except Exception as exc:  # noqa: BLE001 - the SPEC forbids tracebacks
        _error(name, "internal error: %s" % exc)
        code = EXIT_ERROR
    sys.exit(code)
