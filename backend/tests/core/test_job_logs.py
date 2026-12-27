"""Reading a failed job's cleaned log. The database tests need a live Postgres."""

import io
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from buildlens.adapters.object_store import LocalObjectStore
from buildlens.core.ingestion import archive_key
from buildlens.core.job_logs import list_failed_jobs, load_job_log
from buildlens.core.normalization import normalize
from buildlens.db.models import (
    IngestState,
    Job,
    JobStatus,
    Repository,
    RunConclusion,
    WorkflowRun,
)
from buildlens.show_log import render

LOG = (
    b"2026-08-13T10:00:00.0000000Z compiling\n"
    b"\n"
    b"2026-08-13T10:00:01.0000000Z DB_PASSWORD=hunter2hunter2\n"
    b"2026-08-13T10:00:02.0000000Z error: it broke\n"
    b"2026-08-13T10:00:03.0000000Z ##[error]Process completed with exit code 1.\n"
    b"2026-08-13T10:00:04.0000000Z cleaning up\n"
)


def test_render_ends_at_the_first_error_and_keeps_raw_line_numbers() -> None:
    lines = render(normalize(LOG)).splitlines()

    assert lines[0].split() == ["1", "compiling"]
    assert lines[1].split()[0] == "3"
    assert lines[-1].endswith("Process completed with exit code 1.")


def test_render_shows_a_requested_range() -> None:
    assert render(normalize(LOG), 4, 4).split(maxsplit=1) == ["4", "error: it broke"]


@pytest.mark.integration
async def test_only_failed_jobs_are_listed_and_their_logs_come_back_redacted(
    session_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    async with session_factory() as session:
        repo = Repository(github_id=1, owner="o", name="r", default_branch="main")
        session.add(repo)
        await session.flush()
        run = WorkflowRun(
            repository_id=repo.id,
            github_run_id=99,
            event="push",
            head_sha="a" * 40,
            conclusion=RunConclusion.FAILURE,
            ingest_state=IngestState.READY,
            started_at=datetime(2026, 8, 13, tzinfo=UTC),
        )
        session.add(run)
        await session.flush()
        for number, (name, conclusion) in enumerate(
            [("build", RunConclusion.FAILURE), ("lint", RunConclusion.SUCCESS)]
        ):
            session.add(
                Job(
                    workflow_run_id=run.id,
                    github_job_id=number,
                    name=name,
                    status=JobStatus.COMPLETED,
                    conclusion=conclusion,
                )
            )
        await session.commit()
        found = await list_failed_jobs(session)

    assert [job.name for _, job in found] == ["build"]

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("0_build.txt", LOG)
    store = LocalObjectStore(tmp_path)
    await store.put(archive_key(run), buffer.getvalue())

    log = await load_job_log(store, *found[0])

    assert log is not None
    assert "hunter2" not in log.to_text()
    assert "error: it broke" in log.to_text()
