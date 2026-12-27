"""Failure signatures: find the real error in a log and fingerprint it.

Two failures with the same root cause must get the same signature, even though
their logs differ in timestamps, line numbers and machine names. Three steps:

1. Keep only the output of the step that failed. This also drops the script
   GitHub prints before running it, which can mention errors that never happened.
2. Pick out the lines that say what went wrong, most specific kind first.
   Lines that only say "something failed" are ignored.
3. Blank out the parts that change between runs, then hash what is left.

A log with no recognizable error gets no signature. Saying "I don't know" is
better than matching unrelated failures to each other.
"""

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final

from buildlens.core.normalization import NormalizedLine

SIGNATURE_VERSION: Final = 1

_STEP_HEADER = "##[group]Run "
_HEADER_END = "##[endgroup]"
_STEP_FAILED = "##[error]Process completed with exit code"

# True, but useless: these follow the real error and look alike in every log.
_ONLY_SAYS_IT_FAILED = re.compile(
    r"could not compile|aborting due to|test run failed|test failed, to rerun"
    r"|Process completed with exit code|operation was canceled|failed to verify package tarball"
    r"|generated \d+ warnings?\b|^error: command .+ exited with code|Cargo check failed"
    r"|warnings are denied"
)

_FAILED_TEST = re.compile(
    r"^\s*(?:FAIL|TIMEOUT|SIGABRT|SIGSEGV) \[[^\]]*\]\s*(?:\([^)]*\)\s*)?(?P<what>\S.*)$"
    r"|^FAILED (?P<pytest>\S+)"
)
_COMPILER_ERROR = re.compile(r"^error(?:\[[^\]]+\])?: .+")
_CHECKER_WARNING = re.compile(r"^warning\[[^\]]+\]: .+")
_ANY_WARNING = re.compile(r"^warning(?:\[[^\]]+\])?: .+")
_WARNINGS_ARE_ERRORS = re.compile(r"^error: warnings are denied")
_SOURCE_LOCATION = re.compile(r"^\s*(?:-->|┌─)\s+(?P<path>.+?):\d+(?::\d+)?$")
_FATAL = re.compile(r"fatal: .+|\bdial tcp\b.+")
# Only the project's own files: a panic inside a library says nothing useful.
_RUST_PANIC = re.compile(r"(?P<what>\bpanicked at (?!/|[A-Za-z]:\\)\S+?):\d+:\d+")
_PYTHON_EXCEPTION = re.compile(r"^(?:\w+\.)*\w*(?:Error|Exception|Timeout|Expired)(?:: .+)?$")
_ANNOTATION = re.compile(r"^##\[error\](?P<what>.+)$")

# What changes between two runs of the same failure. Order matters: whole
# URLs, paths and hashes go before the bare numbers inside them.
_VARIABLE_PARTS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    (re.compile(r"(https?://[^/\s'\"]+)[^\s'\")]*"), r"\1/<PATH>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<IP>"),
    (re.compile(r"(?:[A-Za-z]:\\|/(?:home|Users|tmp|private|var|root)/)[^\s'\")]+"), "<PATH>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,64}\b"), "<HEX>"),
    (re.compile(r"\b\d+(?:\.\d+)?\s?(?:ns|µs|us|ms|s|secs?|seconds|minutes)\b"), "<TIME>"),
    (re.compile(r"\b\d+(?:\.\d+)*\b"), "<N>"),
)


@dataclass(frozen=True, slots=True)
class Signature:
    """What went wrong, in a form that can be compared across runs.

    `errors` and `line_numbers` go together, in the order the log printed them.
    """

    digest: str
    errors: tuple[str, ...]
    line_numbers: tuple[int, ...]


def _split_at_failure(
    lines: Sequence[NormalizedLine],
) -> tuple[list[NormalizedLine], list[NormalizedLine]]:
    """Output of the step that failed, and output of every step before it.

    GitHub prints each step's script and settings before running it. Those
    are left out of both, because a script that mentions an error is not one.
    """
    earlier: list[NormalizedLine] = []
    current: list[NormalizedLine] = []
    in_header = False
    for line in lines:
        if line.text.startswith(_STEP_FAILED):
            break
        if line.text.startswith(_STEP_HEADER):
            earlier += current
            current = []
            in_header = True
        elif in_header:
            in_header = line.text != _HEADER_END
        else:
            current.append(line)
    return current, earlier


