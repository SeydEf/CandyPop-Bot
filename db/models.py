from __future__ import annotations

import json
import logging
import random
import string
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from config import INVOICE_EXPIRY_MINUTES
from db.database import get_db

logger = logging.getLogger(__name__)


async def get_user(tg_id: int) -> dict[str, Any] | None:
    db = await get_db()
    row = await db.execute_fetchall("SELECT * FROM users WHERE tg_id = ?", (tg_id,))
    if row:
        return dict(row[0])
    return None


async def ensure_user(
    tg_id: int,
    username: str | None = None,
    full_name: str | None = None,
) -> None:
    db = await get_db()
    await db.execute(
        """INSERT INTO users (tg_id, username, full_name)
           VALUES (?, ?, ?)
           ON CONFLICT(tg_id) DO UPDATE SET
               username = COALESCE(EXCLUDED.username, users.username),
               full_name = COALESCE(EXCLUDED.full_name, users.full_name)""",
        (tg_id, username, full_name),
    )
    await db.execute(
        "INSERT OR IGNORE INTO wallets (tg_id, balance) VALUES (?, 0)",
        (tg_id,),
    )
    await db.commit()


async def create_user(
    tg_id: int,
    username: str | None,
    full_name: str | None,
    referrer_id: int | None = None,
) -> None:
    await ensure_user(tg_id, username, full_name)
    if referrer_id is not None:
        await ensure_user(referrer_id)
        db = await get_db()
        await db.execute(
            "UPDATE users SET referrer_id = ? WHERE tg_id = ? AND referrer_id IS NULL",
            (referrer_id, tg_id),
        )
        await db.commit()


async def set_test_used(tg_id: int) -> None:
    await ensure_user(tg_id)
    db = await get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "UPDATE users SET test_used = COALESCE(test_used, 0) + 1, last_test_at = ? WHERE tg_id = ?",
        (now_iso, tg_id),
    )
    await db.commit()


