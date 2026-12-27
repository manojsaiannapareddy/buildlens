"""Read failed job logs from the terminal, cleaned and with secrets removed.

python -m buildlens.show_log                    list every failed job
python -m buildlens.show_log 1a2b3c4d           the lines leading up to that job's error
python -m buildlens.show_log 1a2b3c4d 340 380   raw lines 340 to 380 of that job
"""

import asyncio
import sys

from buildlens.adapters.object_store import ObjectNotFoundError, make_object_store
from buildlens.core.config import get_settings
from buildlens.core.job_logs import list_failed_jobs, load_job_log
from buildlens.core.logging_setup import configure_logging
from buildlens.core.matching import find_past_runs
from buildlens.core.normalization import NormalizedLog, slice_lines
from buildlens.db.models import Repository, WorkflowRun
from buildlens.db.session import create_engine, create_session_factory

LINES_BEFORE_ERROR = 60
PAST_RUNS_SHOWN = 5


def render(log: NormalizedLog, start: int | None = None, end: int | None = None) -> str:
    """Format lines with their raw line numbers, ending at the first error by default."""
    if start is None or end is None:
        errors = [line.number for line in log.lines if line.text.startswith("##[error]")]
        end = errors[0] if errors else log.raw_line_count
        start = end - LINES_BEFORE_ERROR
    return "\n".join(
        f"{line.number:>6}  {line.text}" for line in slice_lines(log.lines, start, end)
    )


def describe_past_runs(repo: Repository, past: list[WorkflowRun]) -> str:
    """The answer to "have we seen this before?", with links."""
    if not past:
        return "NEW: no earlier run failed this way."
    links = [
        f"  {run.started_at:%Y-%m-%d}  "
        f"https://github.com/{repo.owner}/{repo.name}/actions/runs/{run.github_run_id}"
        for run in past[:PAST_RUNS_SHOWN]
    ]
    more = len(past) - len(links)
    return "\n".join(
        [
            f"SEEN BEFORE in {len(past)} earlier runs:",
            *links,
            *([f"  and {more} more"] if more else []),
        ]
    )


async def main(job_id: str | None = None, start: int | None = None, end: int | None = None) -> None:
    settings = get_settings()
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            jobs = await list_failed_jobs(session)
            matches = [(run, job) for run, job in jobs if str(job.id).startswith(job_id or "-")]
            history = ""
            if len(matches) == 1:
                run, job = matches[0]
                repo = await session.get_one(Repository, run.repository_id)
                if job.signature is not None:
                    past = await find_past_runs(session, run, job)
                    history = describe_past_runs(repo, past)
    finally:
        await engine.dispose()

    if job_id is None:
        for run, job in jobs:
            print(f"{str(job.id)[:8]}  run {run.github_run_id}  {job.name}  [{job.step_name}]")
        print(f"\n{len(jobs)} failed jobs in {len({run.id for run, _ in jobs})} runs")
        return

    if len(matches) != 1:
        sys.exit(f"{len(matches)} failed jobs match {job_id!r}; expected exactly one.")
    run, job = matches[0]
    try:
        log = await load_job_log(make_object_store(settings), run, job)
    except ObjectNotFoundError:
        sys.exit("The log file for this run is not in storage.")
    if log is None:
        sys.exit("The archive has no log for this job.")

    print(f"{job.name}  [{job.step_name}]  run {run.github_run_id}, {log.raw_line_count} lines\n")
    print(render(log, start, end))
    if history and start is None:
        print(f"\n{history}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) not in (0, 1, 3) or not all(arg.isdigit() for arg in args[1:]):
        sys.exit(__doc__)
    first, last = (int(args[1]), int(args[2])) if len(args) == 3 else (None, None)
    asyncio.run(main(args[0] if args else None, first, last))
