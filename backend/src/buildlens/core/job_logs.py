"""Clean logs for failed jobs: the one way the rest of the system reads a log.

The stored archive is raw and may contain secrets. Everything downstream
(matching, the LLM, the screen) must read logs through `load_job_log`, so
redaction cannot be skipped by forgetting to call it.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from buildlens.adapters.object_store import ObjectStore
from buildlens.core.ingestion import archive_key
from buildlens.core.log_archive import read_job_log
from buildlens.core.normalization import NormalizedLog, normalize
from buildlens.db.models import IngestState, Job, RunConclusion, WorkflowRun


async def list_failed_jobs(session: AsyncSession) -> list[tuple[WorkflowRun, Job]]:
    """Every failed job whose run was ingested, newest run first."""
    rows = await session.execute(
        select(WorkflowRun, Job)
        .join(Job, Job.workflow_run_id == WorkflowRun.id)
        .where(
            WorkflowRun.ingest_state == IngestState.READY,
            Job.conclusion == RunConclusion.FAILURE,
        )
        .order_by(WorkflowRun.started_at.desc(), WorkflowRun.id, Job.name, Job.id)
    )
    return [(run, job) for run, job in rows]


async def load_job_log(store: ObjectStore, run: WorkflowRun, job: Job) -> NormalizedLog | None:
    """Read one job's log from storage, cleaned and with secrets removed."""
    raw = read_job_log(await store.get(archive_key(run)), job.name)
    return None if raw is None else normalize(raw)
