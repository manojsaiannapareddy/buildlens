"""Saving fingerprints and finding past runs (requires a live database)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from _pytest.monkeypatch import MonkeyPatch
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from buildlens import sign_jobs
from buildlens.adapters.object_store import LocalObjectStore
from buildlens.core import ingestion
from buildlens.core.matching import find_past_runs
from buildlens.core.signatures import SIGNATURE_VERSION
from buildlens.db.models import Job, Repository, WorkflowRun
from buildlens.show_log import describe_past_runs
from tests.core.test_ingestion import (
    _archive,
    _ingest_task,
    _job,
    _pending_run,
    _repo,
    _stub_client,
)

pytestmark = pytest.mark.integration


def _log(error: str) -> bytes:
    return (
        f"##[group]Run cargo test\n##[endgroup]\n{error}\n"
        "##[error]Process completed with exit code 1.\n"
    ).encode()


async def _ingest(
    session: AsyncSession,
    monkeypatch: MonkeyPatch,
    store: LocalObjectStore,
    repo: Repository,
    day: int,
    error: str,
) -> tuple[WorkflowRun, Job]:
    _stub_client(
        monkeypatch, jobs=[_job(day, "build")], archive=_archive({"0_build.txt": _log(error)})
    )
    monkeypatch.setattr(ingestion, "make_store", lambda: store)
    run = await _pending_run(session, repo, github_run_id=day)
    run.started_at = datetime(2026, 12, day, tzinfo=UTC)
    await ingestion.ingest_run(session, _ingest_task(run))
    await session.commit()
    job = (await session.execute(select(Job).where(Job.workflow_run_id == run.id))).scalar_one()
    return run, job


async def test_a_new_failure_links_to_earlier_runs_that_failed_the_same_way(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = LocalObjectStore(tmp_path)
    async with session_factory() as session:
        repo = await _repo(session)
        first = await _ingest(session, monkeypatch, store, repo, 1, "fatal: no answer after 8 ms")
        await _ingest(session, monkeypatch, store, repo, 2, "fatal: disk is full")
        third = await _ingest(session, monkeypatch, store, repo, 3, "fatal: no answer after 36 ms")

        assert await find_past_runs(session, *first) == []
        past = await find_past_runs(session, *third)

    assert [run.github_run_id for run in past] == [1]
    assert third[1].errors == [{"line": 3, "text": "fatal: no answer after <TIME>"}]
    assert "https://github.com/o/r/actions/runs/1" in describe_past_runs(repo, past)


async def test_older_failures_are_fingerprinted_afterwards(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    store = LocalObjectStore(tmp_path)
    async with session_factory() as session:
        repo = await _repo(session)
        _, job = await _ingest(session, monkeypatch, store, repo, 1, "fatal: disk is full")
        expected = job.signature
        await session.execute(update(Job).values(signature=None, signature_version=None))
        await session.commit()

    monkeypatch.setattr(sign_jobs, "make_object_store", lambda _: store)
    await sign_jobs.main()

    async with session_factory() as session:
        signed = (await session.execute(select(Job))).scalar_one()
    assert expected is not None
    assert (signed.signature, signed.signature_version) == (expected, SIGNATURE_VERSION)