async def can_get_test_sub(tg_id: int) -> tuple[bool, int, int]:
    from services.test_sub_config import get_test_sub_config

    await ensure_user(tg_id)
    test_config = await get_test_sub_config()
    cooldown_enabled = test_config.get("cooldown_enabled", True)
    cooldown_days = test_config["cooldown_days"]

    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT test_used, last_test_at FROM users WHERE tg_id = ?", (tg_id,)
    )

    if not rows:
        return True, 0, 0

    user = rows[0]
    last_test_at_str = user["last_test_at"]
    test_used = bool(user["test_used"])

    if not test_used and not last_test_at_str:
        return True, 0, 0

    if not cooldown_enabled:
        return False, -1, -1

    now = datetime.now(timezone.utc)

    if last_test_at_str:
        try:
            last_test_at = datetime.fromisoformat(last_test_at_str)
            if last_test_at.tzinfo is None:
                last_test_at = last_test_at.replace(tzinfo=timezone.utc)
            elapsed_seconds = (now - last_test_at).total_seconds()
            cooldown_seconds = cooldown_days * 86400

            if elapsed_seconds < cooldown_seconds:
                remaining_sec = cooldown_seconds - elapsed_seconds
                days = int(remaining_sec // 86400)
                hours = int((remaining_sec % 86400) // 3600)
                return False, days, hours
            else:
                return True, 0, 0
        except Exception:
            return False, cooldown_days, 0

    return False, cooldown_days, 0


async def is_test_used(tg_id: int) -> bool:
    can_claim, _, _ = await can_get_test_sub(tg_id)
    return not can_claim


async def reset_all_test_subs() -> int:
    db = await get_db()
    cursor = await db.execute("UPDATE users SET test_used = 0, last_test_at = NULL")
    await db.commit()
    return cursor.rowcount


async def reset_user_test_sub(tg_id: int) -> bool:
    db = await get_db()
    cursor = await db.execute(
        "UPDATE users SET test_used = 0, last_test_at = NULL WHERE tg_id = ?",
        (tg_id,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_test_sub_statistics() -> dict[str, int]:
    db = await get_db()
    row_sum = await db.execute_fetchall(
        "SELECT COALESCE(SUM(test_used), 0) as total_tests, COUNT(*) as total_users FROM users WHERE test_used > 0"
    )
    total_tests = row_sum[0]["total_tests"] if row_sum else 0
    total_users = row_sum[0]["total_users"] if row_sum else 0

    row_today = await db.execute_fetchall(
        "SELECT COUNT(*) as count FROM users WHERE last_test_at IS NOT NULL AND date(last_test_at) = date('now')"
    )
    today_count = row_today[0]["count"] if row_today else 0

    row_yesterday = await db.execute_fetchall(
        "SELECT COUNT(*) as count FROM users WHERE last_test_at IS NOT NULL AND date(last_test_at) = date('now', '-1 day')"
    )
    yesterday_count = row_yesterday[0]["count"] if row_yesterday else 0

    row_7d = await db.execute_fetchall(
        "SELECT COUNT(*) as count FROM users WHERE last_test_at IS NOT NULL AND last_test_at >= datetime('now', '-7 days')"
    )
    last_7d_count = row_7d[0]["count"] if row_7d else 0

    row_30d = await db.execute_fetchall(
        "SELECT COUNT(*) as count FROM users WHERE last_test_at IS NOT NULL AND last_test_at >= datetime('now', '-30 days')"
    )
    last_30d_count = row_30d[0]["count"] if row_30d else 0

    return {
        "today": today_count,
        "yesterday": yesterday_count,
        "last_7_days": last_7d_count,
        "last_30_days": last_30d_count,
        "total_tests": total_tests,
        "total_users": total_users,
    }


async def get_recent_test_sub_users(limit: int = 10) -> list[dict[str, Any]]:
    db = await get_db()
    rows = await db.execute_fetchall(
        """
        SELECT tg_id, username, full_name, test_used, last_test_at
        FROM users
        WHERE last_test_at IS NOT NULL
        ORDER BY last_test_at DESC
        LIMIT ?
        """,
        (limit,),
    )
    return [dict(r) for r in rows]


async def get_balance(tg_id: int) -> int:
    await ensure_user(tg_id)
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT balance FROM wallets WHERE tg_id = ?", (tg_id,)
    )
    if rows:
        return rows[0]["balance"]
    return 0


async def credit_wallet(tg_id: int, amount: int) -> int:
    await ensure_user(tg_id)
    db = await get_db()
    await db.execute(
        "UPDATE wallets SET balance = balance + ? WHERE tg_id = ?",
        (amount, tg_id),
    )
    await db.commit()
    return await get_balance(tg_id)


async def debit_wallet(tg_id: int, amount: int) -> int:
    await ensure_user(tg_id)
    balance = await get_balance(tg_id)
    if balance < amount:
        raise ValueError("Insufficient balance")
    db = await get_db()
    await db.execute(
        "UPDATE wallets SET balance = balance - ? WHERE tg_id = ?",
        (amount, tg_id),
    )
    await db.commit()
    return await get_balance(tg_id)


async def create_invoice(
    tg_id: int,
    amount: int,
    duration_days: int,
    data_gb: int,
    users_count: int = 1,
    target_email: str | None = None,
    payment_method: str = "card",
    discount_code: str | None = None,
    original_amount: int | None = None,
    expiry_minutes: int | None = None,
) -> dict[str, Any]:
    await ensure_user(tg_id)
    db = await get_db()
    invoice_id = uuid4().hex[:12].upper()
    now = datetime.now(timezone.utc)
    if expiry_minutes is None:
        receipt_cfg = await get_receipt_config()
        expiry_minutes = receipt_cfg.get("expiry_minutes", INVOICE_EXPIRY_MINUTES)
    expires_at = now + timedelta(minutes=expiry_minutes)

    await db.execute(
        """INSERT INTO invoices (id, tg_id, amount, duration_days, data_gb, users_count, target_email, payment_method, discount_code, original_amount, status, created_at, expires_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
        (
            invoice_id,
            tg_id,
            amount,
            duration_days,
            data_gb,
            users_count,
            target_email,
            payment_method,
            discount_code,
            original_amount if original_amount is not None else amount,
            now.isoformat(),
            expires_at.isoformat(),
        ),
    )
    await db.commit()
    return {
        "id": invoice_id,
        "tg_id": tg_id,
        "amount": amount,
        "duration_days": duration_days,
        "data_gb": data_gb,
        "users_count": users_count,
        "target_email": target_email,
        "payment_method": payment_method,
        "discount_code": discount_code,
        "original_amount": original_amount if original_amount is not None else amount,
        "status": "pending",
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
    }


async def get_invoice(invoice_id: str) -> dict[str, Any] | None:
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT * FROM invoices WHERE id = ?", (invoice_id,)
    )
    if rows:
        return dict(rows[0])
    return None


async def update_invoice_status(
    invoice_id: str,
    status: str,
    processed_at: str | None = None,
    processed_by: int | None = None,
    processed_by_name: str | None = None,
    clear_processed: bool = False,
) -> None:
    db = await get_db()
    if clear_processed:
        await db.execute(
            """
            UPDATE invoices
            SET status = ?, processed_at = NULL, processed_by = NULL, processed_by_name = NULL
            WHERE id = ?
            """,
            (status, invoice_id),
        )
    elif (
        processed_at is not None
        or processed_by is not None
        or processed_by_name is not None
    ):
        await db.execute(
            """
            UPDATE invoices
            SET status = ?, processed_at = ?, processed_by = ?, processed_by_name = ?
            WHERE id = ?
            """,
            (status, processed_at, processed_by, processed_by_name, invoice_id),
        )
    else:
        await db.execute(
            "UPDATE invoices SET status = ? WHERE id = ?", (status, invoice_id)
        )
    await db.commit()


async def set_invoice_receipt(
    invoice_id: str,
    file_id: str | None = None,
    text: str | None = None,
) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE invoices SET receipt_file_id = ?, receipt_text = ? WHERE id = ?",
        (file_id, text, invoice_id),
    )
    await db.commit()


async def set_invoice_message_id(invoice_id: str, message_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE invoices SET message_id = ? WHERE id = ?",
        (message_id, invoice_id),
    )
    await db.commit()


async def set_invoice_user_message_id(invoice_id: str, message_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE invoices SET user_message_id = ?, message_id = COALESCE(message_id, ?) WHERE id = ?",
        (message_id, message_id, invoice_id),
    )
    await db.commit()


async def set_invoice_admin_message_id(invoice_id: str, message_id: int) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE invoices SET admin_message_id = ? WHERE id = ?",
        (message_id, invoice_id),
    )
    await db.commit()


async def get_pending_invoices_by_user(tg_id: int) -> list[dict[str, Any]]:
    await ensure_user(tg_id)
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT * FROM invoices WHERE tg_id = ? AND status = 'pending' ORDER BY created_at DESC",
        (tg_id,),
    )
    return [dict(r) for r in rows]


async def get_user_invoices_paginated(
    tg_id: int, offset: int = 0, limit: int = 5
) -> tuple[list[dict[str, Any]], int]:
    await ensure_user(tg_id)
    db = await get_db()
    await expire_old_invoices()

    count_rows = await db.execute_fetchall(
        "SELECT COUNT(*) as cnt FROM invoices WHERE tg_id = ?", (tg_id,)
    )
    total_count = count_rows[0]["cnt"] if count_rows else 0

    rows = await db.execute_fetchall(
        "SELECT * FROM invoices WHERE tg_id = ? ORDER BY created_at DESC LIMIT ? OFFSET ?",
        (tg_id, limit, offset),
    )
    return [dict(r) for r in rows], total_count


async def get_user_purchase_summary(tg_id: int) -> dict[str, Any]:
    await ensure_user(tg_id)
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT COUNT(*) as cnt, COALESCE(SUM(amount), 0) as total_spent FROM invoices WHERE tg_id = ? AND status = 'approved'",
        (tg_id,),
    )
    if rows:
        return {
            "approved_count": rows[0]["cnt"],
            "total_spent": rows[0]["total_spent"],
        }
    return {"approved_count": 0, "total_spent": 0}


async def expire_old_invoices() -> int:
    db = await get_db()
    now = datetime.now(timezone.utc).isoformat()
    cursor = await db.execute(
        "UPDATE invoices SET status = 'expired' WHERE status = 'pending' AND receipt_file_id IS NULL AND receipt_text IS NULL AND expires_at <= ?",
        (now,),
    )
    await db.commit()
    return cursor.rowcount


async def get_all_invoices_paginated(
    status_filter: str = "all",
    page: int = 0,
    page_size: int = 5,
    search_query: str | None = None,
) -> tuple[list[dict[str, Any]], int, int]:
    import math

    db = await get_db()
    await expire_old_invoices()

    conditions: list[str] = []
    params: list[Any] = []

    if status_filter == "approved":
        conditions.append("i.status = 'approved'")
    elif status_filter == "pending":
        conditions.append("i.status IN ('pending', 'under_review')")
    elif status_filter in ("rejected", "expired", "cancelled"):
        conditions.append("i.status = ?")
        params.append(status_filter)

    if search_query and search_query.strip():
        from utils.formatting import persian_to_english_digits

        cleaned_q = persian_to_english_digits(search_query.strip()).lstrip("@")
        like_term = f"%{cleaned_q}%"
        search_cond = (
            "("
            "i.id LIKE ? OR "
            "CAST(i.tg_id AS TEXT) LIKE ? OR "
            "u.username LIKE ? OR "
            "u.full_name LIKE ? OR "
            "i.target_email LIKE ? OR "
            "i.receipt_text LIKE ? OR "
            "i.discount_code LIKE ? OR "
            "CAST(i.amount AS TEXT) LIKE ? OR "
            "i.payment_method LIKE ?"
            ")"
        )
        conditions.append(search_cond)
        params.extend([like_term] * 9)

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    count_query = f"""
        SELECT COUNT(*) as cnt
        FROM invoices i
        LEFT JOIN users u ON i.tg_id = u.tg_id
        {where_clause}
    """
    count_rows = await db.execute_fetchall(count_query, tuple(params))
    total_invoices = count_rows[0]["cnt"] if count_rows else 0

    total_pages = (
        max(1, math.ceil(total_invoices / page_size)) if total_invoices > 0 else 1
    )
    safe_page = max(0, min(page, total_pages - 1))
    offset = safe_page * page_size

    select_query = f"""
        SELECT 
            i.*,
            u.username,
            u.full_name
        FROM invoices i
        LEFT JOIN users u ON i.tg_id = u.tg_id
        {where_clause}
        ORDER BY i.created_at DESC
        LIMIT ? OFFSET ?
    """
    fetch_params = list(params) + [page_size, offset]
    rows = await db.execute_fetchall(select_query, tuple(fetch_params))

    return [dict(r) for r in rows], total_invoices, total_pages


async def get_invoice_details(invoice_id: str) -> dict[str, Any] | None:
    db = await get_db()
    await expire_old_invoices()
    rows = await db.execute_fetchall(
        """
        SELECT 
            i.*,
            u.username,
            u.full_name
        FROM invoices i
        LEFT JOIN users u ON i.tg_id = u.tg_id
        WHERE i.id = ?
        """,
        (invoice_id,),
    )
    return dict(rows[0]) if rows else None


async def delete_invoice(invoice_id: str) -> bool:
    db = await get_db()
    await db.execute(
        "DELETE FROM bank_sms_transactions WHERE invoice_id = ?", (invoice_id,)
    )
    await db.execute(
        "DELETE FROM reserved_renewals WHERE invoice_id = ? AND status = 'pending'",
        (invoice_id,),
    )
    cursor = await db.execute("DELETE FROM invoices WHERE id = ?", (invoice_id,))
    await db.commit()
    return cursor.rowcount > 0


async def create_referral(referrer_tg_id: int, referred_tg_id: int) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR IGNORE INTO referrals (referrer_tg_id, referred_tg_id) VALUES (?, ?)",
        (referrer_tg_id, referred_tg_id),
    )
    await db.commit()


async def get_setting(key: str, default: str | None = None) -> str | None:
    db = await get_db()
    rows = await db.execute_fetchall("SELECT value FROM settings WHERE key = ?", (key,))
    if rows:
        return rows[0]["value"]
    return default


async def set_setting(key: str, value: str) -> None:
    db = await get_db()
    await db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value",
        (key, value),
    )
    await db.commit()


async def get_start_message_config() -> dict[str, Any]:
    enabled_val = await get_setting("start_message_enabled", "0")
    target_val = await get_setting("start_message_target", "all")
    msg_json = await get_setting("start_message_data", "")
    message_data = None
    if msg_json:
        try:
            message_data = json.loads(msg_json)
        except Exception:
            message_data = None

    return {
        "enabled": enabled_val == "1",
        "target": target_val,
        "message_data": message_data,
    }


async def set_start_message_config(
    enabled: bool | None = None,
    target: str | None = None,
    message_data: dict[str, Any] | None = None,
) -> None:
    if enabled is not None:
        await set_setting("start_message_enabled", "1" if enabled else "0")
    if target is not None:
        await set_setting("start_message_target", target)
    if message_data is not None:
        await set_setting(
            "start_message_data", json.dumps(message_data, ensure_ascii=False)
        )


async def delete_start_message() -> None:
    await set_setting("start_message_enabled", "0")
    await set_setting("start_message_data", "")


async def get_sub_final_note_config() -> dict[str, Any]:
    enabled_val = await get_setting("sub_final_note_enabled", "1")
    text_val = await get_setting("sub_final_note_text", "") or ""
    return {
        "enabled": enabled_val == "1",
        "text": text_val,
    }


async def set_sub_final_note_config(
    enabled: bool | None = None,
    text: str | None = None,
) -> None:
    if enabled is not None:
        await set_setting("sub_final_note_enabled", "1" if enabled else "0")
    if text is not None:
        await set_setting("sub_final_note_text", text)


async def get_sub_final_attachment() -> str:
    cfg = await get_sub_final_note_config()
    if cfg["enabled"] and cfg["text"].strip():
        return f"\n\n{cfg['text'].strip()}"
    return ""


async def get_pricing_display_config() -> dict[str, Any]:
    enabled_val = await get_setting("pricing_section_enabled", "1")
    hide_btn_val = await get_setting("pricing_hide_button", "0")
    mode_val = await get_setting("pricing_display_mode", "default")
    custom_text = await get_setting("pricing_custom_text", "")
    photo_file_id = await get_setting("pricing_custom_photo", "")

    return {
        "enabled": enabled_val == "1",
        "hide_button": hide_btn_val == "1",
        "mode": mode_val,
        "custom_text": custom_text,
        "photo_file_id": photo_file_id,
    }


async def set_pricing_display_config(
    enabled: bool | None = None,
    hide_button: bool | None = None,
    mode: str | None = None,
    custom_text: str | None = None,
    photo_file_id: str | None = None,
) -> None:
    if enabled is not None:
        await set_setting("pricing_section_enabled", "1" if enabled else "0")
    if hide_button is not None:
        await set_setting("pricing_hide_button", "1" if hide_button else "0")
        try:
            from keyboards.reply_kb import set_pricing_button_hidden_cache

            set_pricing_button_hidden_cache(hide_button)
        except Exception:
            pass
    if mode is not None:
        await set_setting("pricing_display_mode", mode)
    if custom_text is not None:
        await set_setting("pricing_custom_text", custom_text)
    if photo_file_id is not None:
        await set_setting("pricing_custom_photo", photo_file_id)


async def reset_pricing_display_config() -> None:
    await set_setting("pricing_display_mode", "default")
    await set_setting("pricing_custom_text", "")
    await set_setting("pricing_custom_photo", "")


async def get_start_first_use_config() -> bool:
    val = await get_setting("start_first_use_enabled", "1")
    return val == "1"


async def set_start_first_use_config(enabled: bool) -> None:
    await set_setting("start_first_use_enabled", "1" if enabled else "0")


async def get_channel_lock_config() -> dict[str, Any]:
    from config import CHANNEL_ID, CHANNEL_LINK

    enabled_val = await get_setting("channel_lock_enabled", "1")
    mode_val = await get_setting("channel_lock_mode", "on_start")
    channel_id_val = await get_setting("channel_lock_id", "")
    channel_link_val = await get_setting("channel_lock_link", "")

    eff_id = channel_id_val.strip() if channel_id_val.strip() else CHANNEL_ID
    eff_link = channel_link_val.strip() if channel_link_val.strip() else CHANNEL_LINK

    return {
        "enabled": enabled_val == "1" and bool(eff_id),
        "raw_enabled": enabled_val == "1",
        "mode": (mode_val if mode_val in ("on_start", "on_action") else "on_start"),
        "channel_id": eff_id,
        "channel_link": eff_link,
        "custom_id": channel_id_val,
        "custom_link": channel_link_val,
    }


async def set_channel_lock_config(
    enabled: bool | None = None,
    mode: str | None = None,
    channel_id: str | None = None,
    channel_link: str | None = None,
) -> None:
    if enabled is not None:
        await set_setting("channel_lock_enabled", "1" if enabled else "0")
    if mode is not None:
        await set_setting("channel_lock_mode", mode)
    if channel_id is not None:
        await set_setting("channel_lock_id", channel_id.strip())
    if channel_link is not None:
        await set_setting("channel_lock_link", channel_link.strip())


async def reset_channel_lock_config() -> None:
    await set_setting("channel_lock_enabled", "1")
    await set_setting("channel_lock_mode", "on_start")
    await set_setting("channel_lock_id", "")
    await set_setting("channel_lock_link", "")


DEFAULT_CHANNEL_MEDIA_TYPES: dict[str, bool] = {
    "text": True,
    "photo": True,
    "video": True,
    "document": True,
    "audio": True,
}

DEFAULT_CHANNEL_TEMPLATE: dict[str, str] = {
    "id": "tpl_default",
    "title": "قالب پیش‌فرض امضا",
    "text": "📢 کانال رسمی: {channel_link}\n🤖 ربات خرید اشتراک: @{bot_username}",
}

DEFAULT_CHANNEL_AUTO_BUTTONS: list[list[dict[str, str]]] = [
    [
        {"text": "🛒 خرید اشتراک", "type": "smart_buy", "value": ""},
        {"text": "🎁 تست رایگان", "type": "smart_test", "value": ""},
    ]
]


async def get_channel_posts_config() -> dict[str, Any]:
    enabled_val = await get_setting("channel_posts_auto_caption_enabled", "1")
    position_mode_val = await get_setting("channel_posts_position_mode", "append")
    action_mode_val = await get_setting("channel_posts_action_mode", "repost")
    media_types_raw = await get_setting("channel_posts_media_types", "")
    auto_buttons_enabled_val = await get_setting(
        "channel_posts_auto_buttons_enabled", "0"
    )
    active_template_id = await get_setting(
        "channel_posts_active_template_id", "tpl_default"
    )
    disable_preview_val = await get_setting(
        "channel_posts_disable_web_page_preview", "1"
    )

    if media_types_raw:
        try:
            media_types = json.loads(media_types_raw)
            media_types = {**DEFAULT_CHANNEL_MEDIA_TYPES, **media_types}
        except Exception:
            media_types = dict(DEFAULT_CHANNEL_MEDIA_TYPES)
    else:
        media_types = dict(DEFAULT_CHANNEL_MEDIA_TYPES)

    return {
        "auto_caption_enabled": enabled_val == "1",
        "position_mode": (
            position_mode_val
            if position_mode_val in ("append", "prepend", "replace")
            else "append"
        ),
        "action_mode": (
            action_mode_val if action_mode_val in ("repost", "edit") else "repost"
        ),
        "media_types": media_types,
        "auto_buttons_enabled": auto_buttons_enabled_val == "1",
        "active_template_id": active_template_id,
        "disable_web_page_preview": disable_preview_val == "1",
    }


async def set_channel_posts_config(
    auto_caption_enabled: bool | None = None,
    position_mode: str | None = None,
    action_mode: str | None = None,
    media_types: dict[str, bool] | None = None,
    auto_buttons_enabled: bool | None = None,
    active_template_id: str | None = None,
    disable_web_page_preview: bool | None = None,
) -> None:
    if auto_caption_enabled is not None:
        await set_setting(
            "channel_posts_auto_caption_enabled", "1" if auto_caption_enabled else "0"
        )
    if position_mode is not None:
        await set_setting("channel_posts_position_mode", position_mode)
    if action_mode is not None:
        await set_setting("channel_posts_action_mode", action_mode)
    if media_types is not None:
        await set_setting(
            "channel_posts_media_types",
            json.dumps(media_types, ensure_ascii=False),
        )
    if auto_buttons_enabled is not None:
        await set_setting(
            "channel_posts_auto_buttons_enabled",
            "1" if auto_buttons_enabled else "0",
        )
    if active_template_id is not None:
        await set_setting("channel_posts_active_template_id", active_template_id)
    if disable_web_page_preview is not None:
        await set_setting(
            "channel_posts_disable_web_page_preview",
            "1" if disable_web_page_preview else "0",
        )


async def reset_channel_posts_config() -> None:
    await set_setting("channel_posts_auto_caption_enabled", "1")
    await set_setting("channel_posts_position_mode", "append")
    await set_setting("channel_posts_action_mode", "repost")
    await set_setting(
        "channel_posts_media_types",
        json.dumps(DEFAULT_CHANNEL_MEDIA_TYPES, ensure_ascii=False),
    )
    await set_setting("channel_posts_auto_buttons_enabled", "0")
    await set_setting("channel_posts_active_template_id", "tpl_default")
    await set_setting("channel_posts_disable_web_page_preview", "1")
    await set_setting(
        "channel_posts_templates",
        json.dumps([DEFAULT_CHANNEL_TEMPLATE], ensure_ascii=False),
    )
    await set_setting(
        "channel_posts_auto_buttons",
        json.dumps(DEFAULT_CHANNEL_AUTO_BUTTONS, ensure_ascii=False),
    )


async def get_channel_templates() -> list[dict[str, Any]]:
    raw = await get_setting("channel_posts_templates", "")
    if not raw:
        return [dict(DEFAULT_CHANNEL_TEMPLATE)]
    try:
        data = json.loads(raw)
        if isinstance(data, list) and data:
            return data
    except Exception:
        pass
    return [dict(DEFAULT_CHANNEL_TEMPLATE)]


async def save_channel_template(
    template_id: str, title: str, text: str
) -> list[dict[str, Any]]:
    templates = await get_channel_templates()
    found = False
    for t in templates:
        if t.get("id") == template_id:
            t["title"] = title
            t["text"] = text
            found = True
            break
    if not found:
        templates.append({"id": template_id, "title": title, "text": text})
    await set_setting(
        "channel_posts_templates", json.dumps(templates, ensure_ascii=False)
    )
    return templates


async def delete_channel_template(template_id: str) -> list[dict[str, Any]]:
    templates = await get_channel_templates()
    if len(templates) <= 1:
        return templates
    templates = [t for t in templates if t.get("id") != template_id]
    await set_setting(
        "channel_posts_templates", json.dumps(templates, ensure_ascii=False)
    )
    cfg = await get_channel_posts_config()
    if cfg["active_template_id"] == template_id and templates:
        await set_setting("channel_posts_active_template_id", templates[0]["id"])
    return templates


async def set_active_channel_template(template_id: str) -> None:
    await set_channel_posts_config(active_template_id=template_id)


async def get_active_channel_template() -> dict[str, Any]:
    templates = await get_channel_templates()
    cfg = await get_channel_posts_config()
    active_id = cfg["active_template_id"]
    for tpl in templates:
        if tpl.get("id") == active_id:
            return tpl
    return templates[0] if templates else dict(DEFAULT_CHANNEL_TEMPLATE)


async def get_channel_auto_buttons() -> list[list[dict[str, str]]]:
    raw = await get_setting("channel_posts_auto_buttons", "")
    if not raw:
        return [list(r) for r in DEFAULT_CHANNEL_AUTO_BUTTONS]
    try:
        data = json.loads(raw)
        if isinstance(data, list):
            return data
    except Exception:
        pass
    return [list(r) for r in DEFAULT_CHANNEL_AUTO_BUTTONS]


async def set_channel_auto_buttons(buttons: list[list[dict[str, str]]]) -> None:
    await set_setting(
        "channel_posts_auto_buttons", json.dumps(buttons, ensure_ascii=False)
    )


async def get_referral_config() -> dict[str, Any]:
    enabled_val = await get_setting("referral_enabled", "1")
    percent_val = await get_setting("referral_commission_percent", "10")
    return {
        "enabled": enabled_val == "1",
        "percent": int(percent_val) if percent_val and percent_val.isdigit() else 10,
    }


async def set_referral_config(
    enabled: bool | None = None, percent: int | None = None
) -> None:
    if enabled is not None:
        await set_setting("referral_enabled", "1" if enabled else "0")
    if percent is not None:
        await set_setting("referral_commission_percent", str(percent))


async def get_referral_stats(tg_id: int) -> dict[str, Any]:
    db = await get_db()
    cursor = await db.execute(
        "SELECT COUNT(*) as count FROM users WHERE referrer_id = ?", (tg_id,)
    )
    row = await cursor.fetchone()
    invited_count = row["count"] if row else 0

    return {
        "invited_count": invited_count,
    }


async def process_referral_commission(
    buyer_tg_id: int, amount: int, bot: Any | None = None
) -> int:
    config = await get_referral_config()
    if not config["enabled"] or amount <= 0:
        return 0

    buyer = await get_user(buyer_tg_id)
    if not buyer:
        return 0

    referrer_id = buyer.get("referrer_id")
    if not referrer_id or referrer_id == buyer_tg_id:
        return 0

    percent = config["percent"]
    commission = int(round(amount * percent / 100))
    if commission <= 0:
        return 0

    new_balance = await credit_wallet(referrer_id, commission)

    if bot:
        try:
            from utils.formatting import format_price, to_persian_digits

            notify_text = (
                f"🎉 <b>یِس! پول پورسانت واریز شد!</b>\n\n"
                f"💸 <b>مبلغ پاداش ({to_persian_digits(percent)}٪):</b> +{format_price(commission)}\n"
                f"💰 <b>موجودی جدید کیف پول:</b> {format_price(new_balance)}\n\n"
                f"🔥 <i>دوستت ازت خرید کرد و تو پول گرفتی! همینجوری ادامه بده!</i>"
            )
            await bot.send_message(
                chat_id=referrer_id, text=notify_text, parse_mode="HTML"
            )
        except Exception:
            pass

    return commission


async def get_active_inbound_ids() -> list[int]:
    from config import INBOUND_IDS

    val = await get_setting("active_inbound_ids")
    if not val or not val.strip():
        return INBOUND_IDS

    try:
        ids = [int(x.strip()) for x in val.split(",") if x.strip()]
        return ids if ids else INBOUND_IDS
    except ValueError:
        return INBOUND_IDS


async def set_active_inbound_ids(inbound_ids: list[int]) -> None:
    str_val = ",".join(str(i) for i in sorted(set(inbound_ids)))
    await set_setting("active_inbound_ids", str_val)


async def toggle_assigned_inbound_id(inbound_id: int) -> list[int]:
    current_ids = set(await get_active_inbound_ids())
    if inbound_id in current_ids:
        current_ids.remove(inbound_id)
    else:
        current_ids.add(inbound_id)

    new_list = sorted(current_ids)
    await set_active_inbound_ids(new_list)
    return new_list


async def get_active_client_group() -> str:
    return await get_setting("active_client_group", "") or ""


async def set_active_client_group(group_name: str) -> None:
    await set_setting("active_client_group", group_name)


async def search_users(query: str) -> list[dict[str, Any]]:
    clean_q = query.strip().lstrip("@").lower()
    db = await get_db()

    rows = []
    if clean_q.isdigit():
        tg_id = int(clean_q)
        r = await db.execute_fetchall(
            "SELECT * FROM users WHERE tg_id = ? OR username LIKE ? OR full_name LIKE ?",
            (tg_id, f"%{clean_q}%", f"%{clean_q}%"),
        )
        rows.extend(r)
    else:
        r = await db.execute_fetchall(
            "SELECT * FROM users WHERE username LIKE ? OR full_name LIKE ?",
            (f"%{clean_q}%", f"%{clean_q}%"),
        )
        rows.extend(r)

    seen = set()
    unique_users = []
    for row in rows:
        d = dict(row)
        if d["tg_id"] not in seen:
            seen.add(d["tg_id"])
            unique_users.append(d)

    return unique_users


async def get_users_paginated(
    page: int = 0, page_size: int = 5
) -> tuple[list[dict[str, Any]], int, int]:
    import math

    db = await get_db()
    async with db.execute("SELECT COUNT(*) FROM users") as c:
        row = await c.fetchone()
        total_users = row[0] if row else 0

    total_pages = max(1, math.ceil(total_users / page_size)) if total_users > 0 else 1
    safe_page = max(0, min(page, total_pages - 1))
    offset = safe_page * page_size

    rows = await db.execute_fetchall(
        """
        SELECT 
            u.tg_id, 
            u.username, 
            u.full_name, 
            u.joined_at, 
            u.test_used, 
            COALESCE(w.balance, 0) as balance,
            COALESCE(SUM(CASE WHEN i.status = 'approved' THEN i.amount ELSE 0 END), 0) as total_paid,
            COUNT(CASE WHEN i.status = 'approved' THEN 1 END) as paid_count
        FROM users u
        LEFT JOIN wallets w ON u.tg_id = w.tg_id
        LEFT JOIN invoices i ON u.tg_id = i.tg_id
        GROUP BY u.tg_id
        ORDER BY u.joined_at DESC
        LIMIT ? OFFSET ?
        """,
        (page_size, offset),
    )

    return [dict(r) for r in rows], total_users, total_pages


async def get_user_financial_summary(tg_id: int) -> dict[str, Any]:
    db = await get_db()
    async with db.execute(
        """
        SELECT 
            COUNT(CASE WHEN status = 'approved' THEN 1 END) as paid_count,
            COALESCE(SUM(CASE WHEN status = 'approved' THEN amount ELSE 0 END), 0) as total_paid,
            COALESCE(SUM(CASE WHEN status = 'approved' AND (target_email = 'TOPUP' OR (duration_days = 0 AND data_gb = 0)) THEN amount ELSE 0 END), 0) as topups_amount,
            COALESCE(SUM(CASE WHEN status = 'approved' AND target_email != 'TOPUP' AND (duration_days > 0 OR data_gb > 0) THEN amount ELSE 0 END), 0) as subs_amount
        FROM invoices
        WHERE tg_id = ?
        """,
        (tg_id,),
    ) as c:
        row = await c.fetchone()
        if row:
            return {
                "paid_count": row[0] or 0,
                "total_paid": row[1] or 0,
                "topups_amount": row[2] or 0,
                "subs_amount": row[3] or 0,
            }
        return {"paid_count": 0, "total_paid": 0, "topups_amount": 0, "subs_amount": 0}


async def get_card_config() -> dict[str, Any]:
    card_number = await get_setting("card_number")
    card_holder = await get_setting("card_holder")
    card_enabled = await get_setting("card_enabled")

    return {
        "card_number": card_number,
        "card_holder": card_holder,
        "enabled": card_enabled != "false",
    }


async def set_card_config(
    card_number: str | None = None,
    card_holder: str | None = None,
    enabled: bool | None = None,
) -> None:
    if card_number is not None:
        await set_setting("card_number", card_number.strip())
    if card_holder is not None:
        await set_setting("card_holder", card_holder.strip())
    if enabled is not None:
        await set_setting("card_enabled", "true" if enabled else "false")


DEFAULT_RECEIPT_CONFIG: dict[str, Any] = {
    "overall_enabled": True,
    "photo_enabled": True,
    "text_enabled": True,
    "disabled_action": "both",
    "disabled_text": "⚠️ در حال حاضر امکان ارسال رسید و ثبت خودکار پرداخت غیرفعال است. لطفاً جهت پیگیری واریز خود به پشتیبانی پیام دهید.",
    "expiry_minutes": INVOICE_EXPIRY_MINUTES,
    "reminder_unpaid_enabled": True,
    "reminder_unpaid_text": (
        "برای ثبت فیش و بررسی توسط پشتیبانی، ابتدا باید روی دکمه <b>«✅ ارسال رسید پرداختی»</b> بزنید و سپس رسید خود را ارسال فرمایید.\n\n"
        "🧾 <b>شماره فاکتور:</b> <code>{invoice_id}</code>\n"
        "💰 <b>مبلغ فاکتور:</b> <b>{amount}</b>\n\n"
        "👇 <i>لطفاً ابتدا روی دکمه «✅ ارسال رسید پرداختی» زیر بزنید و مجدداً رسید را ارسال کنید:</i>"
    ),
    "auto_verify_delay_enabled": True,
    "auto_verify_delay_minutes": 5,
    "auto_verify_delay_text": (
        "در انتظار پرداخت توسط شما\n"
        "پرداخت به صورت خودکار تایید می‌شود. در صورت تایید نشدن بعد از {time} اقدام به ارسال رسید فرمایید تا توسط مدیریت بررسی و تایید شود."
    ),
}


async def get_receipt_config() -> dict[str, Any]:
    overall_str = await get_setting("receipt_overall_enabled", "1") or "1"
    photo_str = await get_setting("receipt_photo_enabled", "1") or "1"
    text_str = await get_setting("receipt_text_enabled", "1") or "1"
    action_str = await get_setting("receipt_disabled_action", "both") or "both"
    custom_text = await get_setting(
        "receipt_disabled_text", DEFAULT_RECEIPT_CONFIG["disabled_text"]
    )
    expiry_str = await get_setting(
        "receipt_invoice_expiry_minutes", str(INVOICE_EXPIRY_MINUTES)
    )
    reminder_unpaid_str = (
        await get_setting("receipt_reminder_unpaid_enabled", "1") or "1"
    )
    reminder_unpaid_text = await get_setting(
        "receipt_reminder_unpaid_text", DEFAULT_RECEIPT_CONFIG["reminder_unpaid_text"]
    )
    delay_enabled_str = (
        await get_setting("receipt_auto_verify_delay_enabled", "1") or "1"
    )
    delay_minutes_str = (
        await get_setting("receipt_auto_verify_delay_minutes", "5") or "5"
    )
    delay_text = await get_setting(
        "receipt_auto_verify_delay_text",
        DEFAULT_RECEIPT_CONFIG["auto_verify_delay_text"],
    )

    try:
        expiry_minutes = int(expiry_str)
        if expiry_minutes < 5 or expiry_minutes > 1440:
            expiry_minutes = INVOICE_EXPIRY_MINUTES
    except (ValueError, TypeError):
        expiry_minutes = INVOICE_EXPIRY_MINUTES

    try:
        delay_minutes = int(delay_minutes_str)
        if delay_minutes < 1 or delay_minutes > 60:
            delay_minutes = 5
    except (ValueError, TypeError):
        delay_minutes = 5

    return {
        "overall_enabled": overall_str == "1",
        "photo_enabled": photo_str == "1",
        "text_enabled": text_str == "1",
        "disabled_action": (
            action_str if action_str in ("alert", "message", "both") else "both"
        ),
        "disabled_text": custom_text or DEFAULT_RECEIPT_CONFIG["disabled_text"],
        "expiry_minutes": expiry_minutes,
        "reminder_unpaid_enabled": reminder_unpaid_str == "1",
        "reminder_unpaid_text": (
            reminder_unpaid_text or DEFAULT_RECEIPT_CONFIG["reminder_unpaid_text"]
        ),
        "auto_verify_delay_enabled": delay_enabled_str == "1",
        "auto_verify_delay_minutes": delay_minutes,
        "auto_verify_delay_text": (
            delay_text or DEFAULT_RECEIPT_CONFIG["auto_verify_delay_text"]
        ),
    }


async def set_receipt_config(
    overall_enabled: bool | None = None,
    photo_enabled: bool | None = None,
    text_enabled: bool | None = None,
    disabled_action: str | None = None,
    disabled_text: str | None = None,
    expiry_minutes: int | None = None,
    reminder_unpaid_enabled: bool | None = None,
    reminder_unpaid_text: str | None = None,
    auto_verify_delay_enabled: bool | None = None,
    auto_verify_delay_minutes: int | None = None,
    auto_verify_delay_text: str | None = None,
) -> None:
    if overall_enabled is not None:
        await set_setting("receipt_overall_enabled", "1" if overall_enabled else "0")
    if photo_enabled is not None:
        await set_setting("receipt_photo_enabled", "1" if photo_enabled else "0")
    if text_enabled is not None:
        await set_setting("receipt_text_enabled", "1" if text_enabled else "0")
    if disabled_action is not None and disabled_action in ("alert", "message", "both"):
        await set_setting("receipt_disabled_action", disabled_action)
    if disabled_text is not None:
        await set_setting("receipt_disabled_text", disabled_text.strip())
    if expiry_minutes is not None:
        clamped_exp = max(5, min(1440, expiry_minutes))
        await set_setting("receipt_invoice_expiry_minutes", str(clamped_exp))
    if reminder_unpaid_enabled is not None:
        await set_setting(
            "receipt_reminder_unpaid_enabled", "1" if reminder_unpaid_enabled else "0"
        )
    if reminder_unpaid_text is not None:
        await set_setting("receipt_reminder_unpaid_text", reminder_unpaid_text.strip())
    if auto_verify_delay_enabled is not None:
        await set_setting(
            "receipt_auto_verify_delay_enabled",
            "1" if auto_verify_delay_enabled else "0",
        )
    if auto_verify_delay_minutes is not None:
        clamped_delay = max(1, min(60, auto_verify_delay_minutes))
        await set_setting("receipt_auto_verify_delay_minutes", str(clamped_delay))
    if auto_verify_delay_text is not None:
        await set_setting(
            "receipt_auto_verify_delay_text", auto_verify_delay_text.strip()
        )


async def reset_receipt_config() -> None:
    await set_setting("receipt_overall_enabled", "1")
    await set_setting("receipt_photo_enabled", "1")
    await set_setting("receipt_text_enabled", "1")
    await set_setting("receipt_disabled_action", "both")
    await set_setting("receipt_disabled_text", DEFAULT_RECEIPT_CONFIG["disabled_text"])
    await set_setting("receipt_invoice_expiry_minutes", str(INVOICE_EXPIRY_MINUTES))
    await set_setting("receipt_reminder_unpaid_enabled", "1")
    await set_setting(
        "receipt_reminder_unpaid_text", DEFAULT_RECEIPT_CONFIG["reminder_unpaid_text"]
    )
    await set_setting("receipt_auto_verify_delay_enabled", "1")
    await set_setting("receipt_auto_verify_delay_minutes", "5")
    await set_setting(
        "receipt_auto_verify_delay_text",
        DEFAULT_RECEIPT_CONFIG["auto_verify_delay_text"],
    )


async def get_latest_card_invoice_for_user(tg_id: int) -> dict[str, Any] | None:
    db = await get_db()
    rows = await db.execute_fetchall(
        """
        SELECT * FROM invoices
        WHERE tg_id = ? AND payment_method = 'card'
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (tg_id,),
    )
    if rows:
        return dict(rows[0])
    return None


def is_invoice_expired(invoice: dict[str, Any]) -> bool:
    if invoice.get("status") == "expired":
        return True
    exp_str = invoice.get("expires_at")
    if exp_str:
        try:
            from datetime import datetime, timezone

            if exp_str.endswith("Z"):
                exp_str = exp_str[:-1] + "+00:00"
            exp_dt = datetime.fromisoformat(exp_str)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            return datetime.now(timezone.utc) >= exp_dt
        except Exception:
            return False
    return False


async def get_all_user_ids() -> list[int]:
    db = await get_db()
    rows = await db.execute_fetchall("SELECT DISTINCT tg_id FROM users")
    return [r["tg_id"] for r in rows]


async def get_broadcast_user_data() -> tuple[
    list[int], set[int], set[int], dict[str, int]
]:
    db = await get_db()
    user_rows = await db.execute_fetchall(
        "SELECT tg_id, test_used FROM users WHERE is_banned = 0"
    )
    all_user_ids: list[int] = []
    test_used_ids: set[int] = set()
    for row in user_rows:
        tg_id = int(row["tg_id"])
        all_user_ids.append(tg_id)
        if row["test_used"]:
            test_used_ids.add(tg_id)

    buyer_rows = await db.execute_fetchall(
        """
        SELECT DISTINCT tg_id
        FROM invoices
        WHERE status = 'approved'
          AND COALESCE(target_email, '') != 'TOPUP'
          AND (duration_days > 0 OR data_gb > 0)
        """
    )
    paid_buyer_ids = {int(r["tg_id"]) for r in buyer_rows}

    email_rows = await db.execute_fetchall(
        """
        SELECT target_email, tg_id
        FROM invoices
        WHERE target_email IS NOT NULL
          AND target_email != ''
          AND target_email != 'TOPUP'
        ORDER BY created_at ASC
        """
    )
    email_to_tg_id = {str(r["target_email"]): int(r["tg_id"]) for r in email_rows}

    return all_user_ids, test_used_ids, paid_buyer_ids, email_to_tg_id


async def get_alert_config() -> dict[str, Any]:
    enabled_str = await get_setting("alert_scheduler_enabled", "1") or "1"
    gb_str = await get_setting("alert_min_gb", "2.0") or "2.0"
    days_str = await get_setting("alert_min_days", "3") or "3"
    del_days_str = await get_setting("auto_delete_expired_days", "3") or "3"
    interval_str = await get_setting("alert_poll_interval_minutes", "30") or "30"
    low_gb_en_str = await get_setting("alert_low_gb_enabled", "1") or "1"
    expiring_days_en_str = await get_setting("alert_expiring_days_enabled", "1") or "1"
    expired_notice_en_str = (
        await get_setting("alert_expired_notice_enabled", "1") or "1"
    )
    auto_delete_en_str = await get_setting("alert_auto_delete_enabled", "1") or "1"

    enabled = enabled_str == "1"
    try:
        min_gb = float(gb_str)
    except ValueError:
        min_gb = 2.0
    try:
        min_days = int(days_str)
    except ValueError:
        min_days = 3
    try:
        auto_delete_days = int(del_days_str)
    except ValueError:
        auto_delete_days = 3
    try:
        interval_minutes = int(interval_str)
    except ValueError:
        interval_minutes = 30
    low_gb_enabled = low_gb_en_str == "1"
    expiring_days_enabled = expiring_days_en_str == "1"
    expired_notice_enabled = expired_notice_en_str == "1"
    auto_delete_enabled = auto_delete_en_str == "1"

    return {
        "enabled": enabled,
        "min_gb": min_gb,
        "min_days": min_days,
        "auto_delete_days": auto_delete_days,
        "interval_minutes": interval_minutes,
        "low_gb_enabled": low_gb_enabled,
        "expiring_days_enabled": expiring_days_enabled,
        "expired_notice_enabled": expired_notice_enabled,
        "auto_delete_enabled": auto_delete_enabled,
    }


async def set_alert_config(
    enabled: bool | None = None,
    min_gb: float | None = None,
    min_days: int | None = None,
    auto_delete_days: int | None = None,
    interval_minutes: int | None = None,
    low_gb_enabled: bool | None = None,
    expiring_days_enabled: bool | None = None,
    expired_notice_enabled: bool | None = None,
    auto_delete_enabled: bool | None = None,
) -> None:
    if enabled is not None:
        await set_setting("alert_scheduler_enabled", "1" if enabled else "0")
    if min_gb is not None:
        await set_setting("alert_min_gb", str(min_gb))
    if min_days is not None:
        await set_setting("alert_min_days", str(min_days))
    if auto_delete_days is not None:
        await set_setting("auto_delete_expired_days", str(auto_delete_days))
    if interval_minutes is not None:
        await set_setting("alert_poll_interval_minutes", str(interval_minutes))
    if low_gb_enabled is not None:
        await set_setting("alert_low_gb_enabled", "1" if low_gb_enabled else "0")
    if expiring_days_enabled is not None:
        await set_setting(
            "alert_expiring_days_enabled", "1" if expiring_days_enabled else "0"
        )
    if expired_notice_enabled is not None:
        await set_setting(
            "alert_expired_notice_enabled", "1" if expired_notice_enabled else "0"
        )
    if auto_delete_enabled is not None:
        await set_setting(
            "alert_auto_delete_enabled", "1" if auto_delete_enabled else "0"
        )


async def record_scheduler_run(scheduler_name: str) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    await set_setting(f"last_{scheduler_name}_run", now_iso)


async def get_schedulers_last_run() -> dict[str, str | None]:
    alert_run = await get_setting("last_alert_scheduler_run")
    ip_run = await get_setting("last_ip_checker_run")
    return {
        "alert_scheduler": alert_run,
        "ip_checker": ip_run,
    }


async def get_shop_status() -> dict[str, bool]:
    purchases_str = await get_setting("shop_purchases_enabled", "1") or "1"
    renewals_str = await get_setting("shop_renewals_enabled", "1") or "1"
    return {
        "purchases_enabled": purchases_str == "1",
        "renewals_enabled": renewals_str == "1",
    }


async def set_shop_status(
    purchases_enabled: bool | None = None,
    renewals_enabled: bool | None = None,
) -> None:
    if purchases_enabled is not None:
        await set_setting("shop_purchases_enabled", "1" if purchases_enabled else "0")
    if renewals_enabled is not None:
        await set_setting("shop_renewals_enabled", "1" if renewals_enabled else "0")


async def has_notified_alert(email: str, alert_type: str) -> bool:
    db = await get_db()
    async with db.execute(
        "SELECT 1 FROM notified_alerts WHERE email = ? AND alert_type = ?",
        (email, alert_type),
    ) as cursor:
        row = await cursor.fetchone()
        return row is not None


async def get_all_notified_alerts_map() -> dict[tuple[str, str], float]:
    db = await get_db()
    async with db.execute(
        "SELECT email, alert_type, strftime('%s', notified_at) AS epoch FROM notified_alerts"
    ) as cursor:
        rows = await cursor.fetchall()
        res: dict[tuple[str, str], float] = {}
        for r in rows:
            try:
                epoch_val = float(r["epoch"]) if r["epoch"] is not None else 0.0
            except (TypeError, ValueError):
                epoch_val = 0.0
            res[(r["email"], r["alert_type"])] = epoch_val
        return res


async def resolve_client_tg_id(client: dict[str, Any]) -> int:
    tg_id = client.get("tgId")
    if tg_id and isinstance(tg_id, int) and tg_id > 0:
        return tg_id

    try:
        tg_id_int = int(tg_id)
        if tg_id_int > 0:
            return tg_id_int
    except (TypeError, ValueError):
        pass

    email = client.get("email", "")
    if not email:
        return 0

    db = await get_db()
    async with db.execute(
        "SELECT tg_id FROM invoices WHERE target_email = ? ORDER BY created_at DESC LIMIT 1",
        (email,),
    ) as cursor:
        row = await cursor.fetchone()
        if row:
            return row["tg_id"]

    return 0


async def record_notified_alert(email: str, alert_type: str) -> None:
    db = await get_db()
    await db.execute(
        "INSERT OR REPLACE INTO notified_alerts (email, alert_type) VALUES (?, ?)",
        (email, alert_type),
    )
    await db.commit()


async def clear_notified_alerts(email: str) -> None:
    db = await get_db()
    await db.execute("DELETE FROM notified_alerts WHERE email = ?", (email,))
    await db.commit()


async def remove_notified_alerts(email: str, alert_types: list[str]) -> None:
    if not alert_types:
        return
    db = await get_db()
    placeholders = ",".join("?" for _ in alert_types)
    await db.execute(
        f"DELETE FROM notified_alerts WHERE email = ? AND alert_type IN ({placeholders})",
        (email, *alert_types),
    )
    await db.commit()


async def get_ip_violation(email: str) -> dict[str, Any] | None:
    db = await get_db()
    async with db.execute(
        "SELECT email, violation_count, total_incidents, last_violated_at, suspended FROM ip_violations WHERE email = ?",
        (email,),
    ) as cursor:
        row = await cursor.fetchone()
        if row:
            return dict(row)
    return None


async def get_all_ip_violations_dict() -> dict[str, dict[str, Any]]:
    db = await get_db()
    async with db.execute(
        "SELECT email, violation_count, total_incidents, last_violated_at, suspended FROM ip_violations"
    ) as cursor:
        rows = await cursor.fetchall()
        return {row["email"]: dict(row) for row in rows}


async def record_ip_violation(email: str) -> tuple[int, int]:
    db = await get_db()
    rec = await get_ip_violation(email)
    if not rec:
        current_strikes = 1
        total_incidents = 0
        await db.execute(
            "INSERT INTO ip_violations (email, violation_count, total_incidents, suspended) VALUES (?, 1, 0, 0)",
            (email,),
        )
    else:
        current_strikes = rec["violation_count"] + 1
        total_incidents = rec["total_incidents"]
        if current_strikes >= 3:
            total_incidents += 1
        await db.execute(
            "UPDATE ip_violations SET violation_count = ?, total_incidents = ?, last_violated_at = datetime('now') WHERE email = ?",
            (current_strikes, total_incidents, email),
        )
    await db.commit()
    return current_strikes, total_incidents


async def set_ip_suspended(email: str, suspended: bool) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE ip_violations SET suspended = ? WHERE email = ?",
        (1 if suspended else 0, email),
    )
    await db.commit()


async def reset_ip_violations(email: str) -> None:
    db = await get_db()
    await db.execute(
        "UPDATE ip_violations SET violation_count = 0, suspended = 0 WHERE email = ?",
        (email,),
    )
    await db.commit()


async def get_ip_checker_config() -> dict[str, Any]:
    enabled_str = await get_setting("ip_checker_enabled", "1") or "1"
    interval_str = await get_setting("ip_checker_interval_minutes", "5") or "5"
    try:
        interval_minutes = int(interval_str)
    except ValueError:
        interval_minutes = 5
    return {
        "enabled": enabled_str == "1",
        "interval_minutes": interval_minutes,
    }


async def set_ip_checker_config(
    enabled: bool | None = None, interval_minutes: int | None = None
) -> None:
    if enabled is not None:
        await set_setting("ip_checker_enabled", "1" if enabled else "0")
    if interval_minutes is not None:
        await set_setting("ip_checker_interval_minutes", str(interval_minutes))


DEFAULT_INBOUND_MONITOR_CONFIG: dict[str, Any] = {
    "enabled": False,
    "interval_seconds": 60,
    "timeout_seconds": 5.0,
    "target_host": "",
    "monitored_inbound_ids": [],
}


async def get_inbound_monitor_config() -> dict[str, Any]:
    enabled_str = await get_setting("inbound_monitor_enabled", "0") or "0"
    interval_str = await get_setting("inbound_monitor_interval_seconds", "60") or "60"
    timeout_str = await get_setting("inbound_monitor_timeout_seconds", "5.0") or "5.0"
    target_host = (await get_setting("inbound_monitor_target_host", "")) or ""
    ids_str = (await get_setting("inbound_monitor_ids", "")) or ""

    try:
        interval_seconds = max(5, int(interval_str))
    except ValueError:
        interval_seconds = 60

    try:
        timeout_seconds = max(0.5, float(timeout_str))
    except ValueError:
        timeout_seconds = 5.0

    monitored_inbound_ids = []
    if ids_str.strip():
        for x in ids_str.split(","):
            x_str = x.strip()
            if x_str.isdigit():
                monitored_inbound_ids.append(int(x_str))

    return {
        "enabled": enabled_str == "1",
        "interval_seconds": interval_seconds,
        "timeout_seconds": timeout_seconds,
        "target_host": target_host.strip(),
        "monitored_inbound_ids": monitored_inbound_ids,
    }


async def set_inbound_monitor_config(
    enabled: bool | None = None,
    interval_seconds: int | None = None,
    timeout_seconds: float | None = None,
    target_host: str | None = None,
    monitored_inbound_ids: list[int] | None = None,
) -> None:
    if enabled is not None:
        await set_setting("inbound_monitor_enabled", "1" if enabled else "0")
    if interval_seconds is not None:
        await set_setting(
            "inbound_monitor_interval_seconds", str(max(5, interval_seconds))
        )
    if timeout_seconds is not None:
        await set_setting(
            "inbound_monitor_timeout_seconds",
            str(max(0.5, float(timeout_seconds))),
        )
    if target_host is not None:
        await set_setting("inbound_monitor_target_host", target_host.strip())
    if monitored_inbound_ids is not None:
        ids_str = ",".join(str(i) for i in monitored_inbound_ids)
        await set_setting("inbound_monitor_ids", ids_str)


async def reset_inbound_monitor_config() -> None:
    await set_setting("inbound_monitor_enabled", "0")
    await set_setting("inbound_monitor_interval_seconds", "60")
    await set_setting("inbound_monitor_timeout_seconds", "5.0")
    await set_setting("inbound_monitor_target_host", "")
    await set_setting("inbound_monitor_ids", "")


DEFAULT_RESERVE_RENEWAL_CONFIG: dict[str, Any] = {
    "enabled": True,
    "rollover_days": False,
    "allow_early_activation": True,
}


async def get_reserve_renewal_config() -> dict[str, Any]:
    enabled_str = await get_setting("reserve_renewal_enabled", "1") or "1"
    rollover_str = await get_setting("reserve_rollover_days", "0") or "0"
    early_str = await get_setting("reserve_allow_early_activation", "1") or "1"
    return {
        "enabled": enabled_str == "1",
        "rollover_days": rollover_str == "1",
        "allow_early_activation": early_str == "1",
    }


async def set_reserve_renewal_config(
    enabled: bool | None = None,
    rollover_days: bool | None = None,
    allow_early_activation: bool | None = None,
) -> None:
    if enabled is not None:
        await set_setting("reserve_renewal_enabled", "1" if enabled else "0")
    if rollover_days is not None:
        await set_setting("reserve_rollover_days", "1" if rollover_days else "0")
    if allow_early_activation is not None:
        await set_setting(
            "reserve_allow_early_activation",
            "1" if allow_early_activation else "0",
        )


async def reset_reserve_renewal_config() -> None:
    await set_setting("reserve_renewal_enabled", "1")
    await set_setting("reserve_rollover_days", "0")
    await set_setting("reserve_allow_early_activation", "1")


DEFAULT_RENEWAL_DISCOUNT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "percent": 10,
    "allow_coupon": True,
    "stack_discounts": False,
}


async def get_renewal_discount_config() -> dict[str, Any]:
    enabled_str = await get_setting("renewal_discount_enabled", "0") or "0"
    percent_str = await get_setting("renewal_discount_percent", "10") or "10"
    allow_coupon_str = await get_setting("renewal_allow_coupon", "1") or "1"
    stack_str = await get_setting("renewal_stack_discounts", "0") or "0"

    try:
        percent = int(percent_str)
        if percent < 1 or percent > 100:
            percent = 10
    except (ValueError, TypeError):
        percent = 10

    return {
        "enabled": enabled_str == "1",
        "percent": percent,
        "allow_coupon": allow_coupon_str == "1",
        "stack_discounts": stack_str == "1",
    }


async def set_renewal_discount_config(
    enabled: bool | None = None,
    percent: int | None = None,
    allow_coupon: bool | None = None,
    stack_discounts: bool | None = None,
) -> None:
    if enabled is not None:
        await set_setting("renewal_discount_enabled", "1" if enabled else "0")
    if percent is not None:
        clamped = max(1, min(100, int(percent)))
        await set_setting("renewal_discount_percent", str(clamped))
    if allow_coupon is not None:
        await set_setting("renewal_allow_coupon", "1" if allow_coupon else "0")
    if stack_discounts is not None:
        await set_setting("renewal_stack_discounts", "1" if stack_discounts else "0")


async def reset_renewal_discount_config() -> None:
    await set_setting("renewal_discount_enabled", "0")
    await set_setting("renewal_discount_percent", "10")
    await set_setting("renewal_allow_coupon", "1")
    await set_setting("renewal_stack_discounts", "0")


DEFAULT_GLOBAL_DISCOUNT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "discount_type": "percent",  # "percent" or "fixed"
    "amount": 20,
    "max_discount_amount": 0,
    "min_order_amount": 0,
    "apply_to_buy": True,
    "apply_to_renew": True,
    "allow_coupon_stack": False,
    "expires_at": None,
}


