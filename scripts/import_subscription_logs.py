from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from db.database import close_db, get_db, init_db  # noqa: E402
from db.models import create_subscription_log  # noqa: E402
from services import xui_api  # noqa: E402


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _ms_to_iso(ts: int | float | None) -> str | None:
    if not ts or ts <= 0:
        return None
    sec = ts / 1000.0 if ts > 10**11 else float(ts)
    return datetime.fromtimestamp(sec, tz=timezone.utc).isoformat()


async def run_import(
    clients: list[dict[str, Any]] | None = None,
    dry_run: bool = False,
    now_ms: int | None = None,
) -> dict[str, int]:
    if not dry_run:
        await init_db()

    db = await get_db()
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    now_dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    now_iso = now_dt.isoformat()

    if clients is None:
        clients = await xui_api.list_clients()
        if not clients:
            # Verify X-UI connectivity so an outage fails loudly instead of importing 0 panel clients.
            await xui_api.list_inbounds()

    # Check if subscription_logs exists yet (important in --dry-run before first bot restart).
    tbl_rows = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='subscription_logs'"
    )
    has_sub_logs_table = bool(tbl_rows)

    existing_emails: set[str] = set()
    existing_invoice_ids: set[str] = set()
    if has_sub_logs_table:
        ex_rows = await db.execute_fetchall(
            "SELECT email, invoice_id FROM subscription_logs"
        )
        for r in ex_rows:
            existing_emails.add(str(r["email"]))
            if r["invoice_id"]:
                existing_invoice_ids.add(str(r["invoice_id"]))

    ip_rows = await db.execute_fetchall(
        "SELECT email FROM ip_violations WHERE suspended = 1"
    )
    ip_suspended = {str(r["email"]) for r in ip_rows}

    alert_rows = await db.execute_fetchall(
        "SELECT email, notified_at FROM notified_alerts WHERE alert_type = 'expired_notice'"
    )
    expired_notice_map = {str(r["email"]): str(r["notified_at"]) for r in alert_rows}

    inv_rows = await db.execute_fetchall(
        """
        SELECT id, tg_id, duration_days, data_gb, users_count, target_email, created_at
        FROM invoices
        WHERE status = 'approved'
          AND COALESCE(target_email, '') != 'TOPUP'
          AND (duration_days > 0 OR data_gb > 0)
        ORDER BY created_at ASC
        """
    )
    invoices = [dict(r) for r in inv_rows]

    invs_by_email: dict[str, list[dict[str, Any]]] = {}
    buyers_set: set[int] = set()
    for inv in invoices:
        buyers_set.add(int(inv["tg_id"]))
        em = str(inv.get("target_email") or "").strip()
        if em:
            invs_by_email.setdefault(em, []).append(inv)

    stats = {
        "xui_imported_active": 0,
        "xui_imported_expired": 0,
        "xui_imported_disabled": 0,
        "xui_imported_suspended": 0,
        "historical_named_imported": 0,
        "historical_legacy_imported": 0,
        "skipped_test": 0,
        "skipped_no_tg_id": 0,
        "skipped_existing": 0,
    }

    # Track live client creation times per user so we don't duplicate active subs as legacy rows.
    live_client_times_by_user: dict[int, list[datetime]] = {}
    seen_emails: set[str] = set(existing_emails)

    # Phase 1: Import current non-test clients from 3x-ui
    for c in clients:
        email = str(c.get("email") or "").strip()
        if not email:
            continue
        if "_test" in email:
            stats["skipped_test"] += 1
            continue

        tg_id = 0
        try:
            tg_id = int(c.get("tgId") or 0)
        except (TypeError, ValueError):
            tg_id = 0

        matched_invs = invs_by_email.get(email, [])
        if tg_id <= 0 and matched_invs:
            tg_id = int(matched_invs[-1]["tg_id"])
        if tg_id <= 0:
            stats["skipped_no_tg_id"] += 1
            continue

        created_iso = _ms_to_iso(c.get("createdAt"))
        if not created_iso and matched_invs:
            created_iso = str(matched_invs[0].get("created_at") or now_iso)
        if not created_iso:
            created_iso = now_iso

        created_dt = _parse_iso(created_iso)
        if created_dt:
            live_client_times_by_user.setdefault(tg_id, []).append(created_dt)

        if email in seen_emails:
            stats["skipped_existing"] += 1
            continue

        total_bytes = int(c.get("totalGB", 0) or 0)
        total_gb = round(total_bytes / (1024**3), 2) if total_bytes > 0 else 0.0
        used_bytes = int(c.get("up", 0) or 0) + int(c.get("down", 0) or 0)
        expiry_time = int(c.get("expiryTime", 0) or 0)
        limit_ip = int(c.get("limitIp", 0) or 0)
        sub_id = str(c.get("subId") or "")
        is_enabled = bool(c.get("enable", True))

        is_vol_exp = total_bytes > 0 and used_bytes >= total_bytes
        is_time_exp = expiry_time > 0 and now_ms >= expiry_time

        expired_at: str | None = None
        expire_reason = ""
        if is_vol_exp or is_time_exp:
            status = "expired"
            expire_reason = "volume" if is_vol_exp else "time"
            if is_time_exp and expiry_time > 0:
                expired_at = _ms_to_iso(expiry_time)
            else:
                expired_at = expired_notice_map.get(email) or now_iso
            stats["xui_imported_expired"] += 1
        elif not is_enabled:
            if email in ip_suspended:
                status = "suspended"
                stats["xui_imported_suspended"] += 1
            else:
                status = "disabled"
                stats["xui_imported_disabled"] += 1
        else:
            status = "active"
            stats["xui_imported_active"] += 1

        renew_count = len(matched_invs)
        last_renewed_at = (
            str(matched_invs[-1].get("created_at")) if matched_invs else None
        )
        invoice_id = str(matched_invs[-1]["id"]) if matched_invs else None
        duration_days = (
            int(matched_invs[-1].get("duration_days") or 0)
            if matched_invs
            else (int(abs(expiry_time) / (86400 * 1000)) if expiry_time < 0 else 0)
        )
        source = "purchase" if (matched_invs or tg_id in buyers_set) else "imported"

        if not dry_run:
            await create_subscription_log(
                tg_id=tg_id,
                email=email,
                total_gb=total_gb,
                duration_days=duration_days,
                expiry_time_ms=expiry_time,
                limit_ip=limit_ip,
                sub_id=sub_id,
                source=source,
                invoice_id=invoice_id,
                status=status,
                renew_count=renew_count,
                created_at=created_iso,
                last_renewed_at=last_renewed_at,
                expired_at=expired_at,
                expire_reason=expire_reason,
            )
        seen_emails.add(email)
        if invoice_id:
            existing_invoice_ids.add(invoice_id)

    # Phase 2a: Historical named subscriptions from invoices no longer on 3x-ui
    for em, inv_list in invs_by_email.items():
        if "_test" in em:
            stats["skipped_test"] += 1
            continue
        if em in seen_emails:
            continue
        first_inv = inv_list[0]
        last_inv = inv_list[-1]
        tg_id = int(last_inv["tg_id"])
        dur = int(last_inv.get("duration_days") or 0)
        gb = float(last_inv.get("data_gb") or 0)
        users_cnt = int(last_inv.get("users_count") or 1)
        created_iso = str(first_inv.get("created_at") or now_iso)
        last_created_dt = _parse_iso(str(last_inv.get("created_at") or "")) or now_dt
        est_exp_dt = (
            last_created_dt + timedelta(days=dur) if dur > 0 else last_created_dt
        )
        est_exp_iso = est_exp_dt.isoformat()
        est_exp_ms = int(est_exp_dt.timestamp() * 1000)

        if not dry_run:
            await create_subscription_log(
                tg_id=tg_id,
                email=em,
                total_gb=gb,
                duration_days=dur,
                expiry_time_ms=est_exp_ms,
                limit_ip=users_cnt,
                source="purchase",
                invoice_id=str(last_inv["id"]),
                status="deleted",
                renew_count=max(0, len(inv_list) - 1),
                created_at=created_iso,
                last_renewed_at=(
                    str(last_inv.get("created_at")) if len(inv_list) > 1 else None
                ),
                expired_at=est_exp_iso,
                expire_reason="time",
                deleted_at=est_exp_iso,
                delete_reason="historical_import",
            )
        seen_emails.add(em)
        stats["historical_named_imported"] += 1

    # Phase 2b: Historical new-purchase invoices with target_email IS NULL that already expired
    for inv in invoices:
        if str(inv.get("target_email") or "").strip():
            continue
        inv_id = str(inv["id"])
        legacy_email = f"legacy_{inv_id}"
        if legacy_email in seen_emails or inv_id in existing_invoice_ids:
            continue

        tg_id = int(inv["tg_id"])
        dur = int(inv.get("duration_days") or 0)
        gb = float(inv.get("data_gb") or 0)
        users_cnt = int(inv.get("users_count") or 1)
        created_dt = _parse_iso(str(inv.get("created_at") or ""))
        if not created_dt:
            continue

        # Skip if it likely matches a live X-UI client created near the same timestamp.
        matched_live = any(
            abs((ct - created_dt).total_seconds()) <= 900
            for ct in live_client_times_by_user.get(tg_id, [])
        )
        if matched_live:
            continue

        est_exp_dt = created_dt + timedelta(days=dur) if dur > 0 else created_dt
        if est_exp_dt > now_dt:
            continue

        est_exp_iso = est_exp_dt.isoformat()
        est_exp_ms = int(est_exp_dt.timestamp() * 1000)

        if not dry_run:
            await create_subscription_log(
                tg_id=tg_id,
                email=legacy_email,
                total_gb=gb,
                duration_days=dur,
                expiry_time_ms=est_exp_ms,
                limit_ip=users_cnt,
                source="purchase",
                invoice_id=inv_id,
                status="deleted",
                renew_count=0,
                created_at=created_dt.isoformat(),
                expired_at=est_exp_iso,
                expire_reason="time",
                deleted_at=est_exp_iso,
                delete_reason="historical_import",
            )
        seen_emails.add(legacy_email)
        stats["historical_legacy_imported"] += 1

    return stats


