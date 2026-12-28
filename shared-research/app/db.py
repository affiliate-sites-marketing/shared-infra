import json
from typing import Any
import asyncpg
from .config import settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS research_jobs (
    id                  BIGSERIAL PRIMARY KEY,
    external_job_id     VARCHAR(80)  NOT NULL,
    site_slug           VARCHAR(64)  NOT NULL,
    job_type            VARCHAR(32)  NOT NULL DEFAULT 'BRAND_LAUNCH',
    priority            INT          NOT NULL DEFAULT 5,
    status              VARCHAR(32)  NOT NULL DEFAULT 'PENDING',
    stage               VARCHAR(32)  NOT NULL DEFAULT 'QUEUED',
    input_payload       JSONB        NOT NULL,
    encrypted_site_key  TEXT,
    callback_url        TEXT,
    research_brief      JSONB,
    result_payload      JSONB,
    credits_charged     INT          NOT NULL DEFAULT 0,
    callback_attempts   INT          NOT NULL DEFAULT 0,
    error_code          VARCHAR(64),
    error_message       TEXT,
    heartbeat_at        TIMESTAMPTZ,
    created_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ  NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_research_jobs_queue ON research_jobs (status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_research_jobs_site ON research_jobs (site_slug, external_job_id);
"""


class ResearchDB:
    def __init__(self) -> None:
        self.pool: asyncpg.Pool | None = None

    async def init(self) -> None:
        self.pool = await asyncpg.create_pool(settings.DATABASE_URL, min_size=2, max_size=12)
        async with self.pool.acquire() as conn:
            await conn.execute(SCHEMA_SQL)

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    async def enqueue_job(
        self,
        external_job_id: str,
        site_slug: str,
        job_type: str,
        priority: int,
        input_payload: dict[str, Any],
        encrypted_site_key: str,
        callback_url: str | None,
    ) -> int:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            INSERT INTO research_jobs (external_job_id, site_slug, job_type, priority, input_payload, encrypted_site_key, callback_url)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7)
            RETURNING id
            """,
            external_job_id,
            site_slug,
            job_type,
            priority,
            json.dumps(input_payload),
            encrypted_site_key,
            callback_url,
        )
        return int(row["id"])

    async def get_job(self, job_id: int) -> dict[str, Any] | None:
        assert self.pool is not None
        row = await self.pool.fetchrow(
            """
            SELECT id, external_job_id, site_slug, job_type, priority, status, stage,
                   research_brief, result_payload, credits_charged, callback_attempts,
                   error_code, error_message, created_at, updated_at
            FROM research_jobs WHERE id = $1
            """,
            job_id,
        )
        return dict(row) if row else None

    async def claim_next_pending(self) -> dict[str, Any] | None:
        assert self.pool is not None
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """
                    SELECT * FROM research_jobs
                    WHERE status = 'PENDING'
                    ORDER BY priority ASC, created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """
                )
                if not row:
                    return None
                await conn.execute(
                    "UPDATE research_jobs SET status = 'RUNNING', stage = 'CRAWLING', heartbeat_at = NOW(), updated_at = NOW() WHERE id = $1",
                    row["id"],
                )
                return dict(row)

    async def update_stage(
        self,
        job_id: int,
        status: str,
        stage: str,
        research_brief: dict[str, Any] | None = None,
        result_payload: dict[str, Any] | None = None,
        credits_charged: int | None = None,
        error_code: str | None = None,
        error_message: str | None = None,
        wipe_site_key: bool = False,
    ) -> None:
        assert self.pool is not None
        await self.pool.execute(
            """
            UPDATE research_jobs
            SET status = $2,
                stage = $3,
                research_brief = COALESCE($4::jsonb, research_brief),
                result_payload = COALESCE($5::jsonb, result_payload),
                credits_charged = COALESCE($6, credits_charged),
                error_code = $7,
                error_message = $8,
                encrypted_site_key = CASE WHEN $9 THEN NULL ELSE encrypted_site_key END,
                heartbeat_at = NOW(),
                updated_at = NOW()
            WHERE id = $1
            """,
            job_id,
            status,
            stage,
            json.dumps(research_brief) if research_brief is not None else None,
            json.dumps(result_payload) if result_payload is not None else None,
            credits_charged,
            error_code,
            error_message,
            wipe_site_key,
        )

    async def recover_zombie_jobs(self) -> int:
        assert self.pool is not None
        res = await self.pool.execute(
            """
            UPDATE research_jobs
            SET status = 'PENDING', updated_at = NOW()
            WHERE status = 'RUNNING'
              AND heartbeat_at < NOW() - INTERVAL '5 minutes'
            """
        )
        return int(res.split()[-1]) if res else 0

    async def queue_stats(self) -> dict[str, int]:
        assert self.pool is not None
        rows = await self.pool.fetch("SELECT status, COUNT(*)::int AS cnt FROM research_jobs GROUP BY status")
        return {r["status"]: r["cnt"] for r in rows}


db = ResearchDB()