async def get_global_discount_config() -> dict[str, Any]:
    raw = await get_setting("global_discount_config")
    if not raw:
        return dict(DEFAULT_GLOBAL_DISCOUNT_CONFIG)
    try:
        data = json.loads(raw)
        cfg = dict(DEFAULT_GLOBAL_DISCOUNT_CONFIG)
        cfg.update(data)
        return cfg
    except Exception:
        return dict(DEFAULT_GLOBAL_DISCOUNT_CONFIG)


async def set_global_discount_config(
    cfg: dict[str, Any] | None = None, **kwargs: Any
) -> None:
    current = await get_global_discount_config()
    if cfg:
        current.update(cfg)
    if kwargs:
        current.update(kwargs)
    await set_setting("global_discount_config", json.dumps(current, ensure_ascii=False))


async def reset_global_discount_config() -> None:
    await set_setting(
        "global_discount_config",
        json.dumps(DEFAULT_GLOBAL_DISCOUNT_CONFIG, ensure_ascii=False),
    )


def is_global_discount_active(cfg: dict[str, Any]) -> bool:
    if not cfg.get("enabled", False):
        return False
    exp = cfg.get("expires_at")
    if exp:
        try:
            exp_dt = datetime.fromisoformat(exp)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp_dt:
                return False
        except Exception:
            pass
    return True


