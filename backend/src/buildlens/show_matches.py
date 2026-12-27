"""Group every failed job by its signature, to see which failures repeat.

python -m buildlens.show_matches
"""

import asyncio
from collections import Counter, defaultdict

from buildlens.adapters.object_store import ObjectNotFoundError, make_object_store
from buildlens.core.config import get_settings
from buildlens.core.job_logs import list_failed_jobs, load_job_log
from buildlens.core.logging_setup import configure_logging
from buildlens.core.signatures import Signature, compute_signature
from buildlens.db.models import Job, WorkflowRun
from buildlens.db.session import create_engine, create_session_factory


def summarize(results: list[tuple[WorkflowRun, Job, Signature | None]]) -> str:
    """Report repeats, largest first. Expects the oldest run first."""
    groups: dict[str, list[tuple[WorkflowRun, Job, Signature]]] = defaultdict(list)
    unclear: Counter[str] = Counter()
    seen_before = new = 0
    for run, job, signature in results:
        if signature is None:
            unclear[job.name] += 1
            continue
        group = groups[signature.digest]
        # Several jobs failing the same way in one run is one failure, not a repeat.
        if any(earlier.id != run.id for earlier, _, _ in group):
            seen_before += 1
        else:
            new += 1
        group.append((run, job, signature))

    repeats = [(len({run.id for run, _, _ in group}), group) for group in groups.values()]
    report = []
    for run_count, group in sorted(repeats, key=lambda repeat: repeat[0], reverse=True):
        if run_count < 2:
            continue
        signature = group[0][2]
        more = f" (+{len(signature.errors) - 1} more)" if len(signature.errors) > 1 else ""
        example = str(group[0][1].id)[:8]
        report.append(
            f"{run_count:>3} runs  {signature.digest[:8]}  e.g. job {example}\n"
            f"          {signature.errors[0][:150]}{more}"
        )

    report.append(
        f"\n{len(results)} failed jobs: {seen_before} seen before, {new} new, "
        f"{unclear.total()} with no clear error"
    )
    if unclear:
        report.append("No clear error in:")
        report += [f"{count:>5}  {name}" for name, count in unclear.most_common(12)]
    return "\n".join(report)


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    engine = create_engine(settings)
    try:
        async with create_session_factory(engine)() as session:
            jobs = await list_failed_jobs(session)
    finally:
        await engine.dispose()

    store = make_object_store(settings)
    results: list[tuple[WorkflowRun, Job, Signature | None]] = []
    missing: list[str] = []
    for run, job in reversed(jobs):
        try:
            log = await load_job_log(store, run, job)
        except ObjectNotFoundError:
            log = None
        if log is None:
            missing.append(f"{str(job.id)[:8]}  run {run.github_run_id}  {job.name}")
            continue
        results.append((run, job, compute_signature(log.lines)))

    print(summarize(results))
    if missing:
        print(f"\n{len(missing)} more had no log:")
        print("\n".join(f"  {entry}" for entry in missing))


if __name__ == "__main__":
    asyncio.run(main())
