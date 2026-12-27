"""Failure signatures. Log lines are taken from real astral-sh/ruff runs."""

import uuid

import pytest

from buildlens.core.normalization import normalize
from buildlens.core.signatures import Signature, compute_signature
from buildlens.db.models import Job, WorkflowRun
from buildlens.show_matches import summarize

EXIT = "##[error]Process completed with exit code 1."


def _sign(*output: str, script: str = "cargo build", before: tuple[str, ...] = ()) -> Signature:
    lines = [*before, f"##[group]Run {script}", script, "##[endgroup]", *output, EXIT]
    signature = compute_signature(normalize("\n".join(lines)).lines)
    assert signature is not None
    return signature


def _unreachable(repo: str, milliseconds: int) -> str:
    return (
        f"fatal: unable to access 'https://github.com/{repo}/': "
        f"Failed to connect to github.com port 443 after {milliseconds} ms: "
        "Couldn't connect to server"
    )


def _missing_name(
    name: str, line: int, path: str = "crates/ty_ide/src/inlay_hints.rs"
) -> list[str]:
    return [
        f"error[E0599]: no function or constant named `{name}` found for struct `Expr`",
        f"   --> {path}:{line}:26",
    ]


def test_the_same_failure_matches_across_runs() -> None:
    assert (
        _sign(*_missing_name("Name", 46)).digest
        == _sign("Compiling ty_ide v0.0.25", *_missing_name("Name", 51)).digest
    )


def test_the_same_error_code_with_a_different_message_does_not_match() -> None:
    assert _sign(*_missing_name("Name", 46)).digest != _sign(*_missing_name("Compare", 46)).digest


def test_the_same_message_in_a_different_file_does_not_match() -> None:
    first = _sign("error: this boolean expression can be simplified", "   --> src/slots.rs:393:9")
    other = _sign("error: this boolean expression can be simplified", "   --> src/literal.rs:90:9")

    assert first.digest != other.digest


def test_timings_and_repository_names_do_not_affect_a_network_failure() -> None:
    assert (
        _sign(_unreachable("cpitclaudel/alectryon", 36)).digest
        == _sign(_unreachable("aiven/aiven-client", 8)).digest
    )


def test_a_fatal_line_wins_over_the_traceback_it_caused() -> None:
    signature = _sign(
        "subprocess.CalledProcessError: Command '['git', 'clone']' returned exit status 128.",
        _unreachable("cpitclaudel/alectryon", 36),
    )

    assert signature.errors[0].startswith("fatal: unable to access")


def test_failed_tests_match_across_platforms_and_order() -> None:
    linux = _sign(
        "        FAIL [   0.137s] ( 6917/10189) ty_ide hover::tests::hover_stmt",
        "        FAIL [   2.970s] ( 9211/10189) ty_test::mdtest mdtest::paramspec.md",
        "error: test run failed",
    )
    windows = _sign(
        "        FAIL [   3.181s] ( 9113/10098) ty_test::mdtest mdtest::paramspec.md",
        "        FAIL [   0.312s] ( 6915/10098) ty_ide hover::tests::hover_stmt",
        "error: test run failed",
    )

    assert linux.digest == windows.digest
    assert len(linux.errors) == 2


def test_an_error_mentioned_by_the_script_is_not_an_error() -> None:
    """The step prints its own script first. The real cause is in an earlier step."""
    signature = _sign(
        script='if grep -q "fatal: project error" result; then exit 1; fi',
        before=(f"Failed to pull: {_unreachable('aiven/aiven-client', 8)}",),
    )

    assert signature.errors == _sign(_unreachable("o/r", 1)).errors


def test_line_numbers_point_at_the_raw_log() -> None:
    signature = _sign("", "Compiling", *_missing_name("Name", 46))

    assert signature.line_numbers == (6,)


@pytest.mark.parametrize("output", ["", "error: could not compile `ty_ide` (lib)", "all done"])
def test_no_signature_when_nothing_says_what_went_wrong(output: str) -> None:
    lines = ["##[group]Run cargo build", "##[endgroup]", output, EXIT]

    assert compute_signature(normalize("\n".join(lines)).lines) is None


def test_the_same_error_matches_whichever_tool_ran_the_compiler() -> None:
    """Three real jobs that hit one compile error and each wrapped it differently."""
    error = "error[E0405]: cannot find trait `PathsMut` in crate `notify`"
    build = _sign(error, "  --> crates/ty_project/src/watch/watcher.rs:7:5")
    tests = _sign(
        error,
        "  --> /home/runner/work/ruff/ruff/crates/ty_project/src/watch/watcher.rs:7:5",
        "error: command `/usr/bin/cargo test --no-run` exited with code 101",
    )
    clippy = _sign(
        "error: `ruff_mdtest` (lib) generated 1 warning (run `cargo clippy --fix`)",
        error,
        "  --> src/watch/watcher.rs:7:5",
        "error: instrumented Cargo check failed with exit status: 101",
    )

    assert build.digest == tests.digest == clippy.digest


def test_crashes_in_the_same_file_with_different_messages_do_not_match() -> None:
    crash = "thread 'main' (3712) panicked at crates/ruff_benchmark/benches/ty.rs:238:13:"

    assert _sign(crash, "wrong count").digest != _sign(crash, "file is missing").digest


def test_denied_warnings_are_told_apart_by_the_warning() -> None:
    """Cargo ends every one of these with the same line, whatever the warning was."""

    def denied(warning: str) -> Signature:
        return _sign(
            f"warning: {warning}",
            "   --> crates/ruff_mdtest/src/lib.rs:12:5",
            "warning: `ruff_mdtest` (lib) generated 1 warning",
            "warning: build failed, waiting for other jobs to finish...",
            "error: warnings are denied by `build.warnings` configuration",
        )

    unused = denied("unused variable: `x`")

    assert unused.errors == ("warning: unused variable: `x` in src/lib.rs",)
    assert unused.digest != denied("redundant clone").digest


def test_summary_counts_a_repeat_only_across_runs() -> None:
    first, second = WorkflowRun(id=uuid.uuid4()), WorkflowRun(id=uuid.uuid4())
    known = Signature("a" * 16, ("fatal: it broke",), (1,))

    report = summarize(
        [
            (first, Job(id=uuid.uuid4()), known),
            (first, Job(id=uuid.uuid4()), known),
            (second, Job(id=uuid.uuid4()), known),
            (second, Job(id=uuid.uuid4(), name="gate"), None),
        ]
    )

    assert "  2 runs  aaaaaaaa" in report
    assert "4 failed jobs: 1 seen before, 2 new, 1 with no clear error" in report
