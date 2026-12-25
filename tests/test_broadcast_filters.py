from __future__ import annotations

import asyncio
import tempfile

import db.database as database
from db.models import get_broadcast_user_data
from handlers.admin_broadcast import _build_broadcast_segments


def test_broadcast_segments_classification() -> None:
    now_ms = 1_700_000_000_000
    all_user_ids = [1, 2, 3, 4, 5, 6, 7, 8, 9]
    test_used_ids = {3, 4, 5, 8}
    # User 3 bought & auto-deleted; User 4 bought & still active; User 9 only topped up wallet (not in paid_buyer_ids)
    paid_buyer_ids = {1, 2, 3, 4, 6}
    email_to_tg_id = {"manual_no_tg": 7}

    clients = [
        # 1: active paid on inbound 10 (deduplicated with second sub below)
        {
            "email": "u1_a",
            "tgId": 1,
            "totalGB": 100,
            "up": 10,
            "down": 10,
            "expiryTime": now_ms + 86_400_000,
            "enable": True,
            "inboundIds": [10],
        },
        # 1: also has an expired sub -> must stay in active, NOT expired
        {
            "email": "u1_old",
            "tgId": 1,
            "totalGB": 100,
            "up": 100,
            "down": 0,
            "expiryTime": now_ms + 86_400_000,
            "enable": True,
            "inboundIds": [10, 20],
        },
        # 2: time-expired paid sub on panel
        {
            "email": "u2_exp",
            "tgId": 2,
            "totalGB": 100,
            "up": 10,
            "down": 0,
            "expiryTime": now_ms - 1000,
            "enable": True,
            "inboundIds": [20],
        },
        # 4: start-on-first-use (expiryTime < 0) -> active on inbound 20
        {
            "email": "u4_first_use",
            "tgId": 4,
            "totalGB": 50,
            "up": 0,
            "down": 0,
            "expiryTime": -30 * 86_400_000,
            "enable": True,
            "inboundIds": [20],
        },
        # 5: active test sub only -> must be test_only, NOT active and NOT in inbound 10
        {
            "email": "u5_test",
            "tgId": 5,
            "totalGB": 5,
            "up": 1,
            "down": 0,
            "expiryTime": now_ms + 86_400_000,
            "enable": True,
            "inboundIds": [10],
        },
        # 6: suspended (enable=False) but not expired -> neither active nor expired
        {
            "email": "u6_suspended",
            "tgId": 6,
            "totalGB": 100,
            "up": 10,
            "down": 0,
            "expiryTime": now_ms + 86_400_000,
            "enable": False,
            "inboundIds": [10],
        },
        # 7: tgId=0 resolved via email_to_tg_id -> active on inbound 10 & 20
        {
            "email": "manual_no_tg",
            "tgId": 0,
            "totalGB": 0,
            "up": 500,
            "down": 500,
            "expiryTime": 0,
            "enable": True,
            "inboundIds": [10, 20],
        },
        # 8: had test_used=1 AND admin manually created paid sub without invoice -> active, NOT test_only
        {
            "email": "u8_manual_paid",
            "tgId": 8,
            "totalGB": 50,
            "up": 0,
            "down": 0,
            "expiryTime": now_ms + 86_400_000,
            "enable": True,
            "inboundIds": [10],
        },
        # 999: banned / unknown user -> ignored everywhere
        {
            "email": "banned_u",
            "tgId": 999,
            "totalGB": 100,
            "up": 0,
            "down": 0,
            "expiryTime": now_ms + 86_400_000,
            "enable": True,
            "inboundIds": [10],
        },
    ]

    inbounds = [
        {"id": 10, "remark": "Germany VLESS"},
        {"id": 20, "remark": "Finland <VIP>"},
        {"id": 30, "remark": "Empty Node"},
    ]

    segments, labels, inbound_options = _build_broadcast_segments(
        all_user_ids=all_user_ids,
        test_used_ids=test_used_ids,
        paid_buyer_ids=paid_buyer_ids,
        email_to_tg_id=email_to_tg_id,
        clients=clients,
        inbounds=inbounds,
        now_ms=now_ms,
    )

    assert segments["all"] == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert segments["active"] == [1, 4, 7, 8]
    # 2 (expired on panel) + 3 (auto-deleted past buyer); excludes 1 (also has active), 4 (active), 6 (suspended)
    assert segments["expired"] == [2, 3]
    # 5 (test only); excludes 3 & 4 (bought) and 8 (manual paid sub)
    assert segments["test_only"] == [5]
    assert segments["inbound:10"] == [1, 7, 8]
    assert segments["inbound:20"] == [4, 7]
    assert segments["inbound:30"] == []
    assert labels["inbound:20"] == "اینباند Finland <VIP>"
    assert inbound_options == [
        (10, "Germany VLESS", 3),
        (20, "Finland <VIP>", 2),
        (30, "Empty Node", 0),
    ]


async def _test_get_broadcast_user_data_sql() -> None:
    with tempfile.NamedTemporaryFile(suffix=".db") as tmp:
        orig_path = database.DB_PATH
        orig_db = database._db
        database.DB_PATH = tmp.name
        database._db = None
        try:
            await database.init_db()
            conn = await database.get_db()
            await conn.executemany(
                "INSERT INTO users (tg_id, test_used, is_banned) VALUES (?, ?, ?)",
                [
                    (101, 0, 0),
                    (102, 1, 0),
                    (103, 0, 1),  # banned
                ],
            )
            await conn.executemany(
                """INSERT INTO invoices
                   (id, tg_id, amount, duration_days, data_gb, status, created_at, expires_at, target_email)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        "INV1",
                        101,
                        50000,
                        30,
                        50,
                        "approved",
                        "2026-01-01",
                        "2026-01-02",
                        "sub_a",
                    ),
                    (
                        "INV2",
                        102,
                        50000,
                        0,
                        0,
                        "approved",
                        "2026-01-01",
                        "2026-01-02",
                        "TOPUP",
                    ),
                    (
                        "INV3",
                        102,
                        50000,
                        30,
                        50,
                        "pending",
                        "2026-01-02",
                        "2026-01-03",
                        "sub_pending",
                    ),
                ],
            )
            await conn.commit()

            all_ids, test_ids, buyer_ids, email_map = await get_broadcast_user_data()
            assert all_ids == [101, 102]
            assert test_ids == {102}
            assert buyer_ids == {101}
            assert email_map["sub_a"] == 101
            assert "TOPUP" not in email_map
        finally:
            await database.close_db()
            database.DB_PATH = orig_path
            database._db = orig_db


if __name__ == "__main__":
    test_broadcast_segments_classification()
    asyncio.run(_test_get_broadcast_user_data_sql())
    print("OK")