async def run_sync_duration(dry_run: bool = False) -> dict[str, int]:
    if not dry_run:
        await init_db()

    db = await get_db()
    tbl_rows = await db.execute_fetchall(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='subscription_logs'"
    )
    if not tbl_rows:
        return {
            "candidates": 0,
            "matched_exact": 0,
            "matched_near": 0,
            "unmatched": 0,
        }

    log_rows = await db.execute_fetchall(
        """
        SELECT id, tg_id, email, total_gb, created_at
        FROM subscription_logs
        WHERE COALESCE(duration_days, 0) <= 0
        """
    )

    inv_rows = await db.execute_fetchall(
        """
        SELECT id, tg_id, duration_days, data_gb, target_email, created_at
        FROM invoices
        WHERE status = 'approved'
          AND COALESCE(target_email, '') != 'TOPUP'
          AND duration_days > 0
        ORDER BY created_at ASC
        """
    )

    latest_by_email: dict[str, int] = {}
    unnamed_by_user: dict[int, list[tuple[int, int, datetime]]] = {}
    for inv in inv_rows:
        dur = int(inv["duration_days"] or 0)
        if dur <= 0:
            continue
        em = str(inv["target_email"] or "").strip()
        if em:
            latest_by_email[em] = dur
        else:
            inv_dt = _parse_iso(str(inv["created_at"] or ""))
            if inv_dt:
                unnamed_by_user.setdefault(int(inv["tg_id"]), []).append(
                    (dur, int(inv["data_gb"] or 0), inv_dt)
                )

    stats = {
        "candidates": len(log_rows),
        "matched_exact": 0,
        "matched_near": 0,
        "unmatched": 0,
    }
    now_iso = datetime.now(timezone.utc).isoformat()

    for row in log_rows:
        email = str(row["email"] or "").strip()
        matched_dur = latest_by_email.get(email)
        if matched_dur:
            stats["matched_exact"] += 1
        else:
            log_dt = _parse_iso(str(row["created_at"] or ""))
            log_gb = round(float(row["total_gb"] or 0))
            best_dur: int | None = None
            best_diff = 901.0
            if log_dt:
                for inv_dur, inv_gb, inv_dt in unnamed_by_user.get(
                    int(row["tg_id"]), []
                ):
                    if inv_gb != log_gb:
                        continue
                    diff = abs((inv_dt - log_dt).total_seconds())
                    if diff <= 900 and diff < best_diff:
                        best_diff = diff
                        best_dur = inv_dur
            if best_dur:
                matched_dur = best_dur
                stats["matched_near"] += 1
            else:
                stats["unmatched"] += 1
                continue

        if not dry_run:
            await db.execute(
                "UPDATE subscription_logs SET duration_days = ?, updated_at = ? WHERE id = ?",
                (matched_dur, now_iso, int(row["id"])),
            )

    if not dry_run:
        await db.commit()

    return stats