def format_discount_remaining_time(expires_at: str | None) -> str | None:
    if not expires_at:
        return None
    from utils.formatting import to_persian_digits

    try:
        exp_dt = datetime.fromisoformat(expires_at)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        diff = exp_dt - datetime.now(timezone.utc)
        total_seconds = int(diff.total_seconds())
        if total_seconds <= 0:
            return "پایان‌یافته"
        days = total_seconds // 86400
        rem_sec = total_seconds % 86400
        hours = rem_sec // 3600
        minutes = (rem_sec % 3600) // 60
        parts = []
        if days > 0:
            parts.append(f"{to_persian_digits(days)} روز")
        if hours > 0:
            parts.append(f"{to_persian_digits(hours)} ساعت")
        if minutes > 0 and days == 0:
            parts.append(f"{to_persian_digits(minutes)} دقیقه")
        return " و ".join(parts) if parts else "کمتر از ۱ دقیقه"
    except Exception:
        return None


def calculate_global_discount(
    original_price: int,
    cfg: dict[str, Any],
    is_renewal: bool = False,
    has_coupon: bool = False,
) -> tuple[int, int, dict[str, Any] | None]:
    if not is_global_discount_active(cfg):
        return 0, original_price, None

    if is_renewal and not cfg.get("apply_to_renew", True):
        return 0, original_price, None
    if not is_renewal and not cfg.get("apply_to_buy", True):
        return 0, original_price, None

    if has_coupon and not cfg.get("allow_coupon_stack", False):
        return 0, original_price, None

    min_order = int(cfg.get("min_order_amount", 0) or 0)
    if min_order > 0 and original_price < min_order:
        return 0, original_price, None

    disc_type = cfg.get("discount_type", "percent")
    amount = int(cfg.get("amount", 0) or 0)
    if amount <= 0:
        return 0, original_price, None

    from utils.formatting import format_price, to_persian_digits

    if disc_type == "fixed":
        discount_amount = min(amount, original_price)
        label = f"تخفیف همگانی {format_price(amount)}"
    else:
        discount_amount = int(round(original_price * (amount / 100.0)))
        max_cap = int(cfg.get("max_discount_amount", 0) or 0)
        if max_cap > 0:
            discount_amount = min(discount_amount, max_cap)
        label = f"جشنواره تخفیف {to_persian_digits(amount)}٪"

    final_price = max(0, original_price - discount_amount)
    rem_time = format_discount_remaining_time(cfg.get("expires_at"))

    info = {
        "amount": amount,
        "discount_type": disc_type,
        "discount_amount": discount_amount,
        "label": label,
        "expires_at": cfg.get("expires_at"),
        "remaining_text": rem_time,
    }
    return discount_amount, final_price, info


