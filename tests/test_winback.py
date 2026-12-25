from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone

import db.database as database
from db.models import (
    cleanup_expired_winback_codes,
    clear_winback_expired_users,
    create_discount_code,
    default_winback_config,
    get_winback_candidates_data,
    get_winback_config,
    get_winback_stats,
    list_winback_discount_codes,
    record_winback_expired_user,
    record_winback_log,
    set_winback_config,
    validate_discount_code,
)
from services.alert_scheduler import format_winback_message, select_winback_targets


def test_select_winback_targets_rules() -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    enabled_at = (now - timedelta(days=10)).isoformat()

    cfg = default_winback_config()
    cfg["enabled"] = True
    cfg["expired"]["enabled"] = True
    cfg["expired"]["enabled_at"] = enabled_at
    cfg["expired"]["delay_days"] = 5
    cfg["expired"]["cooldown_days"] = 30
    cfg["test"]["enabled"] = True
    cfg["test"]["enabled_at"] = enabled_at
    cfg["test"]["delay_hours"] = 48
    cfg["test"]["cooldown_days"] = 30

    candidates = {
        "banned_ids": {99},
        "tracked_expired": {
            # 1: expired 6 days ago (after enabled_at) -> ELIGIBLE
            1: ((now - timedelta(days=6)).isoformat(), "u1_sub"),
            # 2: expired 3 days ago (< 5 days delay) -> NOT YET
            2: ((now - timedelta(days=3)).isoformat(), "u2_sub"),
            # 3: expired 20 days ago (before enabled_at) -> SKIPPED (old user guard)
            3: ((now - timedelta(days=20)).isoformat(), "u3_sub"),
            # 4: expired 6 days ago, but has another active sub -> SKIPPED
            4: ((now - timedelta(days=6)).isoformat(), "u4_sub"),
            # 5: expired 6 days ago, already sent for this trigger_ref -> SKIPPED
            5: ((now - timedelta(days=6)).isoformat(), "u5_sub"),
            # 6: expired 6 days ago, sent another winback 10 days ago (< 30d cooldown) -> SKIPPED
            6: ((now - timedelta(days=6)).isoformat(), "u6_sub"),
            # 99: banned -> SKIPPED
            99: ((now - timedelta(days=6)).isoformat(), "u99_sub"),
        },
        "test_users": [
            # 10: tested 50h ago, never bought -> ELIGIBLE
            (10, (now - timedelta(hours=50)).isoformat()),
            # 11: tested 20h ago (< 48h) -> NOT YET
            (11, (now - timedelta(hours=20)).isoformat()),
            # 12: tested 50h ago, already bought -> SKIPPED
            (12, (now - timedelta(hours=50)).isoformat()),
            # 13: tested 50h ago, admin created manual paid sub -> SKIPPED
            (13, (now - timedelta(hours=50)).isoformat()),
            # 14: tested 15 days ago (before enabled_at) -> SKIPPED
            (14, (now - timedelta(days=15)).isoformat()),
        ],
        "paid_buyer_ids": {12},
        "recent_logs": {
            (5, "expired"): (
                (now - timedelta(days=40)).isoformat(),
                {(now - timedelta(days=6)).isoformat()},
            ),
            (6, "expired"): (
                (now - timedelta(days=10)).isoformat(),
                {(now - timedelta(days=60)).isoformat()},
            ),
        },
    }

    targets = select_winback_targets(
        cfg=cfg,
        candidates=candidates,
        non_expired_paid_users={4},
        all_paid_panel_users={4, 13},
        now_dt=now,
        global_discount_blocks_coupons=False,
    )
    assert [(t[0], t[1]) for t in targets] == [(1, "expired"), (10, "test")]

    # Blocked during non-stackable global festival discount
    assert (
        select_winback_targets(
            cfg=cfg,
            candidates=candidates,
            non_expired_paid_users={4},
            all_paid_panel_users={4, 13},
            now_dt=now,
            global_discount_blocks_coupons=True,
        )
        == []
    )

    rendered = format_winback_message(
        "کد {code} با {discount} برای {hours} ساعت {stray_brace}",
        code="WB-ABC123",
        discount_type="fixed",
        amount=25000,
        validity_hours=24,
    )
    assert "WB-ABC123" in rendered
    assert "25,000 تومان" in rendered
    assert "۲۴" in rendered
    assert "{stray_brace}" in rendered


async def _test_winback_db_flow() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        orig_path = database.DB_PATH
        orig_db = database._db
        database.DB_PATH = tmp.name
        database._db = None
        try:
            await database.init_db()
            conn = await database.get_db()
            await conn.execute(
                "INSERT INTO users (tg_id, test_used, last_test_at, is_banned) VALUES (?, ?, ?, ?)",
                (501, 1, "2026-06-10T10:00:00+00:00", 0),
            )
            await conn.commit()

            cfg = await get_winback_config()
            assert cfg["enabled"] is False
            assert cfg["expired"]["enabled_at"] is None

            cfg["enabled"] = True
            saved = await set_winback_config(cfg)
            assert saved["enabled"] is True
            assert saved["expired"]["enabled_at"] is not None
            assert saved["test"]["enabled_at"] is not None

            # INSERT OR IGNORE preserves earliest expiry timestamp
            await record_winback_expired_user(
                501, "2026-06-01T00:00:00+00:00", "u501_a"
            )
            await record_winback_expired_user(
                501, "2026-06-05T00:00:00+00:00", "u501_b"
            )
            cand = await get_winback_candidates_data()
            assert cand["tracked_expired"][501][0] == "2026-06-01T00:00:00+00:00"

            await clear_winback_expired_users({501})
            cand2 = await get_winback_candidates_data()
            assert 501 not in cand2["tracked_expired"]

            # Create active & old-expired winback codes + validate user lock
            now_dt = datetime.now(timezone.utc)
            ok = await create_discount_code(
                "WB-ACTIVE",
                15,
                max_uses=1,
                rules={
                    "discount_type": "percent",
                    "amount": 15,
                    "max_uses_per_user": 1,
                    "expires_at": (now_dt + timedelta(hours=24)).isoformat(),
                    "allowed_users": ["501"],
                    "order_type": "all",
                    "source": "winback",
                    "winback_scenario": "expired",
                },
            )
            assert ok
            await record_winback_log(501, "expired", "WB-ACTIVE", "ref1")

            # Allowed user passes; other user rejected
            valid_owner, _, _ = await validate_discount_code("WB-ACTIVE", tg_id=501)
            valid_other, _, _ = await validate_discount_code("WB-ACTIVE", tg_id=999)
            assert valid_owner is True
            assert valid_other is False

            # Old unused expired code gets cleaned up
            await create_discount_code(
                "WB-OLDEXP",
                15,
                max_uses=1,
                rules={
                    "discount_type": "percent",
                    "amount": 15,
                    "expires_at": (now_dt - timedelta(days=10)).isoformat(),
                    "allowed_users": ["501"],
                    "source": "winback",
                    "winback_scenario": "test",
                },
            )
            removed = await cleanup_expired_winback_codes(grace_days=7)
            assert removed == 1

            wb_list = await list_winback_discount_codes()
            assert [c["code"] for c in wb_list] == ["WB-ACTIVE"]

            stats = await get_winback_stats()
            assert stats["expired_sent"] == 1
            assert stats["expired_used"] == 0
            assert stats["active_codes"] == 1
        finally:
            await database.close_db()
            database.DB_PATH = orig_path
            database._db = orig_db


if __name__ == "__main__":
    test_select_winback_targets_rules()
    asyncio.run(_test_winback_db_flow())
    print("OK")