def template(text: str) -> str:
    """Replace the parts of an error that change from run to run."""
    for pattern, placeholder in _VARIABLE_PARTS:
        text = pattern.sub(placeholder, text)
    return " ".join(text.split())


def _short_path(path: str) -> str:
    """Folder and file name only.

    The same file is printed as `crates/ty/src/lib.rs`, `src/lib.rs` or a full
    path, depending on which tool ran the compiler and from where.
    """
    return "/".join(re.split(r"[/\\]", path)[-2:])


def _failed_tests(lines: Sequence[NormalizedLine]) -> list[tuple[int, str]]:
    found = []
    for line in lines:
        if match := _FAILED_TEST.match(line.text):
            # A test name is already the same in every run, so it is not templated.
            found.append((line.number, f"failed test: {match['what'] or match['pytest']}"))
    return found


def _with_source_file(
    pattern: re.Pattern[str],
) -> Callable[[Sequence[NormalizedLine]], list[tuple[int, str]]]:
    """Compiler-style errors. "mismatched types" means little without the file."""

    def find(lines: Sequence[NormalizedLine]) -> list[tuple[int, str]]:
        found = []
        for i, line in enumerate(lines):
            if not pattern.match(line.text) or _ONLY_SAYS_IT_FAILED.search(line.text):
                continue
            places = (_SOURCE_LOCATION.match(after.text) for after in lines[i + 1 : i + 4])
            place = next((_short_path(match["path"]) for match in places if match), None)
            error = template(line.text)
            found.append((line.number, f"{error} in {place}" if place else error))
        return found

    return find


def _denied_warnings(lines: Sequence[NormalizedLine]) -> list[tuple[int, str]]:
    """Warnings are the real error when the build is set to refuse them.

    Only those with a source location: the rest are remarks by the tool itself.
    """
    if not any(_WARNINGS_ARE_ERRORS.match(line.text) for line in lines):
        return []
    located = [
        line
        for i, line in enumerate(lines)
        if any(_SOURCE_LOCATION.match(after.text) for after in lines[i + 1 : i + 4])
    ]
    numbers = {line.number for line in located}
    warnings = _with_source_file(_ANY_WARNING)(lines)
    return [(number, warning) for number, warning in warnings if number in numbers]


def _matching(
    pattern: re.Pattern[str],
) -> Callable[[Sequence[NormalizedLine]], list[tuple[int, str]]]:
    def find(lines: Sequence[NormalizedLine]) -> list[tuple[int, str]]:
        return [
            (line.number, template(match[match.lastgroup or 0]))
            for line in lines
            if (match := pattern.search(line.text)) and not _ONLY_SAYS_IT_FAILED.search(line.text)
        ]

    return find


def _panics(lines: Sequence[NormalizedLine]) -> list[tuple[int, str]]:
    """Where a crash happened and its message, which is on the next line."""
    found = []
    for i, line in enumerate(lines):
        if match := _RUST_PANIC.search(line.text):
            message = lines[i + 1].text if i + 1 < len(lines) else ""
            found.append((line.number, template(f"{match['what']}: {message}")))
    return found


# Most specific first. The first kind that finds anything wins, so a Python
# traceback is not reported when the `fatal:` line that caused it is there.
_FINDERS: Final = (
    _failed_tests,
    _with_source_file(_COMPILER_ERROR),
    _denied_warnings,
    _matching(_FATAL),
    _panics,
    _matching(_PYTHON_EXCEPTION),
    _matching(_ANNOTATION),
    _with_source_file(_CHECKER_WARNING),
)


def compute_signature(lines: Sequence[NormalizedLine]) -> Signature | None:
    """Fingerprint a failed job's log, or None if no clear error is found."""
    step, earlier = _split_at_failure(lines)
    found = next((hits for finder in _FINDERS if (hits := finder(step))), [])
    if not found:
        # Some steps only check a result that an earlier step wrote.
        found = _matching(_FATAL)(earlier)
    if not found:
        return None

    # Parallel tests and compilers report in a different order each time and
    # often print the same error twice, so the hash ignores both.
    first_seen: dict[str, int] = {}
    for number, error in found:
        first_seen.setdefault(error, number)
    content = "\n".join((str(SIGNATURE_VERSION), *sorted(first_seen)))
    digest = hashlib.sha256(content.encode()).hexdigest()[:16]
    return Signature(digest, tuple(first_seen), tuple(first_seen.values()))