async def _main() -> None:
    parser = argparse.ArgumentParser(
        description="Import existing 3x-ui clients and historical invoices into subscription_logs."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without modifying the database.",
    )
    parser.add_argument(
        "--sync-duration",
        action="store_true",
        help="Only backfill duration_days for existing subscription_logs rows with duration_days = 0 from matching invoices.",
    )
    args = parser.parse_args()

    mode_label = "DRY-RUN (no changes written)" if args.dry_run else "LIVE"
    try:
        if args.sync_duration:
            print(f"=== Sync duration_days from Invoices [{mode_label}] ===")
            stats = await run_sync_duration(dry_run=args.dry_run)
            total_updated = stats["matched_exact"] + stats["matched_near"]
            print(f"Rows with duration_days=0 : {stats['candidates']}")
            print(f"Matched & updated         : {total_updated}")
            print(f"  - exact (target_email)  : {stats['matched_exact']}")
            print(f"  - near (same user+GB)   : {stats['matched_near']}")
            print(f"Unmatched (kept 0)        : {stats['unmatched']}")
            print("Done.")
            return

        print(f"=== Subscription Logs Import [{mode_label}] ===")
        stats = await run_import(dry_run=args.dry_run)
        total_xui = (
            stats["xui_imported_active"]
            + stats["xui_imported_expired"]
            + stats["xui_imported_disabled"]
            + stats["xui_imported_suspended"]
        )
        total_hist = (
            stats["historical_named_imported"] + stats["historical_legacy_imported"]
        )
        print(f"3x-ui clients imported : {total_xui}")
        print(f"  - active             : {stats['xui_imported_active']}")
        print(f"  - expired            : {stats['xui_imported_expired']}")
        print(f"  - disabled           : {stats['xui_imported_disabled']}")
        print(f"  - suspended          : {stats['xui_imported_suspended']}")
        print(f"Historical invoices    : {total_hist}")
        print(f"  - named emails       : {stats['historical_named_imported']}")
        print(f"  - legacy (no email)  : {stats['historical_legacy_imported']}")
        print(f"Skipped (test subs)    : {stats['skipped_test']}")
        print(f"Skipped (no tg_id)     : {stats['skipped_no_tg_id']}")
        print(f"Skipped (already exist): {stats['skipped_existing']}")
        print("Done.")
    finally:
        await close_db()
        await xui_api.close_client()


if __name__ == "__main__":
    asyncio.run(_main())
