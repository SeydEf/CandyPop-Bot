from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone

import db.database as database
from db.models import (
    create_subscription_log,
    get_subscription_log_by_id,
    get_user_subscription_logs_counts,
    get_user_subscription_logs_paginated,
    mark_subscription_deleted,
    record_subscription_renewal,
    rename_client_references,
    sync_subscription_logs_from_clients,
    update_subscription_log,
)
from scripts.import_subscription_logs import run_import, run_sync_duration


async def _test_subscription_logs_lifecycle() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        orig_path = database.DB_PATH
        orig_db = database._db
        database.DB_PATH = tmp.name
        database._db = None
        try:
            await database.init_db()
            now_dt = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
            now_ms = int(now_dt.timestamp() * 1000)

            # Test subs must be ignored
            assert not await create_subscription_log(
                tg_id=100,
                email="u100_test",
                total_gb=1,
                duration_days=1,
                expiry_time_ms=now_ms + 86_400_000,
            )

            # Create purchased & admin_create subs
            assert await create_subscription_log(
                tg_id=100,
                email="u100_main",
                total_gb=50,
                duration_days=30,
                expiry_time_ms=-30 * 86_400_000,
                limit_ip=2,
                sub_id="sub1",
                source="purchase",
                invoice_id="INV-1",
            )
            assert await create_subscription_log(
                tg_id=100,
                email="u100_admin",
                total_gb=100,
                duration_days=60,
                expiry_time_ms=now_ms + 60 * 86_400_000,
                limit_ip=3,
                source="admin_create",
            )

            # Rename preserves original_email
            await rename_client_references("u100_main", "u100_laptop")
            rows, total = await get_user_subscription_logs_paginated(100, "all", 0, 10)
            assert total == 2
            by_email = {r["email"]: r for r in rows}
            assert "u100_laptop" in by_email
            assert by_email["u100_laptop"]["original_email"] == "u100_main"

            # Sync from panel: u100_laptop activated & volume-expired; u100_admin removed from panel; new panel_sync sub discovered
            sync_res = await sync_subscription_logs_from_clients(
                clients=[
                    {
                        "email": "u100_laptop",
                        "tgId": 100,
                        "totalGB": 50 * (1024**3),
                        "up": 30 * (1024**3),
                        "down": 25 * (1024**3),
                        "expiryTime": now_ms + 10 * 86_400_000,
                        "enable": True,
                        "limitIp": 2,
                        "subId": "sub1",
                    },
                    {
                        "email": "u200_panel",
                        "tgId": 200,
                        "totalGB": 20 * (1024**3),
                        "up": 0,
                        "down": 0,
                        "expiryTime": now_ms + 15 * 86_400_000,
                        "enable": True,
                        "limitIp": 1,
                        "subId": "sub2",
                    },
                    {
                        "email": "u200_test",
                        "tgId": 200,
                        "totalGB": 1 * (1024**3),
                        "up": 0,
                        "down": 0,
                        "expiryTime": now_ms + 86_400_000,
                        "enable": True,
                    },
                ],
                now_ms=now_ms,
                notified_map={},
            )
            assert sync_res == {"inserted": 1, "updated": 1, "marked_deleted": 1}

            rows, _ = await get_user_subscription_logs_paginated(100, "all", 0, 10)
            by_email = {r["email"]: r for r in rows}
            assert by_email["u100_laptop"]["status"] == "expired"
            assert by_email["u100_laptop"]["expire_reason"] == "volume"
            assert by_email["u100_laptop"]["expired_at"] is not None
            assert by_email["u100_admin"]["status"] == "deleted"
            assert by_email["u100_admin"]["delete_reason"] == "panel_removed"

            # Auto-delete keeps row & preserves expired_at forever
            orig_exp_at = by_email["u100_laptop"]["expired_at"]
            await mark_subscription_deleted("u100_laptop", reason="auto_delete")
            log_row = await get_subscription_log_by_id(by_email["u100_laptop"]["id"])
            assert log_row is not None
            assert log_row["status"] == "deleted"
            assert log_row["delete_reason"] == "auto_delete"
            assert log_row["expired_at"] == orig_exp_at

            # Renew brings it back to active and increments renew_count
            await record_subscription_renewal(
                email="u100_laptop",
                total_gb=60,
                duration_days=30,
                expiry_time_ms=now_ms + 30 * 86_400_000,
                limit_ip=2,
            )
            log_row2 = await get_subscription_log_by_id(log_row["id"])
            assert log_row2 is not None
            assert "used_bytes" not in log_row2
            assert log_row2["status"] == "active"
            assert log_row2["renew_count"] == 1
            assert log_row2["expired_at"] is None

            # Counts & filter tabs
            counts = await get_user_subscription_logs_counts(100)
            assert counts == {"all": 2, "active": 1, "ended": 1}

            # Status update helper
            await update_subscription_log("u100_laptop", status="suspended")
            counts2 = await get_user_subscription_logs_counts(100)
            assert counts2 == {"all": 2, "active": 0, "ended": 1}
        finally:
            await database.close_db()
            database.DB_PATH = orig_path
            database._db = orig_db


