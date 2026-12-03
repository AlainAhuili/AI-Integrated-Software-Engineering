"""Classifies shell commands before the agent may run them.

Every command proposed by the model gets one of three verdicts:

* ``SAFE``     - read-only; runs without asking.
* ``CONFIRM``  - may change the system; the user must approve it.
* ``BLOCKED``  - destructive beyond recovery; never runs.

The classifier is deliberately conservative: anything it does not
positively recognise as read-only needs confirmation.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass

SAFE = "safe"
CONFIRM = "confirm"
BLOCKED = "blocked"


@dataclass(frozen=True)
class Verdict:
    level: str
    reason: str


# Commands that only read state. Some have argument checks below.
READ_ONLY_COMMANDS = {
    "arch", "basename", "cat", "cd", "column", "comm", "cut", "date", "df", "diff",
    "dirname", "dmesg", "du", "echo", "env", "file", "find", "free", "getent",
    "grep", "egrep", "fgrep", "groups", "head", "hostnamectl", "id",
    "ip", "journalctl", "last", "less", "ls", "lsblk", "lscpu", "lsmod",
    "lsof", "lspci", "lsusb", "md5sum", "more", "nl", "nproc", "od", "printenv", "printf",
    "ps", "pwd", "readlink", "realpath", "rev", "rg", "seq", "sha1sum", "sha256sum",
    "sort", "ss", "stat", "strings", "tac", "systemctl", "tail", "tr", "tree", "true", "type",
    "uname", "uniq", "uptime", "w", "wc", "which", "who", "whoami", "git",
    "apt", "dpkg", "rpm", "pip", "pip3", "python3", "node", "npm", "docker",
}

# For multi-purpose tools, only these subcommands/flags count as read-only.
READ_ONLY_SUBCOMMANDS = {
    "git": {"status", "log", "diff", "show", "branch", "remote", "rev-parse", "ls-files", "blame"},
    "systemctl": {"status", "is-active", "is-enabled", "is-failed", "list-units", "list-unit-files", "show", "cat"},
    "apt": {"list", "show", "search", "policy"},
    "dpkg": {"-l", "-L", "-s", "--list", "--listfiles", "--status", "-S", "--search"},
    "rpm": {"-q", "-qa", "-qi", "-ql", "-qf"},
    "pip": {"list", "show", "freeze", "--version"},
    "pip3": {"list", "show", "freeze", "--version"},
    "python3": {"--version", "-V"},
    "node": {"--version", "-v"},
    "npm": {"ls", "list", "--version", "-v", "view", "outdated"},
    "docker": {"ps", "images", "info", "version", "inspect", "logs", "stats"},
    "ip": {"a", "addr", "address", "r", "route", "link", "l", "-br", "-c", "-4", "-6", "neigh"},
}

# Flags that turn an otherwise read-only command into a writing one.
FORBIDDEN_FLAGS = {
    "find": {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fls"},
    "sort": {"-o", "--output"},
    "tree": {"-o"},
    "rg": {"--pre"},
    "date": {"-s", "--set"},
    "ss": {"-K", "--kill"},
    "git": {"-d", "-D", "--delete", "-m", "-M", "--move", "-c", "--copy", "--output", "--set-upstream-to",
            "-u", "--unset-upstream", "--edit-description", "add", "remove", "rm", "rename", "set-url",
            "set-head", "set-branches", "prune", "update"},
    "ip": {"add", "del", "delete", "set", "change", "replace", "flush", "append", "save", "restore"},
    "journalctl": {"--vacuum-size", "--vacuum-time", "--vacuum-files", "--rotate", "--flush"},
    "dmesg": {"-c", "-C", "--clear", "--read-clear"},
    "hostnamectl": {"set-hostname", "hostname", "set-icon-name", "set-chassis"},
}

# Catastrophic patterns: never executed, even with approval.
BLOCKED_PATTERNS = [
    (re.compile(r"\brm\s+(-[a-zA-Z]*\s+)*(-[a-zA-Z]*[rR][a-zA-Z]*\s+)(-[a-zA-Z]*\s+)*(/|/\*|~|~/|\$HOME)(\s|$)"),
     "recursive delete of the root or home directory"),
    (re.compile(r"\brm\s+.*--no-preserve-root"), "rm with --no-preserve-root"),
    (re.compile(r"\bmkfs(\.\w+)?\b"), "formatting a filesystem"),
    (re.compile(r"\bdd\b.*\bof=/dev/(sd|nvme|hd|vd|mmcblk|disk)"), "writing raw data to a disk device"),
    (re.compile(r">\s*/dev/(sd|nvme|hd|vd|mmcblk)"), "overwriting a disk device"),
    (re.compile(r":\s*\(\s*\)\s*\{.*:\s*\|\s*:.*\}"), "fork bomb"),
    (re.compile(r"\bchmod\s+(-[a-zA-Z]*R[a-zA-Z]*\s+)\S*\s+/(\s|$)"), "recursive permission change on /"),
    (re.compile(r"\bchown\s+(-[a-zA-Z]*R[a-zA-Z]*\s+)\S*\s+/(\s|$)"), "recursive ownership change on /"),
    (re.compile(r"\b(wipefs|shred)\b.*\s/dev/"), "wiping a disk device"),
]

_SEPARATORS = {"|", "||", "&&", ";", "&", ";;", "|&"}
_SAFE_REDIRECTS = re.compile(r"^\d?>&\d$|^\d?>/dev/null$")


def _tokenize(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _split_segments(tokens: list[str]) -> list[list[str]]:
    segments, current = [], []
    for tok in tokens:
        if tok in _SEPARATORS:
            if current:
                segments.append(current)
            current = []
        else:
            current.append(tok)
    if current:
        segments.append(current)
    return segments


def _strip_assignments(segment: list[str]) -> list[str]:
    i = 0
    while i < len(segment) and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", segment[i]):
        i += 1
    return segment[i:]


def _segment_is_read_only(segment: list[str]) -> tuple[bool, str]:
    segment = _strip_assignments(segment)
    if not segment:
        return True, ""
    name = segment[0].rsplit("/", 1)[-1]
    args = segment[1:]

    if name not in READ_ONLY_COMMANDS:
        return False, f"'{name}' may change the system"

    if name == "env":
        # `env [-i] [VAR=value ...] [command ...]` runs the command, so classify that instead.
        rest = [a for a in args if not a.startswith("-")]
        rest = _strip_assignments(rest)
        return _segment_is_read_only(rest) if rest else (True, "")

    allowed = READ_ONLY_SUBCOMMANDS.get(name)
    if allowed is not None:
        first = next((a for a in args if a not in ("--no-pager", "-C") and not a.startswith("--no-")), None)
        if first is None:
            # Bare `git`, `docker` etc. just print help; `systemctl` alone lists units.
            if name in ("git", "docker", "pip", "pip3", "npm", "apt"):
                return True, ""
            if name in ("python3", "node"):
                return False, f"'{name}' without arguments starts an interactive interpreter"
            return True, ""
        if first not in allowed:
            return False, f"'{name} {first}' may change the system"

    forbidden = FORBIDDEN_FLAGS.get(name, set())
    for arg in args:
        flag = arg.split("=", 1)[0]
        if flag in forbidden:
            return False, f"'{name} {arg}' writes to disk or runs other commands"
    return True, ""


def classify(command: str) -> Verdict:
    """Return the verdict for a shell command string."""
    stripped = command.strip()
    if not stripped:
        return Verdict(BLOCKED, "empty command")

    for pattern, why in BLOCKED_PATTERNS:
        if pattern.search(stripped):
            return Verdict(BLOCKED, why)

    if "$(" in stripped or "`" in stripped or "<(" in stripped or ">(" in stripped:
        return Verdict(CONFIRM, "command substitution can run arbitrary commands")

    try:
        tokens = _tokenize(stripped)
    except ValueError:
        return Verdict(CONFIRM, "could not parse the command")

    # Any output redirection other than to /dev/null or between descriptors writes a file.
    for i, tok in enumerate(tokens):
        if tok in (">", ">>", ">|", "&>", "&>>"):
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            prev = tokens[i - 1] if i > 0 else ""
            if target == "/dev/null" or (target.startswith("&") and target[1:].isdigit()):
                continue
            if prev.isdigit() and target.startswith("&"):
                continue
            return Verdict(CONFIRM, "redirects output into a file")

    segments = _split_segments([t for t in tokens if not _SAFE_REDIRECTS.match(t)])
    if any(seg and seg[0] == "sudo" for seg in segments):
        return Verdict(CONFIRM, "runs with sudo (administrator rights)")

    for seg in segments:
        ok, why = _segment_is_read_only(seg)
        if not ok:
            return Verdict(CONFIRM, why)
    return Verdict(SAFE, "read-only")