DEFAULT_BACKUP_CONFIG: dict[str, Any] = {
    "auto_enabled": True,
    "schedule_time": "00:00",
    "frequency": "24h",
}


async def get_backup_config() -> dict[str, Any]:
    auto_str = await get_setting("backup_auto_enabled", "1") or "1"
    time_str = await get_setting("backup_schedule_time", "00:00") or "00:00"
    freq_str = await get_setting("backup_frequency", "24h") or "24h"
    last_run = await get_setting("backup_last_run", "") or ""
    last_slot = await get_setting("backup_last_run_slot", "") or ""

    if freq_str not in ("6h", "12h", "24h"):
        freq_str = "24h"

    try:
        parts = time_str.split(":")
        h, m = int(parts[0]), int(parts[1])
        if not (0 <= h <= 23 and 0 <= m <= 59):
            time_str = "00:00"
    except Exception:
        time_str = "00:00"

    return {
        "auto_enabled": auto_str == "1",
        "schedule_time": time_str,
        "frequency": freq_str,
        "last_run": last_run,
        "last_run_slot": last_slot,
    }


async def set_backup_config(
    auto_enabled: bool | None = None,
    schedule_time: str | None = None,
    frequency: str | None = None,
    last_run: str | None = None,
    last_run_slot: str | None = None,
) -> None:
    if auto_enabled is not None:
        await set_setting("backup_auto_enabled", "1" if auto_enabled else "0")
    if schedule_time is not None:
        await set_setting("backup_schedule_time", schedule_time.strip())
    if frequency is not None and frequency in ("6h", "12h", "24h"):
        await set_setting("backup_frequency", frequency)
    if last_run is not None:
        await set_setting("backup_last_run", last_run)
    if last_run_slot is not None:
        await set_setting("backup_last_run_slot", last_run_slot)


async def reset_backup_config() -> None:
    await set_setting("backup_auto_enabled", "1")
    await set_setting("backup_schedule_time", "00:00")
    await set_setting("backup_frequency", "24h")


async def get_backup_history() -> list[dict[str, Any]]:
    raw = await get_setting("backup_history", "[]") or "[]"
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


async def record_backup_event(
    trigger: str,
    size_bytes: int,
    status: str = "success",
    by_admin: int | None = None,
    by_admin_name: str = "",
    error_msg: str = "",
) -> None:
    history = await get_backup_history()
    now_iso = datetime.now(timezone.utc).isoformat()
    entry = {
        "timestamp": now_iso,
        "trigger": trigger,
        "size_bytes": size_bytes,
        "status": status,
        "by_admin": by_admin,
        "by_admin_name": by_admin_name,
        "error": error_msg,
    }
    history.insert(0, entry)
    history = history[:15]
    await set_setting("backup_history", json.dumps(history))
    await set_setting("backup_last_run", now_iso)


async def get_database_stats() -> dict[str, Any]:
    db = await get_db()
    stats: dict[str, Any] = {}
    async with db.execute("SELECT COUNT(*) FROM users") as c:
        row = await c.fetchone()
        stats["users_count"] = row[0] if row else 0
    async with db.execute("SELECT COUNT(*) FROM users WHERE is_banned = 1") as c:
        row = await c.fetchone()
        stats["banned_users_count"] = row[0] if row else 0
    async with db.execute("SELECT COUNT(*) FROM invoices") as c:
        row = await c.fetchone()
        stats["invoices_count"] = row[0] if row else 0
    async with db.execute(
        "SELECT COUNT(*) FROM invoices WHERE status = 'approved'"
    ) as c:
        row = await c.fetchone()
        stats["approved_invoices_count"] = row[0] if row else 0
    async with db.execute(
        "SELECT COUNT(*) FROM invoices WHERE status = 'pending'"
    ) as c:
        row = await c.fetchone()
        stats["pending_invoices_count"] = row[0] if row else 0
    async with db.execute(
        "SELECT COUNT(*) FROM invoices WHERE status = 'rejected'"
    ) as c:
        row = await c.fetchone()
        stats["rejected_invoices_count"] = row[0] if row else 0
    async with db.execute("SELECT COALESCE(SUM(balance), 0) FROM wallets") as c:
        row = await c.fetchone()
        stats["wallets_total_balance"] = row[0] if row else 0
    async with db.execute(
        "SELECT COUNT(*) FROM discount_codes WHERE is_active = 1"
    ) as c:
        row = await c.fetchone()
        stats["active_discounts_count"] = row[0] if row else 0
    async with db.execute("SELECT COUNT(*) FROM bot_admins") as c:
        row = await c.fetchone()
        stats["admins_count"] = row[0] if row else 0
    async with db.execute(
        "SELECT COUNT(*) FROM reserved_renewals WHERE status = 'pending'"
    ) as c:
        row = await c.fetchone()
        stats["reserved_renewals_count"] = row[0] if row else 0
    return stats