async def _test_import_script() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        orig_path = database.DB_PATH
        orig_db = database._db
        database.DB_PATH = tmp.name
        database._db = None
        try:
            await database.init_db()
            conn = await database.get_db()
            now_dt = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
            now_ms = int(now_dt.timestamp() * 1000)

            await conn.executemany(
                "INSERT INTO users (tg_id) VALUES (?)",
                [(10,), (20,), (30,)],
            )
            old_created = (now_dt - timedelta(days=90)).isoformat()
            recent_created = (now_dt - timedelta(days=5)).isoformat()
            await conn.executemany(
                """INSERT INTO invoices
                   (id, tg_id, amount, duration_days, data_gb, users_count, status, created_at, expires_at, target_email)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    # Active named sub renewal invoice
                    (
                        "INV-LIVE",
                        10,
                        50000,
                        30,
                        50,
                        1,
                        "approved",
                        recent_created,
                        recent_created,
                        "u10_live",
                    ),
                    # Historical deleted named sub (2 invoices -> renew_count=1)
                    (
                        "INV-OLD1",
                        20,
                        50000,
                        30,
                        50,
                        1,
                        "approved",
                        old_created,
                        old_created,
                        "u20_gone",
                    ),
                    (
                        "INV-OLD2",
                        20,
                        50000,
                        30,
                        50,
                        2,
                        "approved",
                        (now_dt - timedelta(days=60)).isoformat(),
                        old_created,
                        "u20_gone",
                    ),
                    # Historical legacy sub (target_email NULL, expired in past)
                    (
                        "INV-LEG1",
                        30,
                        40000,
                        30,
                        30,
                        1,
                        "approved",
                        old_created,
                        old_created,
                        None,
                    ),
                    # Wallet TOPUP -> must be ignored
                    (
                        "INV-TOP",
                        30,
                        100000,
                        0,
                        0,
                        1,
                        "approved",
                        old_created,
                        old_created,
                        "TOPUP",
                    ),
                ],
            )
            await conn.commit()

            mock_clients = [
                {
                    "email": "u10_live",
                    "tgId": 10,
                    "totalGB": 50 * (1024**3),
                    "up": 1000,
                    "down": 2000,
                    "expiryTime": now_ms + 20 * 86_400_000,
                    "enable": True,
                    "limitIp": 1,
                    "subId": "sub10",
                },
                {
                    "email": "u10_test",
                    "tgId": 10,
                    "totalGB": 1 * (1024**3),
                    "up": 0,
                    "down": 0,
                    "expiryTime": now_ms + 86_400_000,
                    "enable": True,
                },
            ]

            # Dry-run writes nothing
            dry_stats = await run_import(
                clients=mock_clients, dry_run=True, now_ms=now_ms
            )
            assert dry_stats["xui_imported_active"] == 1
            assert dry_stats["historical_named_imported"] == 1
            assert dry_stats["historical_legacy_imported"] == 1
            assert dry_stats["skipped_test"] == 1
            assert (await get_user_subscription_logs_counts(10))["all"] == 0

            # Real import writes all 3
            live_stats = await run_import(
                clients=mock_clients, dry_run=False, now_ms=now_ms
            )
            assert live_stats["xui_imported_active"] == 1
            assert live_stats["historical_named_imported"] == 1
            assert live_stats["historical_legacy_imported"] == 1

            # Second run is idempotent
            rerun_stats = await run_import(
                clients=mock_clients, dry_run=False, now_ms=now_ms
            )
            assert rerun_stats["xui_imported_active"] == 0
            assert rerun_stats["historical_named_imported"] == 0
            assert rerun_stats["historical_legacy_imported"] == 0
            assert rerun_stats["skipped_existing"] == 1

            assert (await get_user_subscription_logs_counts(10)) == {
                "all": 1,
                "active": 1,
                "ended": 0,
            }
            assert (await get_user_subscription_logs_counts(20)) == {
                "all": 1,
                "active": 0,
                "ended": 1,
            }
            assert (await get_user_subscription_logs_counts(30)) == {
                "all": 1,
                "active": 0,
                "ended": 1,
            }
        finally:
            await database.close_db()
            database.DB_PATH = orig_path
            database._db = orig_db


async def _test_drop_used_bytes_and_sync_duration() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        orig_path = database.DB_PATH
        orig_db = database._db
        database.DB_PATH = tmp.name
        database._db = None
        try:
            await database.init_db()
            conn = await database.get_db()
            # Simulate an older DB that still has used_bytes column
            await conn.execute(
                "ALTER TABLE subscription_logs ADD COLUMN used_bytes INTEGER NOT NULL DEFAULT 0"
            )
            await conn.commit()

            await database.init_db()
            async with conn.execute("PRAGMA table_info(subscription_logs)") as cur:
                cols = {r["name"] for r in await cur.fetchall()}
            assert "used_bytes" not in cols

            now_dt = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
            await conn.executemany(
                "INSERT INTO users (tg_id) VALUES (?)",
                [(10,), (20,), (30,)],
            )
            # 3 panel_sync rows with duration_days = 0
            await create_subscription_log(
                tg_id=10,
                email="u10_exact",
                total_gb=50,
                duration_days=0,
                expiry_time_ms=0,
                source="panel_sync",
                created_at=now_dt.isoformat(),
            )
            await create_subscription_log(
                tg_id=20,
                email="u20_near",
                total_gb=30,
                duration_days=0,
                expiry_time_ms=0,
                source="panel_sync",
                created_at=now_dt.isoformat(),
            )
            await create_subscription_log(
                tg_id=30,
                email="u30_nomatch",
                total_gb=80,
                duration_days=0,
                expiry_time_ms=0,
                source="panel_sync",
                created_at=now_dt.isoformat(),
            )

            await conn.executemany(
                """INSERT INTO invoices
                   (id, tg_id, amount, duration_days, data_gb, users_count, status, created_at, expires_at, target_email)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    # Exact match (older 30d, newer 60d -> should pick 60)
                    (
                        "I1",
                        10,
                        50000,
                        30,
                        50,
                        1,
                        "approved",
                        (now_dt - timedelta(days=30)).isoformat(),
                        now_dt.isoformat(),
                        "u10_exact",
                    ),
                    (
                        "I2",
                        10,
                        90000,
                        60,
                        50,
                        1,
                        "approved",
                        now_dt.isoformat(),
                        now_dt.isoformat(),
                        "u10_exact",
                    ),
                    # Near match (target_email NULL, same user + 30GB + 5 min apart)
                    (
                        "I3",
                        20,
                        40000,
                        45,
                        30,
                        1,
                        "approved",
                        (now_dt - timedelta(minutes=5)).isoformat(),
                        now_dt.isoformat(),
                        None,
                    ),
                    # Too far (2 hours apart) -> should NOT match u30_nomatch
                    (
                        "I4",
                        30,
                        80000,
                        90,
                        80,
                        1,
                        "approved",
                        (now_dt - timedelta(hours=2)).isoformat(),
                        now_dt.isoformat(),
                        None,
                    ),
                ],
            )
            await conn.commit()

            dry = await run_sync_duration(dry_run=True)
            assert dry == {
                "candidates": 3,
                "matched_exact": 1,
                "matched_near": 1,
                "unmatched": 1,
            }
            # Dry-run must not modify DB
            rows_dry, _ = await get_user_subscription_logs_paginated(10, "all", 0, 5)
            assert rows_dry[0]["duration_days"] == 0

            live = await run_sync_duration(dry_run=False)
            assert live == dry

            r10, _ = await get_user_subscription_logs_paginated(10, "all", 0, 5)
            r20, _ = await get_user_subscription_logs_paginated(20, "all", 0, 5)
            r30, _ = await get_user_subscription_logs_paginated(30, "all", 0, 5)
            assert r10[0]["duration_days"] == 60
            assert r10[0]["source"] == "panel_sync"  # ONLY duration_days touched
            assert r20[0]["duration_days"] == 45
            assert r30[0]["duration_days"] == 0
        finally:
            await database.close_db()
            database.DB_PATH = orig_path
            database._db = orig_db


if __name__ == "__main__":
    asyncio.run(_test_subscription_logs_lifecycle())
    asyncio.run(_test_import_script())
    asyncio.run(_test_drop_used_bytes_and_sync_duration())
    print("OK")
