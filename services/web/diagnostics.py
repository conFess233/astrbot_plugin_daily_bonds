"""运行概览与玩法看板。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .base import Resource, Route, endpoint


class DiagnosticsRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("diagnostics/overview", self.overview, "GET", "Plugin overview"),
            ("diagnostics/dashboard", self.dashboard, "GET", "Trends and rankings"),
            ("diagnostics/report", self.report, "GET", "Check the runtime"),
        ]

    @endpoint
    async def report(self):
        return await asyncio.to_thread(self.app.diagnostics.report, int(time.time()))

    @endpoint
    async def dashboard(self):
        scope_id = await self.query_scope()
        config, _revision = await asyncio.to_thread(self.storage.get_settings, scope_id)
        return await asyncio.to_thread(
            self.app.queries.dashboard,
            scope_id,
            days=self.query_integer("days", 14, 1, 90),
            timezone=config["reset"]["timezone"],
            now=int(time.time()),
        )

    @endpoint
    async def overview(self):
        return await asyncio.to_thread(self._overview, await self.query_scope())

    def _overview(self, scope_id: int | None) -> dict[str, Any]:
        with self.storage.read() as db:
            scope_where = " WHERE scope_id=?" if scope_id is not None else ""
            scope_args = (scope_id,) if scope_id is not None else ()
            scopes = (
                1
                if scope_id is not None
                else int(db.execute("SELECT COUNT(*) FROM scopes").fetchone()[0])
            )
            active = int(
                db.execute(
                    f"SELECT COUNT(*) FROM relationships{scope_where}{' AND' if scope_where else ' WHERE'} state='active'",
                    scope_args,
                ).fetchone()[0]
            )
            pending = int(
                db.execute(
                    f"SELECT COUNT(*) FROM gift_invites{scope_where}{' AND' if scope_where else ' WHERE'} state='pending'",
                    scope_args,
                ).fetchone()[0]
            )
            current_periods = int(
                db.execute(
                    f"SELECT COUNT(*) FROM periods{scope_where}{' AND' if scope_where else ' WHERE'} state='current'",
                    scope_args,
                ).fetchone()[0]
            )
            period = (
                db.execute(
                    "SELECT id,sequence,starts_at,ends_at,timezone,reset_time FROM periods WHERE scope_id=? AND state='current'",
                    (scope_id,),
                ).fetchone()
                if scope_id is not None
                else None
            )
            settings_rows = db.execute(
                "SELECT scope_key,revision FROM settings ORDER BY scope_key"
            ).fetchall()
            failed_notifications = int(
                db.execute(
                    f"SELECT COUNT(*) FROM notification_outbox{scope_where}{' AND' if scope_where else ' WHERE'} state IN ('failed','unknown')",
                    scope_args,
                ).fetchone()[0]
            )
            failed_jobs = int(
                db.execute(
                    "SELECT COUNT(*) FROM maintenance_jobs WHERE state IN ('failed','unknown')"
                ).fetchone()[0]
            )
        global_revision = next(
            (
                int(row["revision"])
                for row in settings_rows
                if row["scope_key"] == "global"
            ),
            0,
        )
        catalog = self.app.catalog.catalog_summary()
        scope_revision, enabled_pool_count = None, None
        if scope_id is not None:
            effective, scope_revision = self.storage.get_settings(scope_id)
            enabled_pool_count = len(
                set(
                    effective["modes"]["wife"]["pool_ids"]
                    + effective["modes"]["husband"]["pool_ids"]
                )
            )
        return {
            "scope_id": scope_id,
            "scopes": scopes,
            "active_relationships": active,
            "pending_invites": pending,
            "current_periods": current_periods,
            "current_period": dict(period) if period else None,
            "global_revision": global_revision,
            "settings_scopes": len(settings_rows),
            "scope_revision": scope_revision,
            "enabled_pool_count": enabled_pool_count,
            "failed_notifications": failed_notifications,
            "failed_jobs": failed_jobs,
            "catalog": catalog,
        }