async def get_reserved_renewal(email: str) -> dict[str, Any] | None:
    db = await get_db()
    async with db.execute(
        """
        SELECT id, email, tg_id, duration_days, data_gb, users_count, created_at, invoice_id, status, activated_at, activation_type
        FROM reserved_renewals
        WHERE email = ? AND status = 'pending'
        """,
        (email,),
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_all_reserved_renewals() -> list[dict[str, Any]]:
    db = await get_db()
    async with db.execute(
        """
        SELECT id, email, tg_id, duration_days, data_gb, users_count, created_at, invoice_id, status, activated_at, activation_type
        FROM reserved_renewals
        WHERE status = 'pending'
        ORDER BY id ASC
        """
    ) as cursor:
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_reserved_renewals_by_user(tg_id: int) -> list[dict[str, Any]]:
    db = await get_db()
    async with db.execute(
        """
        SELECT id, email, tg_id, duration_days, data_gb, users_count, created_at, invoice_id, status, activated_at, activation_type
        FROM reserved_renewals
        WHERE tg_id = ? AND status = 'pending'
        ORDER BY id ASC
        """,
        (tg_id,),
    ) as cursor:
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def create_reserved_renewal(
    email: str,
    tg_id: int,
    duration_days: int,
    data_gb: int,
    users_count: int = 1,
    invoice_id: str | None = None,
) -> int:
    db = await get_db()
    await db.execute(
        "DELETE FROM reserved_renewals WHERE email = ? AND status = 'pending'",
        (email,),
    )
    cursor = await db.execute(
        """
        INSERT INTO reserved_renewals (
            email, tg_id, duration_days, data_gb, users_count, invoice_id, status, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, 'pending', datetime('now'))
        """,
        (email, tg_id, duration_days, data_gb, users_count, invoice_id),
    )
    await db.commit()
    return cursor.lastrowid or 0


async def get_reserved_renewal_by_id(res_id: int) -> dict[str, Any] | None:
    db = await get_db()
    async with db.execute(
        """
        SELECT id, email, tg_id, duration_days, data_gb, users_count, created_at, invoice_id, status, activated_at, activation_type
        FROM reserved_renewals
        WHERE id = ?
        """,
        (res_id,),
    ) as cursor:
        row = await cursor.fetchone()
        return dict(row) if row else None


async def update_reserved_renewal(
    res_id: int,
    *,
    data_gb: int | None = None,
    duration_days: int | None = None,
    users_count: int | None = None,
) -> bool:
    fields: list[str] = []
    params: list[Any] = []
    if data_gb is not None:
        fields.append("data_gb = ?")
        params.append(data_gb)
    if duration_days is not None:
        fields.append("duration_days = ?")
        params.append(duration_days)
    if users_count is not None:
        fields.append("users_count = ?")
        params.append(users_count)
    if not fields:
        return False
    params.append(res_id)
    db = await get_db()
    cursor = await db.execute(
        f"UPDATE reserved_renewals SET {', '.join(fields)} WHERE id = ? AND status = 'pending'",
        tuple(params),
    )
    await db.commit()
    return cursor.rowcount > 0


async def delete_reserved_renewal(email: str) -> bool:
    db = await get_db()
    cursor = await db.execute(
        "DELETE FROM reserved_renewals WHERE email = ? AND status = 'pending'",
        (email,),
    )
    await db.commit()
    return cursor.rowcount > 0


async def mark_reserved_renewal_activated(
    email: str,
    activation_type: str = "auto",
) -> bool:
    db = await get_db()
    cursor = await db.execute(
        """
        UPDATE reserved_renewals
        SET status = 'activated',
            activated_at = datetime('now'),
            activation_type = ?
        WHERE email = ? AND status = 'pending'
        """,
        (activation_type, email),
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_user_reserved_renewal_logs_paginated(
    tg_id: int, offset: int = 0, limit: int = 5
) -> tuple[list[dict[str, Any]], int]:
    db = await get_db()
    async with db.execute(
        "SELECT COUNT(*) as total FROM reserved_renewals WHERE tg_id = ? AND status = 'activated'",
        (tg_id,),
    ) as cursor:
        row = await cursor.fetchone()
        total = row["total"] if row else 0

    async with db.execute(
        """
        SELECT id, email, tg_id, duration_days, data_gb, users_count, invoice_id, activation_type, created_at, activated_at
        FROM reserved_renewals
        WHERE tg_id = ? AND status = 'activated'
        ORDER BY id DESC
        LIMIT ? OFFSET ?
        """,
        (tg_id, limit, offset),
    ) as cursor:
        rows = await cursor.fetchall()
        logs = [dict(r) for r in rows]

    return logs, total


async def rename_client_references(old_email: str, new_email: str) -> None:
    if not old_email or not new_email or old_email == new_email:
        return
    db = await get_db()
    await db.execute(
        "UPDATE reserved_renewals SET email = ? WHERE email = ?",
        (new_email, old_email),
    )
    await db.execute(
        "UPDATE OR IGNORE notified_alerts SET email = ? WHERE email = ?",
        (new_email, old_email),
    )
    await db.execute(
        "UPDATE OR REPLACE ip_violations SET email = ? WHERE email = ?",
        (new_email, old_email),
    )
    await db.execute(
        "UPDATE invoices SET target_email = ? WHERE target_email = ?",
        (new_email, old_email),
    )
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        "UPDATE subscription_logs SET email = ?, updated_at = ? WHERE email = ?",
        (new_email, now_iso, old_email),
    )
    await db.commit()
    logger.info(
        "Cascaded rename from '%s' to '%s' across database tables",
        old_email,
        new_email,
    )


def is_owner(tg_id: int) -> bool:
    from config import ADMIN_CHAT_ID

    return tg_id > 0 and tg_id == ADMIN_CHAT_ID


async def is_admin(tg_id: int) -> bool:
    if is_owner(tg_id):
        return True
    if tg_id <= 0:
        return False

    db = await get_db()
    async with db.execute(
        "SELECT 1 FROM bot_admins WHERE tg_id = ?", (tg_id,)
    ) as cursor:
        row = await cursor.fetchone()
        return row is not None


async def get_all_admins() -> list[dict[str, Any]]:
    db = await get_db()
    async with db.execute(
        "SELECT tg_id, username, added_by, permissions, added_at FROM bot_admins ORDER BY added_at DESC"
    ) as cursor:
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def add_admin(tg_id: int, username: str = "", added_by: int = 0) -> bool:
    if is_owner(tg_id):
        return False
    db = await get_db()
    try:
        default_perms_json = json.dumps(DEFAULT_ADMIN_PERMISSIONS)
        await db.execute(
            "INSERT OR REPLACE INTO bot_admins (tg_id, username, added_by, permissions) VALUES (?, ?, ?, ?)",
            (tg_id, username.lstrip("@"), added_by, default_perms_json),
        )
        await db.commit()
        return True
    except Exception as e:
        logger.error("Failed to add bot admin %d: %s", tg_id, e)
        return False


async def remove_admin(tg_id: int) -> bool:
    if is_owner(tg_id):
        return False
    db = await get_db()
    await db.execute("DELETE FROM bot_admins WHERE tg_id = ?", (tg_id,))
    await db.commit()
    return True


PERMISSION_TITLES: dict[str, str] = {
    "manage_subs": "جستجو و مدیریت اشتراک‌ها",
    "users_list": "مشاهده و مدیریت لیست کاربران",
    "send_user_message": "ارسال پیام مستقیم به کاربران",
    "ban_users": "مسدودسازی و رفع مسدودی کاربران",
    "create_sub": "ساخت اشتراک سفارشی",
    "view_invoices": "مشاهده لیست فاکتورها",
    "approve_invoices": "تأیید و رد پرداخت فاکتورها",
    "reapprove_invoices": "بازبینی و تأیید مجدد فاکتورهای ردشده",
    "delete_invoices": "حذف فاکتورها از دیتابیس",
    "pricing": "قیمت‌گذاری و تغییر نرخ‌ها",
    "shop_status": "وضعیت فروش و تمدید",
    "reserve_renewal": "تنظیمات تمدید رزرو شده",
    "discounts": "مدیریت کدهای تخفیف",
    "global_discount": "جشنواره و تخفیف همگانی پلن‌ها",
    "winback": "تخفیف بازگشت مشتری",
    "test_sub": "تنظیمات اشتراک تست",
    "bulk_gift": "اعمال هدیه همگانی",
    "alerts": "هشدارها و پایش IP",
    "inbound_alerts": "دریافت هشدارهای قطعی اینباند",
    "card_config": "تنظیمات کارت بانکی",
    "receipt_config": "تنظیمات دریافت رسید واریز",
    "inbounds": "مدیریت اینباندهای سرور",
    "referral": "تنظیمات زیرمجموعه‌گیری",
    "broadcast": "ارسال پیام همگانی",
    "start_message": "تنظیم پیام پس از استارت",
    "channel_lock": "تنظیمات عضویت اجباری کانال",
    "channel_posts": "مدیریت پست‌ها و کپشن خودکار کانال",
    "sub_final_note": "تنظیم پیوست پیام نهایی خرید/تمدید",
    "backup": "📦 مدیریت و پشتیبان‌گیری دیتابیس",
    "reset_configs": "بازنشانی تنظیمات به پیش‌فرض",
    "stats": "مشاهده آمار و گزارشات ربات",
}

DEFAULT_ADMIN_PERMISSIONS: dict[str, bool] = {
    "manage_subs": True,
    "users_list": True,
    "send_user_message": True,
    "ban_users": False,
    "create_sub": True,
    "view_invoices": True,
    "approve_invoices": True,
    "reapprove_invoices": False,
    "delete_invoices": False,
    "pricing": False,
    "shop_status": True,
    "reserve_renewal": True,
    "discounts": True,
    "global_discount": True,
    "winback": True,
    "test_sub": True,
    "bulk_gift": True,
    "alerts": True,
    "inbound_alerts": True,
    "card_config": False,
    "receipt_config": False,
    "inbounds": False,
    "referral": True,
    "broadcast": True,
    "start_message": True,
    "channel_lock": True,
    "channel_posts": True,
    "sub_final_note": True,
    "backup": False,
    "reset_configs": False,
    "stats": True,
}


async def set_user_ban_status(tg_id: int, is_banned: bool) -> bool:
    db = await get_db()
    cursor = await db.execute(
        "UPDATE users SET is_banned = ? WHERE tg_id = ?",
        (1 if is_banned else 0, tg_id),
    )
    await db.commit()
    return cursor.rowcount > 0


async def is_user_banned(tg_id: int) -> bool:
    db = await get_db()
    async with db.execute(
        "SELECT is_banned FROM users WHERE tg_id = ?", (tg_id,)
    ) as cursor:
        row = await cursor.fetchone()
        return bool(row[0]) if row else False


async def get_admin_permissions(tg_id: int) -> dict[str, bool]:
    if is_owner(tg_id):
        return {k: True for k in PERMISSION_TITLES}

    db = await get_db()
    async with db.execute(
        "SELECT permissions FROM bot_admins WHERE tg_id = ?", (tg_id,)
    ) as cursor:
        row = await cursor.fetchone()
        if not row or not row["permissions"]:
            return dict(DEFAULT_ADMIN_PERMISSIONS)

        try:
            saved_perms = json.loads(row["permissions"])
            full_perms = dict(DEFAULT_ADMIN_PERMISSIONS)
            full_perms.update(saved_perms)
            return full_perms
        except Exception:
            return dict(DEFAULT_ADMIN_PERMISSIONS)


async def has_admin_permission(tg_id: int, perm_key: str) -> bool:
    if is_owner(tg_id):
        return True
    if tg_id <= 0:
        return False

    perms = await get_admin_permissions(tg_id)
    return perms.get(perm_key, False)


async def get_admins_with_permission(perm_key: str) -> list[int]:
    from config import ADMIN_CHAT_ID

    recipients: set[int] = set()
    if ADMIN_CHAT_ID > 0:
        recipients.add(ADMIN_CHAT_ID)

    db = await get_db()
    async with db.execute("SELECT tg_id, permissions FROM bot_admins") as cursor:
        rows = await cursor.fetchall()
        for r in rows:
            tg_id = r["tg_id"]
            try:
                perms = json.loads(r["permissions"] or "{}")
                if perms.get(perm_key, False):
                    recipients.add(tg_id)
            except Exception:
                pass
    return list(recipients)


async def toggle_admin_permission(tg_id: int, perm_key: str) -> dict[str, bool]:
    if is_owner(tg_id) or perm_key not in PERMISSION_TITLES:
        return {k: True for k in PERMISSION_TITLES}

    current_perms = await get_admin_permissions(tg_id)
    current_perms[perm_key] = not current_perms.get(perm_key, False)

    db = await get_db()
    await db.execute(
        "UPDATE bot_admins SET permissions = ? WHERE tg_id = ?",
        (json.dumps(current_perms), tg_id),
    )
    await db.commit()
    return current_perms


async def get_bot_statistics() -> dict[str, Any]:
    db = await get_db()

    async with db.execute("SELECT COUNT(*) FROM users") as c:
        row = await c.fetchone()
        total_users = row[0] if row else 0

    async with db.execute(
        "SELECT COUNT(*) FROM users WHERE date(joined_at) = date('now')"
    ) as c:
        row = await c.fetchone()
        users_today = row[0] if row else 0

    async with db.execute(
        "SELECT COUNT(*) FROM users WHERE joined_at >= datetime('now', '-7 days')"
    ) as c:
        row = await c.fetchone()
        users_week = row[0] if row else 0

    async with db.execute(
        "SELECT COUNT(*) FROM users WHERE joined_at >= datetime('now', '-30 days')"
    ) as c:
        row = await c.fetchone()
        users_month = row[0] if row else 0

    async with db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM invoices"
    ) as c:
        row = await c.fetchone()
        total_invoices_count = row[0] if row else 0
        total_invoices_amount = row[1] if row else 0

    async with db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM invoices WHERE status = 'approved'"
    ) as c:
        row = await c.fetchone()
        paid_invoices_count = row[0] if row else 0
        paid_revenue = row[1] if row else 0

    async with db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM invoices WHERE status = 'pending'"
    ) as c:
        row = await c.fetchone()
        pending_invoices_count = row[0] if row else 0
        pending_amount = row[1] if row else 0

    async with db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM invoices WHERE status = 'rejected'"
    ) as c:
        row = await c.fetchone()
        rejected_invoices_count = row[0] if row else 0
        rejected_amount = row[1] if row else 0

    async with db.execute(
        "SELECT COUNT(*), COALESCE(SUM(amount), 0) FROM invoices WHERE status = 'cancelled'"
    ) as c:
        row = await c.fetchone()
        cancelled_invoices_count = row[0] if row else 0
        cancelled_amount = row[1] if row else 0

    async with db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(amount), 0) 
        FROM invoices 
        WHERE status = 'approved' 
          AND (target_email = 'TOPUP' OR (duration_days = 0 AND data_gb = 0))
        """
    ) as c:
        row = await c.fetchone()
        topups_count = row[0] if row else 0
        topups_revenue = row[1] if row else 0

    async with db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(amount), 0) 
        FROM invoices 
        WHERE status = 'approved' 
          AND (target_email IS NULL OR target_email != 'TOPUP') 
          AND (duration_days > 0 OR data_gb > 0)
        """
    ) as c:
        row = await c.fetchone()
        subs_sales_count = row[0] if row else 0
        subs_sales_revenue = row[1] if row else 0

    async with db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(amount), 0) 
        FROM invoices 
        WHERE status = 'approved' AND payment_method = 'card'
        """
    ) as c:
        row = await c.fetchone()
        card_count = row[0] if row else 0
        card_revenue = row[1] if row else 0

    async with db.execute(
        """
        SELECT COUNT(*), COALESCE(SUM(amount), 0) 
        FROM invoices 
        WHERE status = 'approved' AND payment_method = 'wallet'
        """
    ) as c:
        row = await c.fetchone()
        wallet_count = row[0] if row else 0
        wallet_revenue = row[1] if row else 0

    async with db.execute("SELECT COALESCE(SUM(balance), 0) FROM wallets") as c:
        row = await c.fetchone()
        total_wallets_balance = row[0] if row else 0

    async with db.execute(
        "SELECT COUNT(*) FROM ip_violations WHERE suspended = 1"
    ) as c:
        row = await c.fetchone()
        suspended_count = row[0] if row else 0

    async with db.execute("SELECT COUNT(*) FROM bot_admins") as c:
        row = await c.fetchone()
        admins_count = row[0] if row else 0

    active_inbounds = await get_active_inbound_ids()

    return {
        "total_users": total_users,
        "users_today": users_today,
        "users_week": users_week,
        "users_month": users_month,
        "total_invoices_count": total_invoices_count,
        "total_invoices_amount": total_invoices_amount,
        "paid_invoices_count": paid_invoices_count,
        "paid_revenue": paid_revenue,
        "pending_invoices_count": pending_invoices_count,
        "pending_amount": pending_amount,
        "rejected_invoices_count": rejected_invoices_count,
        "rejected_amount": rejected_amount,
        "cancelled_invoices_count": cancelled_invoices_count,
        "cancelled_amount": cancelled_amount,
        "topups_count": topups_count,
        "topups_revenue": topups_revenue,
        "subs_sales_count": subs_sales_count,
        "subs_sales_revenue": subs_sales_revenue,
        "card_count": card_count,
        "card_revenue": card_revenue,
        "wallet_count": wallet_count,
        "wallet_revenue": wallet_revenue,
        "total_wallets_balance": total_wallets_balance,
        "suspended_count": suspended_count,
        "admins_count": admins_count,
        "active_inbounds_count": len(active_inbounds),
    }


def generate_random_code(length: int = 8) -> str:
    chars = string.ascii_uppercase + string.digits
    chars = chars.replace("0", "").replace("O", "").replace("1", "").replace("I", "")
    return "".join(random.choice(chars) for _ in range(length))


def parse_discount_rules(rules_raw: str | dict[str, Any] | None) -> dict[str, Any]:
    if isinstance(rules_raw, dict):
        return rules_raw
    if isinstance(rules_raw, str) and rules_raw.strip():
        try:
            return json.loads(rules_raw)
        except Exception:
            return {}
    return {}


async def create_discount_code(
    code: str,
    discount_percent: int,
    max_uses: int = -1,
    rules: dict[str, Any] | None = None,
) -> bool:
    clean_code = code.strip().upper()
    if not clean_code:
        return False

    rules_dict = rules or {}
    disc_type = rules_dict.get("discount_type", "percent")
    if disc_type == "percent":
        if discount_percent < 1 or discount_percent > 100:
            return False
    elif disc_type == "fixed":
        fixed_amt = rules_dict.get("amount", 0)
        if fixed_amt <= 0:
            return False

    db = await get_db()
    try:
        await db.execute(
            """
            INSERT INTO discount_codes (code, discount_percent, max_uses, used_count, is_active, rules)
            VALUES (?, ?, ?, 0, 1, ?)
            """,
            (
                clean_code,
                discount_percent,
                max_uses,
                json.dumps(rules_dict, ensure_ascii=False),
            ),
        )
        await db.commit()
        return True
    except Exception:
        return False


async def get_discount_code(code: str) -> dict[str, Any] | None:
    clean_code = code.strip().upper()
    db = await get_db()
    cursor = await db.execute(
        "SELECT * FROM discount_codes WHERE code = ?", (clean_code,)
    )
    row = await cursor.fetchone()
    if row:
        dc = dict(row)
        dc["rules"] = parse_discount_rules(dc.get("rules"))
        return dc
    return None


async def list_discount_codes() -> list[dict[str, Any]]:
    db = await get_db()
    cursor = await db.execute("SELECT * FROM discount_codes ORDER BY created_at DESC")
    rows = await cursor.fetchall()
    result = []
    for row in rows:
        dc = dict(row)
        dc["rules"] = parse_discount_rules(dc.get("rules"))
        result.append(dc)
    return result


async def update_discount_code(
    code: str,
    discount_percent: int | None = None,
    max_uses: int | None = None,
    is_active: bool | None = None,
    rules: dict[str, Any] | None = None,
) -> bool:
    clean_code = code.strip().upper()
    current = await get_discount_code(clean_code)
    if not current:
        return False

    new_percent = (
        discount_percent
        if discount_percent is not None
        else current["discount_percent"]
    )
    new_max = max_uses if max_uses is not None else current["max_uses"]
    new_active = int(is_active) if is_active is not None else current["is_active"]
    new_rules = json.dumps(
        rules if rules is not None else current.get("rules", {}),
        ensure_ascii=False,
    )

    db = await get_db()
    await db.execute(
        """
        UPDATE discount_codes
        SET discount_percent = ?, max_uses = ?, is_active = ?, rules = ?
        WHERE code = ?
        """,
        (new_percent, new_max, new_active, new_rules, clean_code),
    )
    await db.commit()
    return True


async def delete_discount_code(code: str) -> bool:
    clean_code = code.strip().upper()
    db = await get_db()
    cursor = await db.execute(
        "DELETE FROM discount_codes WHERE code = ?", (clean_code,)
    )
    await db.commit()
    return cursor.rowcount > 0


async def get_user_discount_usage_count(code: str, tg_id: int) -> int:
    clean_code = code.strip().upper()
    db = await get_db()
    cursor = await db.execute(
        "SELECT usage_count FROM discount_usage WHERE code = ? AND tg_id = ?",
        (clean_code, tg_id),
    )
    row = await cursor.fetchone()
    used = row[0] if row and row[0] is not None else 0

    cursor = await db.execute(
        "SELECT COUNT(*) FROM invoices WHERE tg_id = ? AND UPPER(discount_code) = ? AND status = 'approved'",
        (tg_id, clean_code),
    )
    inv_row = await cursor.fetchone()
    inv_count = inv_row[0] if inv_row else 0
    return max(used, inv_count)


async def has_user_used_discount(code: str, tg_id: int, max_allowed: int = 1) -> bool:
    if max_allowed == -1:
        return False
    used_count = await get_user_discount_usage_count(code, tg_id)
    return used_count >= max_allowed


def calculate_discount_amount(
    dc: dict[str, Any], original_price: int
) -> tuple[int, int]:
    rules = dc.get("rules") or {}
    disc_type = rules.get("discount_type", "percent")
    if disc_type == "fixed":
        fixed_val = int(rules.get("amount", 0))
        discount_amount = min(fixed_val, original_price)
    else:
        percent = int(rules.get("amount") or dc.get("discount_percent", 0))
        discount_amount = int(round(original_price * percent / 100))
        max_cap = rules.get("max_discount_amount")
        if max_cap and int(max_cap) > 0:
            discount_amount = min(discount_amount, int(max_cap))

    final_price = max(0, original_price - discount_amount)
    return discount_amount, final_price


async def validate_discount_code(
    code: str,
    tg_id: int | None = None,
    order_context: dict[str, Any] | None = None,
) -> tuple[bool, str, dict[str, Any] | None]:
    from utils.formatting import format_price, to_persian_digits

    clean_code = code.strip().upper()
    if not clean_code:
        return False, "❌ کد تخفیف نمی‌تواند خالی باشد.", None

    dc = await get_discount_code(clean_code)
    if not dc:
        return False, "❌ کد تخفیف وارد شده معتبر نیست.", None

    if not dc.get("is_active"):
        return False, "❌ این کد تخفیف غیرفعال شده است.", None

    max_uses = dc.get("max_uses", -1)
    used_count = dc.get("used_count", 0)

    if max_uses is not None and max_uses > 0 and used_count >= max_uses:
        return False, "❌ ظرفیت استفاده از این کد تخفیف به پایان رسیده است.", None

    rules = dc.get("rules") or {}

    expires_at_str = rules.get("expires_at")
    if expires_at_str:
        try:
            exp_dt = datetime.fromisoformat(expires_at_str)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            now_dt = datetime.now(timezone.utc)
            if now_dt > exp_dt:
                return (
                    False,
                    "❌ مهلت زمانی استفاده از این کد تخفیف به پایان رسیده است.",
                    None,
                )
        except Exception:
            pass

    if tg_id is not None:
        max_per_user = rules.get("max_uses_per_user", 1)
        if await has_user_used_discount(clean_code, tg_id, max_allowed=max_per_user):
            if max_per_user == 1:
                return False, "❌ شما قبلاً یک‌بار از این کد تخفیف استفاده کرده‌اید.", None
            return (
                False,
                f"❌ شما قبلاً به حداکثر سقف مجاز استفاده از این کد تخفیف ({to_persian_digits(max_per_user)} بار) رسیده‌اید.",
                None,
            )

    if tg_id is not None and rules.get("first_time_only"):
        db = await get_db()
        cursor = await db.execute(
            "SELECT 1 FROM invoices WHERE tg_id = ? AND status = 'approved' LIMIT 1",
            (tg_id,),
        )
        if await cursor.fetchone():
            return (
                False,
                "❌ این کد تخفیف مخصوص اولین خرید کاربران جدید می‌باشد.",
                None,
            )

    allowed_users = rules.get("allowed_users")
    if tg_id is not None and allowed_users:
        user = await get_user(tg_id)
        user_uname = (user.get("username") or "").lower().lstrip("@") if user else ""
        matched = False
        for au in allowed_users:
            au_str = str(au).strip().lower().lstrip("@")
            if au_str == str(tg_id) or (user_uname and au_str == user_uname):
                matched = True
                break
        if not matched:
            return (
                False,
                "❌ این کد تخفیف برای حساب کاربری شما مجاز نمی‌باشد.",
                None,
            )

    if order_context:
        order_type = rules.get("order_type", "all")
        is_renewal = bool(order_context.get("is_renewal", False))
        if order_type == "new" and is_renewal:
            return (
                False,
                "❌ این کد تخفیف فقط برای «خرید اشتراک جدید» قابل استفاده است.",
                None,
            )
        if order_type == "renew" and not is_renewal:
            return (
                False,
                "❌ این کد تخفیف فقط برای «تمدید اشتراک» قابل استفاده است.",
                None,
            )

        min_gb = rules.get("min_gb")
        if min_gb is not None and min_gb > 0:
            actual_gb = order_context.get("data_gb", 0)
            if actual_gb < min_gb:
                return (
                    False,
                    f"❌ این کد تخفیف فقط برای سفارش‌های حداقل {to_persian_digits(min_gb)} گیگابایت معتبر است.",
                    None,
                )

        max_gb = rules.get("max_gb")
        if max_gb is not None and max_gb > 0:
            actual_gb = order_context.get("data_gb", 0)
            if actual_gb > max_gb:
                return (
                    False,
                    f"❌ این کد تخفیف فقط برای سفارش‌های حداکثر {to_persian_digits(max_gb)} گیگابایت معتبر است.",
                    None,
                )

        allowed_durations = rules.get("allowed_durations")
        if allowed_durations and isinstance(allowed_durations, list):
            actual_dur = order_context.get("duration_days")
            if actual_dur not in allowed_durations:
                durs_str = "، ".join(
                    f"{to_persian_digits(d)} روزه" for d in sorted(allowed_durations)
                )
                return (
                    False,
                    f"❌ این کد تخفیف فقط برای دوره‌های {durs_str} معتبر است.",
                    None,
                )

        min_amount = rules.get("min_amount")
        if min_amount is not None and min_amount > 0:
            actual_amount = order_context.get("original_price", 0)
            if actual_amount < min_amount:
                return (
                    False,
                    f"❌ این کد تخفیف فقط برای سفارش‌های با حداقل مبلغ {format_price(min_amount)} معتبر است.",
                    None,
                )

        allowed_groups = rules.get("allowed_groups")
        if allowed_groups and isinstance(allowed_groups, list):
            from services import xui_api

            matched_group = False
            ctx_group = order_context.get("client_group")
            if ctx_group:
                if ctx_group in allowed_groups:
                    matched_group = True
            elif order_context.get("client_email"):
                try:
                    c = await xui_api.get_client(order_context["client_email"])
                    if c and c.get("group") in allowed_groups:
                        matched_group = True
                except Exception:
                    pass
            elif tg_id is not None:
                try:
                    clients = await xui_api.get_clients_by_tg_id(tg_id)
                    for c in clients:
                        if c.get("group") in allowed_groups:
                            matched_group = True
                            break
                except Exception:
                    pass
            if not matched_group:
                grps_str = "، ".join(allowed_groups)
                return (
                    False,
                    f"❌ این کد تخفیف مخصوص کاربران گروه {grps_str} می‌باشد.",
                    None,
                )

    return True, "✅ کد تخفیف معتبر است.", dc


async def increment_discount_usage(code: str, tg_id: int | None = None) -> None:
    clean_code = code.strip().upper()
    db = await get_db()
    await db.execute(
        "UPDATE discount_codes SET used_count = used_count + 1 WHERE code = ?",
        (clean_code,),
    )
    if tg_id is not None:
        await db.execute(
            """INSERT INTO discount_usage (code, tg_id, used_at, usage_count)
               VALUES (?, ?, datetime('now'), 1)
               ON CONFLICT(code, tg_id) DO UPDATE SET
                   usage_count = usage_count + 1,
                   used_at = datetime('now')""",
            (clean_code, tg_id),
        )
    await db.commit()


async def get_bank_sms_config() -> dict[str, Any]:
    from config import (
        BANK_SMS_WEBHOOK_HOST,
        BANK_SMS_WEBHOOK_PORT,
        BANK_SMS_WEBHOOK_SECRET,
        BANK_SMS_WEBHOOK_URL,
    )

    db = await get_db()
    cursor = await db.execute(
        "SELECT key, value FROM settings WHERE key LIKE 'bank_sms_%'"
    )
    rows = await cursor.fetchall()
    s_map = {r["key"]: r["value"] for r in rows}

    enabled = s_map.get("bank_sms_enabled", "1") == "1"
    random_suffix = s_map.get("bank_sms_random_suffix_enabled", "1") == "1"
    secret_key = s_map.get("bank_sms_secret_key", BANK_SMS_WEBHOOK_SECRET)
    custom_url = s_map.get("bank_sms_custom_url", BANK_SMS_WEBHOOK_URL)
    port = int(s_map.get("bank_sms_port", str(BANK_SMS_WEBHOOK_PORT)))
    host = s_map.get("bank_sms_host", BANK_SMS_WEBHOOK_HOST)

    return {
        "enabled": enabled,
        "auto_approve_enabled": enabled,
        "random_suffix_enabled": random_suffix,
        "secret_key": secret_key,
        "api_key": secret_key,
        "custom_url": custom_url,
        "custom_webhook_url": custom_url,
        "port": port,
        "host": host,
    }


async def set_bank_sms_config(key: str, value: str) -> None:
    if key in ("auto_approve_enabled", "enabled"):
        await set_setting("bank_sms_enabled", str(value))
    elif key in ("api_key", "secret_key"):
        await set_setting("bank_sms_secret_key", str(value))
    elif key in ("custom_url", "custom_webhook_url"):
        await set_setting("bank_sms_custom_url", str(value))
    else:
        await set_setting(f"bank_sms_{key}", str(value))


async def generate_unique_card_amount(base_amount: int) -> int:
    cfg = await get_bank_sms_config()
    if not cfg.get("random_suffix_enabled", True):
        return base_amount

    db = await get_db()
    cursor = await db.execute(
        """SELECT amount FROM invoices
           WHERE status IN ('pending', 'under_review')
             AND expires_at > datetime('now')
             AND payment_method = 'card'"""
    )
    rows = await cursor.fetchall()
    existing_amounts = {r["amount"] for r in rows}

    available_deltas = [
        d for d in range(1, 300) if (base_amount + d) not in existing_amounts
    ]
    if available_deltas:
        return base_amount + random.choice(available_deltas)

    return base_amount + random.randint(1, 300)


async def find_pending_card_invoice_by_amount(
    amount_toman: int,
) -> dict[str, Any] | None:
    db = await get_db()
    cursor = await db.execute(
        """SELECT * FROM invoices
           WHERE amount = ?
             AND status IN ('pending', 'under_review')
             AND expires_at > datetime('now')
             AND payment_method = 'card'
           ORDER BY CASE WHEN status = 'under_review' THEN 0 ELSE 1 END, created_at ASC
           LIMIT 1""",
        (amount_toman,),
    )
    row = await cursor.fetchone()
    return dict(row) if row else None


async def is_sms_fingerprint_processed(fingerprint: str) -> bool:
    db = await get_db()
    cursor = await db.execute(
        "SELECT 1 FROM bank_sms_transactions WHERE fingerprint = ? LIMIT 1",
        (fingerprint,),
    )
    row = await cursor.fetchone()
    return row is not None


async def record_bank_sms_transaction(
    fingerprint: str,
    amount_toman: int,
    amount_rial: int,
    sender: str | None,
    account_number: str | None,
    balance_rial: int | None,
    timestamp_str: str | None,
    raw_sms: str | None,
    received_at: str | None,
    status: str,
    invoice_id: str | None = None,
) -> int:
    db = await get_db()
    cursor = await db.execute(
        """INSERT INTO bank_sms_transactions (
               fingerprint, amount_toman, amount_rial, sender,
               account_number, balance_rial, timestamp_str, raw_sms,
               received_at, invoice_id, status
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            fingerprint,
            amount_toman,
            amount_rial,
            sender,
            account_number,
            balance_rial,
            timestamp_str,
            raw_sms,
            received_at,
            invoice_id,
            status,
        ),
    )
    await db.commit()
    return cursor.lastrowid or 0


