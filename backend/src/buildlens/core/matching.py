"""Recognize a failure we have seen before (goal: no LLM call for a repeat)."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from buildlens.core.log_archive import read_job_log
from buildlens.core.normalization import normalize
from buildlens.core.signatures import SIGNATURE_VERSION, Signature, compute_signature
from buildlens.db.models import Job, WorkflowRun


def sign_job(archive: bytes, job_name: str) -> Signature | None:
    """Fingerprint one failed job straight from its run's log archive."""
    raw = read_job_log(archive, job_name)
    return None if raw is None else compute_signature(normalize(raw).lines)


def signature_columns(signature: Signature | None) -> dict[str, object]:
    """The values stored on a job. The version is set even when nothing was
    found, so "looked and found nothing" differs from "not looked yet"."""
    return {
        "signature": signature.digest if signature else None,
        "signature_version": SIGNATURE_VERSION,
        "errors": [
            {"line": line, "text": text}
            for line, text in zip(signature.line_numbers, signature.errors, strict=True)
        ]
        if signature
        else None,
    }


async def find_past_runs(session: AsyncSession, run: WorkflowRun, job: Job) -> list[WorkflowRun]:
    """Earlier runs in the same repository that failed the same way, newest first."""
    if job.signature is None or run.started_at is None:
        return []
    same_failure = select(Job.workflow_run_id).where(
        Job.signature == job.signature,
        Job.signature_version == job.signature_version,
    )
    rows = await session.execute(
        select(WorkflowRun)
        .where(
            WorkflowRun.id.in_(same_failure),
            WorkflowRun.id != run.id,
            WorkflowRun.repository_id == run.repository_id,
            WorkflowRun.started_at < run.started_at,
        )
        .order_by(WorkflowRun.started_at.desc())
    )
    return list(rows.scalars())
