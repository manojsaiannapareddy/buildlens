"""Fingerprint failed jobs that were ingested before signatures existed.

python -m buildlens.sign_jobs

New failures are fingerprinted as they arrive. Safe to stop and run again: it
skips jobs already done, and redoes them if SIGNATURE_VERSION has changed.
"""

import asyncio

from sqlalchemy import update

from buildlens.adapters.object_store import ObjectNotFoundError, make_object_store
from buildlens.core.config import get_settings
from buildlens.core.job_logs import list_failed_jobs, load_job_log
from buildlens.core.logging_setup import configure_logging
from buildlens.core.matching import signature_columns
from buildlens.core.signatures import SIGNATURE_VERSION, compute_signature
from buildlens.db.models import Job
from buildlens.db.session import create_engine, create_session_factory


async def main() -> None:
    settings = get_settings()
    configure_logging(settings.model_copy(update={"log_level": "WARNING"}))
    store = make_object_store(settings)
    engine = create_engine(settings)
    signed = unclear = missing = 0
    try:
        async with create_session_factory(engine)() as session:
            for run, job in await list_failed_jobs(session):
                if job.signature_version == SIGNATURE_VERSION:
                    continue
                try:
                    log = await load_job_log(store, run, job)
                except ObjectNotFoundError:
                    log = None
                if log is None:
                    missing += 1
                    continue
                signature = compute_signature(log.lines)
                await session.execute(
                    update(Job).where(Job.id == job.id).values(**signature_columns(signature))
                )
                await session.commit()
                signed += signature is not None
                unclear += signature is None
    finally:
        await engine.dispose()
    print(f"{signed} fingerprinted, {unclear} with no clear error, {missing} with no log")


if __name__ == "__main__":
    asyncio.run(main())