async def get_recent_bank_sms_transactions(limit: int = 10) -> list[dict[str, Any]]:
    await clean_orphaned_bank_sms_transactions()
    db = await get_db()
    cursor = await db.execute(
        """SELECT t.*, i.tg_id, u.username, u.full_name
           FROM bank_sms_transactions t
           LEFT JOIN invoices i ON t.invoice_id = i.id
           LEFT JOIN users u ON i.tg_id = u.tg_id
           ORDER BY t.id DESC LIMIT ?""",
        (limit,),
    )
    rows = await cursor.fetchall()
    return [dict(r) for r in rows]


async def delete_bank_sms_transaction(tx_id: int) -> bool:
    """Delete a specific bank SMS transaction by its ID."""
    db = await get_db()
    cursor = await db.execute(
        "DELETE FROM bank_sms_transactions WHERE id = ?", (tx_id,)
    )
    await db.commit()
    return cursor.rowcount > 0


async def clear_all_bank_sms_transactions() -> int:
    """Clear all bank SMS transaction records."""
    db = await get_db()
    cursor = await db.execute("DELETE FROM bank_sms_transactions")
    await db.commit()
    return cursor.rowcount


async def clear_unmatched_bank_sms_transactions() -> int:
    """Clear bank SMS transactions that did not match any invoice."""
    db = await get_db()
    cursor = await db.execute(
        "DELETE FROM bank_sms_transactions WHERE status = 'unmatched'"
    )
    await db.commit()
    return cursor.rowcount


async def clean_orphaned_bank_sms_transactions() -> int:
    """Remove bank SMS transactions pointing to invoices that no longer exist in invoices table."""
    db = await get_db()
    cursor = await db.execute(
        """DELETE FROM bank_sms_transactions
           WHERE invoice_id IS NOT NULL
             AND invoice_id NOT IN (SELECT id FROM invoices)"""
    )
    await db.commit()
    return cursor.rowcount


async def get_bank_sms_stats() -> dict[str, int]:
    db = await get_db()
    cursor = await db.execute(
        """SELECT
             COUNT(*) as total,
             COUNT(CASE WHEN status = 'success' THEN 1 END) as success_count,
             COUNT(CASE WHEN status = 'unmatched' THEN 1 END) as unmatched_count,
             COUNT(CASE WHEN status = 'already_processed' THEN 1 END) as duplicate_count
           FROM bank_sms_transactions"""
    )
    row = await cursor.fetchone()
    if not row:
        return {
            "total": 0,
            "success_count": 0,
            "unmatched_count": 0,
            "duplicate_count": 0,
        }
    return {
        "total": row["total"] or 0,
        "success_count": row["success_count"] or 0,
        "unmatched_count": row["unmatched_count"] or 0,
        "duplicate_count": row["duplicate_count"] or 0,
    }


DEFAULT_WINBACK_EXPIRED_MSG = (
    "🎁 <b>هدیه بازگشت ویژه شما</b>\n\n"
    "چند روزی است که اشتراک شما به پایان رسیده؛ برای بازگشت سریع‌تر، "
    "یک کد تخفیف اختصاصی <b>{discount}</b> برایتان آماده کرده‌ایم.\n\n"
    "🏷 <b>کد تخفیف اختصاصی:</b> <code>{code}</code>\n"
    "⏳ <b>مهلت استفاده:</b> {hours} ساعت (یک‌بارمصرف)\n\n"
    "از دکمه‌های زیر برای کپی کد و خرید یا تمدید استفاده کنید."
)

DEFAULT_WINBACK_TEST_MSG = (
    "🎁 <b>تخفیف ویژه اولین خرید شما</b>\n\n"
    "امیدواریم از اشتراک تست رایگان راضی بوده باشید! "
    "یک کد تخفیف اختصاصی <b>{discount}</b> برای تهیه اشتراک اولتان آماده کرده‌ایم.\n\n"
    "🏷 <b>کد تخفیف اختصاصی:</b> <code>{code}</code>\n"
    "⏳ <b>مهلت استفاده:</b> {hours} ساعت (یک‌بارمصرف)\n\n"
    "کد را کپی کنید و هنگام خرید اشتراک وارد کنید."
)


def default_winback_config() -> dict[str, Any]:
    return {
        "enabled": False,
        "expired": {
            "enabled": True,
            "enabled_at": None,
            "delay_days": 5,
            "discount_type": "percent",
            "amount": 15,
            "validity_hours": 24,
            "cooldown_days": 30,
            "message": DEFAULT_WINBACK_EXPIRED_MSG,
        },
        "test": {
            "enabled": True,
            "enabled_at": None,
            "delay_hours": 48,
            "discount_type": "percent",
            "amount": 15,
            "validity_hours": 24,
            "cooldown_days": 30,
            "message": DEFAULT_WINBACK_TEST_MSG,
        },
    }


async def get_winback_config() -> dict[str, Any]:
    cfg = default_winback_config()
    raw = await get_setting("winback_config", "")
    if raw:
        try:
            saved = json.loads(raw)
            if isinstance(saved, dict):
                cfg["enabled"] = bool(saved.get("enabled", False))
                for sc in ("expired", "test"):
                    if isinstance(saved.get(sc), dict):
                        cfg[sc].update(saved[sc])
        except Exception:
            pass
    return cfg


async def set_winback_config(cfg: dict[str, Any]) -> dict[str, Any]:
    prev = await get_winback_config()
    now_iso = datetime.now(timezone.utc).isoformat()

    merged = default_winback_config()
    merged["enabled"] = bool(cfg.get("enabled", False))
    for sc in ("expired", "test"):
        if isinstance(cfg.get(sc), dict):
            merged[sc].update(cfg[sc])
        prev_sc = prev[sc]
        turning_on = (
            merged["enabled"] and not prev["enabled"] and merged[sc]["enabled"]
        ) or (merged[sc]["enabled"] and not prev_sc["enabled"])
        if turning_on and not merged[sc].get("enabled_at"):
            merged[sc]["enabled_at"] = now_iso
        elif merged[sc]["enabled"] and not prev_sc["enabled"]:
            merged[sc]["enabled_at"] = now_iso

    await set_setting("winback_config", json.dumps(merged, ensure_ascii=False))
    return merged


async def reset_winback_config() -> dict[str, Any]:
    cfg = default_winback_config()
    await set_setting("winback_config", json.dumps(cfg, ensure_ascii=False))
    return cfg


_SUB_LOG_UPDATABLE_COLS = {
    "tg_id",
    "sub_id",
    "source",
    "invoice_id",
    "total_gb",
    "used_bytes",
    "duration_days",
    "limit_ip",
    "expiry_time_ms",
    "status",
    "renew_count",
    "last_renewed_at",
    "expired_at",
    "expire_reason",
    "deleted_at",
    "delete_reason",
}


async def create_subscription_log(
    tg_id: int,
    email: str,
    total_gb: float,
    duration_days: int,
    expiry_time_ms: int,
    limit_ip: int = 1,
    sub_id: str = "",
    source: str = "purchase",
    invoice_id: str | None = None,
    status: str = "active",
    used_bytes: int = 0,
    renew_count: int = 0,
    created_at: str | None = None,
    last_renewed_at: str | None = None,
    expired_at: str | None = None,
    expire_reason: str = "",
    deleted_at: str | None = None,
    delete_reason: str = "",
) -> bool:
    if not email or "_test" in email:
        return False

    db = await get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    created_val = created_at or now_iso
    await db.execute(
        """
        INSERT INTO subscription_logs (
            tg_id, email, original_email, sub_id, source, invoice_id,
            total_gb, used_bytes, duration_days, limit_ip, expiry_time_ms,
            status, renew_count, created_at, updated_at, last_renewed_at,
            expired_at, expire_reason, deleted_at, delete_reason
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(email) DO UPDATE SET
            tg_id = excluded.tg_id,
            sub_id = CASE WHEN excluded.sub_id != '' THEN excluded.sub_id ELSE subscription_logs.sub_id END,
            invoice_id = COALESCE(excluded.invoice_id, subscription_logs.invoice_id),
            total_gb = excluded.total_gb,
            used_bytes = excluded.used_bytes,
            duration_days = CASE WHEN excluded.duration_days > 0 THEN excluded.duration_days ELSE subscription_logs.duration_days END,
            limit_ip = excluded.limit_ip,
            expiry_time_ms = excluded.expiry_time_ms,
            status = excluded.status,
            updated_at = excluded.updated_at,
            expired_at = COALESCE(excluded.expired_at, subscription_logs.expired_at),
            expire_reason = CASE WHEN excluded.expire_reason != '' THEN excluded.expire_reason ELSE subscription_logs.expire_reason END,
            deleted_at = COALESCE(excluded.deleted_at, subscription_logs.deleted_at),
            delete_reason = CASE WHEN excluded.delete_reason != '' THEN excluded.delete_reason ELSE subscription_logs.delete_reason END
        """,
        (
            int(tg_id),
            email,
            email,
            sub_id or "",
            source,
            invoice_id,
            float(total_gb),
            int(used_bytes),
            int(duration_days),
            int(limit_ip),
            int(expiry_time_ms),
            status,
            int(renew_count),
            created_val,
            now_iso,
            last_renewed_at,
            expired_at,
            expire_reason,
            deleted_at,
            delete_reason,
        ),
    )
    await db.commit()
    return True


async def record_subscription_renewal(
    email: str,
    total_gb: float,
    duration_days: int,
    expiry_time_ms: int,
    limit_ip: int | None = None,
    tg_id: int | None = None,
    invoice_id: str | None = None,
    reset_used: bool = False,
) -> bool:
    if not email or "_test" in email:
        return False

    db = await get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor = await db.execute(
        "SELECT id, limit_ip, used_bytes FROM subscription_logs WHERE email = ?",
        (email,),
    )
    row = await cursor.fetchone()
    if not row:
        if tg_id and tg_id > 0:
            return await create_subscription_log(
                tg_id=tg_id,
                email=email,
                total_gb=total_gb,
                duration_days=duration_days,
                expiry_time_ms=expiry_time_ms,
                limit_ip=limit_ip or 1,
                source="purchase",
                invoice_id=invoice_id,
                status="active",
                renew_count=1,
                last_renewed_at=now_iso,
            )
        return False

    new_limit_ip = int(limit_ip) if limit_ip else int(row["limit_ip"] or 1)
    new_used = 0 if reset_used else int(row["used_bytes"] or 0)
    await db.execute(
        """
        UPDATE subscription_logs
        SET total_gb = ?,
            used_bytes = ?,
            duration_days = CASE WHEN ? > 0 THEN ? ELSE duration_days END,
            limit_ip = ?,
            expiry_time_ms = ?,
            status = 'active',
            renew_count = renew_count + 1,
            last_renewed_at = ?,
            expired_at = NULL,
            expire_reason = '',
            deleted_at = NULL,
            delete_reason = '',
            invoice_id = COALESCE(?, invoice_id),
            updated_at = ?
        WHERE email = ?
        """,
        (
            float(total_gb),
            new_used,
            int(duration_days),
            int(duration_days),
            new_limit_ip,
            int(expiry_time_ms),
            now_iso,
            invoice_id,
            now_iso,
            email,
        ),
    )
    await db.commit()
    return True


async def update_subscription_log(email: str, **fields: Any) -> bool:
    if not email or "_test" in email:
        return False

    clean = {k: v for k, v in fields.items() if k in _SUB_LOG_UPDATABLE_COLS}
    if not clean:
        return False

    clean["updated_at"] = datetime.now(timezone.utc).isoformat()
    set_clause = ", ".join(f"{col} = ?" for col in clean)
    params = [*clean.values(), email]

    db = await get_db()
    cursor = await db.execute(
        f"UPDATE subscription_logs SET {set_clause} WHERE email = ?",
        params,
    )
    await db.commit()
    return cursor.rowcount > 0


async def mark_subscription_deleted(
    email: str,
    reason: str = "admin_delete",
    expired_at: str | None = None,
    expire_reason: str = "",
) -> bool:
    if not email or "_test" in email:
        return False

    db = await get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor = await db.execute(
        """
        UPDATE subscription_logs
        SET status = 'deleted',
            deleted_at = COALESCE(deleted_at, ?),
            delete_reason = CASE WHEN delete_reason = '' THEN ? ELSE delete_reason END,
            expired_at = COALESCE(expired_at, ?),
            expire_reason = CASE WHEN expire_reason = '' AND ? != '' THEN ? ELSE expire_reason END,
            updated_at = ?
        WHERE email = ?
        """,
        (now_iso, reason, expired_at, expire_reason, expire_reason, now_iso, email),
    )
    await db.commit()
    return cursor.rowcount > 0


async def sync_subscription_logs_from_clients(
    clients: list[dict[str, Any]],
    now_ms: int,
    notified_map: dict[tuple[str, str], float] | None = None,
) -> dict[str, int]:
    db = await get_db()
    now_dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    now_iso = now_dt.isoformat()
    notified_map = notified_map or {}

    ip_rows = await db.execute_fetchall(
        "SELECT email FROM ip_violations WHERE suspended = 1"
    )
    ip_suspended_emails = {str(r["email"]) for r in ip_rows}

    existing_rows = await db.execute_fetchall(
        "SELECT email, status, expired_at, expire_reason FROM subscription_logs"
    )
    existing_map = {str(r["email"]): dict(r) for r in existing_rows}

    seen_emails: set[str] = set()
    inserted = 0
    updated = 0
    marked_deleted = 0

    for c in clients:
        email = str(c.get("email") or "")
        if not email or "_test" in email:
            continue
        seen_emails.add(email)

        total_bytes = int(c.get("totalGB", 0) or 0)
        total_gb = round(total_bytes / (1024**3), 2) if total_bytes > 0 else 0.0
        used_bytes = int(c.get("up", 0) or 0) + int(c.get("down", 0) or 0)
        expiry_time = int(c.get("expiryTime", 0) or 0)
        limit_ip = int(c.get("limitIp", 0) or 0)
        sub_id = str(c.get("subId") or "")
        is_enabled = bool(c.get("enable", True))

        is_vol_exp = total_bytes > 0 and used_bytes >= total_bytes
        is_time_exp = expiry_time > 0 and now_ms >= expiry_time
        is_expired = is_vol_exp or is_time_exp

        prev = existing_map.get(email)
        expired_at: str | None = prev["expired_at"] if prev else None
        expire_reason: str = (prev["expire_reason"] or "") if prev else ""

        if is_expired:
            status = "expired"
            if not expire_reason:
                expire_reason = "volume" if is_vol_exp else "time"
            if not expired_at:
                if is_time_exp and expiry_time > 0:
                    expired_at = datetime.fromtimestamp(
                        expiry_time / 1000, tz=timezone.utc
                    ).isoformat()
                else:
                    notified_ts = notified_map.get((email, "expired_notice"))
                    expired_at = (
                        datetime.fromtimestamp(notified_ts, tz=timezone.utc).isoformat()
                        if notified_ts
                        else now_iso
                    )
        elif not is_enabled:
            if email in ip_suspended_emails or (prev and prev["status"] == "suspended"):
                status = "suspended"
            else:
                status = "disabled"
        else:
            status = "active"
            expired_at = None
            expire_reason = ""

        if prev:
            await db.execute(
                """
                UPDATE subscription_logs
                SET sub_id = CASE WHEN ? != '' THEN ? ELSE sub_id END,
                    total_gb = ?,
                    used_bytes = ?,
                    limit_ip = ?,
                    expiry_time_ms = ?,
                    status = ?,
                    expired_at = ?,
                    expire_reason = ?,
                    deleted_at = NULL,
                    delete_reason = '',
                    updated_at = ?
                WHERE email = ?
                """,
                (
                    sub_id,
                    sub_id,
                    total_gb,
                    used_bytes,
                    limit_ip,
                    expiry_time,
                    status,
                    expired_at,
                    expire_reason,
                    now_iso,
                    email,
                ),
            )
            updated += 1
        else:
            tg_id = await resolve_client_tg_id(c)
            if tg_id <= 0:
                continue
            created_raw = c.get("createdAt") or 0
            created_iso = (
                datetime.fromtimestamp(
                    (created_raw / 1000 if created_raw > 10**11 else created_raw),
                    tz=timezone.utc,
                ).isoformat()
                if created_raw
                else now_iso
            )
            dur_days = int(abs(expiry_time) / (86400 * 1000)) if expiry_time < 0 else 0
            await db.execute(
                """
                INSERT OR IGNORE INTO subscription_logs (
                    tg_id, email, original_email, sub_id, source,
                    total_gb, used_bytes, duration_days, limit_ip, expiry_time_ms,
                    status, renew_count, created_at, updated_at,
                    expired_at, expire_reason
                )
                VALUES (?, ?, ?, ?, 'panel_sync', ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    tg_id,
                    email,
                    email,
                    sub_id,
                    total_gb,
                    used_bytes,
                    dur_days,
                    limit_ip,
                    expiry_time,
                    status,
                    created_iso,
                    now_iso,
                    expired_at,
                    expire_reason,
                ),
            )
            inserted += 1

    for email, prev in existing_map.items():
        if prev["status"] != "deleted" and email not in seen_emails:
            await db.execute(
                """
                UPDATE subscription_logs
                SET status = 'deleted',
                    deleted_at = COALESCE(deleted_at, ?),
                    delete_reason = CASE WHEN delete_reason = '' THEN 'panel_removed' ELSE delete_reason END,
                    updated_at = ?
                WHERE email = ?
                """,
                (now_iso, now_iso, email),
            )
            marked_deleted += 1

    await db.commit()
    return {
        "inserted": inserted,
        "updated": updated,
        "marked_deleted": marked_deleted,
    }


async def get_user_subscription_logs_counts(tg_id: int) -> dict[str, int]:
    db = await get_db()
    rows = await db.execute_fetchall(
        """
        SELECT
            COUNT(*) AS total_cnt,
            SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active_cnt,
            SUM(CASE WHEN status IN ('expired', 'deleted') THEN 1 ELSE 0 END) AS ended_cnt
        FROM subscription_logs
        WHERE tg_id = ?
        """,
        (tg_id,),
    )
    if not rows:
        return {"all": 0, "active": 0, "ended": 0}
    r = rows[0]
    return {
        "all": int(r["total_cnt"] or 0),
        "active": int(r["active_cnt"] or 0),
        "ended": int(r["ended_cnt"] or 0),
    }


async def get_user_subscription_logs_paginated(
    tg_id: int,
    status_filter: str = "all",
    page: int = 0,
    page_size: int = 5,
) -> tuple[list[dict[str, Any]], int]:
    db = await get_db()
    where = "tg_id = ?"
    if status_filter == "active":
        where += " AND status = 'active'"
    elif status_filter == "ended":
        where += " AND status IN ('expired', 'deleted')"

    cnt_rows = await db.execute_fetchall(
        f"SELECT COUNT(*) AS cnt FROM subscription_logs WHERE {where}",
        (tg_id,),
    )
    total = int(cnt_rows[0]["cnt"]) if cnt_rows else 0

    offset = max(0, page) * page_size
    rows = await db.execute_fetchall(
        f"""
        SELECT *
        FROM subscription_logs
        WHERE {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ? OFFSET ?
        """,
        (tg_id, page_size, offset),
    )
    return [dict(r) for r in rows], total


async def get_subscription_log_by_id(log_id: int) -> dict[str, Any] | None:
    db = await get_db()
    rows = await db.execute_fetchall(
        "SELECT * FROM subscription_logs WHERE id = ?",
        (log_id,),
    )
    return dict(rows[0]) if rows else None


async def get_winback_candidates_data(now_ms: int | None = None) -> dict[str, Any]:
    db = await get_db()
    if now_ms is None:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

    sub_rows = await db.execute_fetchall(
        """
        SELECT tg_id, email, status, expiry_time_ms, expired_at, deleted_at
        FROM subscription_logs
        WHERE tg_id > 0
        """
    )
    non_expired_paid_users: set[int] = set()
    all_paid_log_users: set[int] = set()
    # tg_id -> (expired_at_iso, email, status)
    tracked_expired: dict[int, tuple[str, str, str]] = {}

    for r in sub_rows:
        uid = int(r["tg_id"])
        all_paid_log_users.add(uid)
        st = str(r["status"] or "")
        exp_ms = int(r["expiry_time_ms"] or 0)

        is_time_overdue = st == "active" and exp_ms > 0 and now_ms >= exp_ms
        if st in ("active", "disabled", "suspended") and not is_time_overdue:
            non_expired_paid_users.add(uid)
            continue

        exp_iso = str(r["expired_at"] or "")
        if not exp_iso and is_time_overdue:
            exp_iso = datetime.fromtimestamp(exp_ms / 1000, tz=timezone.utc).isoformat()
        if not exp_iso:
            continue

        effective_status = "expired" if is_time_overdue else st
        prev = tracked_expired.get(uid)
        if not prev or exp_iso > prev[0]:
            tracked_expired[uid] = (exp_iso, str(r["email"] or ""), effective_status)

    user_rows = await db.execute_fetchall(
        "SELECT tg_id, is_banned, test_used, last_test_at FROM users"
    )
    banned_ids: set[int] = set()
    test_users: list[tuple[int, str]] = []
    for r in user_rows:
        uid = int(r["tg_id"])
        if r["is_banned"]:
            banned_ids.add(uid)
        elif r["test_used"] and r["last_test_at"]:
            test_users.append((uid, str(r["last_test_at"])))

    buyer_rows = await db.execute_fetchall(
        """SELECT DISTINCT tg_id
           FROM invoices
           WHERE status = 'approved'
             AND COALESCE(target_email, '') != 'TOPUP'
             AND (duration_days > 0 OR data_gb > 0)"""
    )
    paid_buyer_ids = {int(r["tg_id"]) for r in buyer_rows}

    log_rows = await db.execute_fetchall(
        "SELECT tg_id, scenario, trigger_ref, sent_at FROM winback_logs ORDER BY sent_at ASC"
    )
    recent_logs: dict[tuple[int, str], tuple[str, set[str]]] = {}
    for r in log_rows:
        key = (int(r["tg_id"]), str(r["scenario"]))
        prev_sent, refs = recent_logs.get(key, ("", set()))
        sent_at = str(r["sent_at"] or prev_sent)
        if r["trigger_ref"]:
            refs.add(str(r["trigger_ref"]))
        recent_logs[key] = (sent_at, refs)

    return {
        "tracked_expired": tracked_expired,
        "non_expired_paid_users": non_expired_paid_users,
        "all_paid_log_users": all_paid_log_users,
        "banned_ids": banned_ids,
        "test_users": test_users,
        "paid_buyer_ids": paid_buyer_ids,
        "recent_logs": recent_logs,
    }


async def record_winback_log(
    tg_id: int, scenario: str, code: str, trigger_ref: str
) -> None:
    db = await get_db()
    now_iso = datetime.now(timezone.utc).isoformat()
    await db.execute(
        """INSERT INTO winback_logs (tg_id, scenario, code, trigger_ref, sent_at)
           VALUES (?, ?, ?, ?, ?)""",
        (tg_id, scenario, code.upper(), trigger_ref, now_iso),
    )
    await db.commit()


async def list_winback_discount_codes(limit: int = 20) -> list[dict[str, Any]]:
    all_codes = await list_discount_codes()
    wb_codes = [
        dc for dc in all_codes if (dc.get("rules") or {}).get("source") == "winback"
    ]
    return wb_codes[:limit]


async def get_winback_stats() -> dict[str, int]:
    db = await get_db()
    rows = await db.execute_fetchall(
        """
        SELECT
            w.scenario,
            COUNT(*) AS sent_count,
            SUM(
                CASE
                    WHEN COALESCE(d.used_count, 0) > 0
                      OR EXISTS (
                          SELECT 1 FROM invoices i
                          WHERE i.status = 'approved'
                            AND UPPER(COALESCE(i.discount_code, '')) = w.code
                      )
                    THEN 1 ELSE 0
                END
            ) AS used_count
        FROM winback_logs w
        LEFT JOIN discount_codes d ON d.code = w.code
        GROUP BY w.scenario
        """
    )
    stats = {
        "expired_sent": 0,
        "expired_used": 0,
        "test_sent": 0,
        "test_used": 0,
        "active_codes": 0,
    }
    for r in rows:
        sc = str(r["scenario"])
        if sc in ("expired", "test"):
            stats[f"{sc}_sent"] = int(r["sent_count"] or 0)
            stats[f"{sc}_used"] = int(r["used_count"] or 0)

    now_dt = datetime.now(timezone.utc)
    active_count = 0
    for dc in await list_winback_discount_codes(limit=500):
        if not dc.get("is_active"):
            continue
        if dc.get("max_uses", -1) > 0 and dc.get("used_count", 0) >= dc["max_uses"]:
            continue
        exp_str = (dc.get("rules") or {}).get("expires_at")
        if exp_str:
            try:
                exp_dt = datetime.fromisoformat(exp_str)
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                if now_dt > exp_dt:
                    continue
            except Exception:
                pass
        active_count += 1
    stats["active_codes"] = active_count
    return stats


async def cleanup_expired_winback_codes(grace_days: int = 7) -> int:
    now_dt = datetime.now(timezone.utc)
    cutoff = now_dt - timedelta(days=grace_days)
    removed = 0
    for dc in await list_winback_discount_codes(limit=1000):
        if dc.get("used_count", 0) > 0:
            continue
        exp_str = (dc.get("rules") or {}).get("expires_at")
        if not exp_str:
            continue
        try:
            exp_dt = datetime.fromisoformat(exp_str)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt < cutoff and await delete_discount_code(dc["code"]):
                removed += 1
        except Exception:
            continue
    return removed
