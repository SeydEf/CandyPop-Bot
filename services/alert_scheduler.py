from __future__ import annotations

import asyncio
import logging
import math
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from db.models import (
    cleanup_expired_winback_codes,
    clear_notified_alerts,
    create_discount_code,
    delete_discount_code,
    get_alert_config,
    get_all_notified_alerts_map,
    get_global_discount_config,
    get_renewal_discount_config,
    get_winback_candidates_data,
    get_winback_config,
    is_global_discount_active,
    mark_subscription_deleted,
    record_notified_alert,
    record_scheduler_run,
    record_winback_log,
    remove_notified_alerts,
    resolve_client_tg_id,
    sync_subscription_logs_from_clients,
)
from services import xui_api
from utils.formatting import format_detailed_traffic, format_price, to_persian_digits

logger = logging.getLogger(__name__)

CONCURRENCY_LIMIT = 15


async def _process_single_client(
    client: dict[str, Any],
    now_ms: int,
    min_gb: float,
    min_days: int,
    auto_delete_days: int,
    low_gb_enabled: bool,
    expiring_days_enabled: bool,
    expired_notice_enabled: bool,
    auto_delete_enabled: bool,
    email_alerts: dict[str, set[str]],
    notified_map: dict[tuple[str, str], float],
    bot: Bot,
    semaphore: asyncio.Semaphore,
    renewal_discount_enabled: bool = False,
    renewal_discount_percent: int = 0,
    deleted_emails: set[str] | None = None,
) -> None:
    async with semaphore:
        email = client.get("email", "")

        if not email:
            return

        is_test_sub = "_test" in email

        tg_id = await resolve_client_tg_id(client)
        if not tg_id:
            return

        total = client.get("totalGB", 0)
        up = client.get("up", 0)
        down = client.get("down", 0)
        used = up + down

        expiry_time = client.get("expiryTime", 0)

        is_volume_expired = total > 0 and used >= total
        is_time_expired = expiry_time > 0 and now_ms >= expiry_time
        is_expired = is_volume_expired or is_time_expired

        client_alerts = email_alerts.setdefault(email, set())

        stale_alerts: list[str] = []

        if not is_expired and "expired_notice" in client_alerts:
            stale_alerts.append("expired_notice")

        if expiry_time < 0:
            for alert_type in list(client_alerts):
                if alert_type.startswith("expiring_day_"):
                    stale_alerts.append(alert_type)
        elif expiry_time > 0 and not is_time_expired:
            rem_ms = expiry_time - now_ms
            rem_days = int(rem_ms / (86400 * 1000))
            if rem_days >= 0:
                for alert_type in list(client_alerts):
                    if alert_type.startswith("expiring_day_"):
                        try:
                            day_val = int(alert_type.split("_")[2])
                            if rem_days > day_val:
                                stale_alerts.append(alert_type)
                        except (IndexError, ValueError):
                            pass

        if total == 0:
            for alert_type in list(client_alerts):
                if alert_type.startswith("low_gb_"):
                    stale_alerts.append(alert_type)
        elif total > 0 and not is_volume_expired:
            rem_bytes = max(0, total - used)
            rem_gb = rem_bytes / (1024**3)
            for alert_type in list(client_alerts):
                if alert_type.startswith("low_gb_"):
                    try:
                        gb_val = int(alert_type.split("_")[2])
                        if rem_gb > gb_val:
                            stale_alerts.append(alert_type)
                    except (IndexError, ValueError):
                        pass

        if stale_alerts:
            await remove_notified_alerts(email, stale_alerts)
            for sa in stale_alerts:
                client_alerts.discard(sa)
                notified_map.pop((email, sa), None)
            logger.info("Cleared stale alerts for %s: %s", email, stale_alerts)

        if is_test_sub and is_expired:
            text = (
                f"⌛️ <b>اشتراک تست رایگان شما به پایان رسید!</b>\n\n"
                f"🏷 <b>نام سرویس:</b> <code>{email}</code>\n\n"
                f"امیدواریم از کیفیت و سرعت سرویس رضایت داشته باشید. "
                f"برای ادامه استفاده، می‌توانید همین حالا از بخش «🛒 خرید اشتراک» سرویس اختصاصی خود را تهیه کنید."
            )

            keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="🛒 خرید اشتراک",
                            callback_data="buy_start",
                            style="success",
                        ),
                    ]
                ]
            )

            try:
                await bot.send_message(
                    chat_id=tg_id,
                    text=text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.warning(
                    "Failed to send test sub expired notice to %s: %s", email, e
                )

            try:
                logger.info("Auto-deleting expired test client %s", email)
                await xui_api.delete_client(email)
                await clear_notified_alerts(email)
                client_alerts.clear()
            except Exception as e:
                logger.error("Failed to delete expired test client %s: %s", email, e)

            return

        btn_renew_text = (
            f"🔄 تمدید اشتراک ({to_persian_digits(renewal_discount_percent)}٪ تخفیف)"
            if (renewal_discount_enabled and renewal_discount_percent > 0)
            else "🔄 تمدید اشتراک"
        )

        if is_expired:
            from db.models import get_reserved_renewal
            from services.renewal_service import activate_reserved_renewal

            res_rec = await get_reserved_renewal(email)
            if res_rec:
                logger.info(
                    "Found reserved renewal for expired client %s, auto-activating...",
                    email,
                )
                act_res = await activate_reserved_renewal(email, force=True, bot=bot)
                if act_res.get("status") == "activated":
                    logger.info("Successfully activated reserved renewal for %s", email)
                    return

            if expired_notice_enabled and "expired_notice" not in client_alerts:
                reason = (
                    "اتمام کامل حجم ترافیک"
                    if is_volume_expired
                    else "پایان مهلت زمانی اعتبار"
                )
                discount_text = (
                    f"\n\n🎁 <b>تخفیف ویژه تمدید:</b> هم‌اکنون می‌توانید با <b>{to_persian_digits(renewal_discount_percent)}٪ تخفیف ویژه</b>، اشتراک خود را تمدید کرده و مجدداً متصل شوید!"
                    if (renewal_discount_enabled and renewal_discount_percent > 0)
                    else ""
                )
                text = (
                    f"⛔️ <b>اشتراک شما غیرفعال و منقضی گردید!</b>\n\n"
                    f"🏷 <b>نام سرویس:</b> <code>{email}</code>\n"
                    f"📌 <b>علت انقضا:</b> {reason}\n\n"
                    f"اتصال سرویس شما قطع شده است. جهت اتصال مجدد و تمدید فوری اشتراک روی دکمه زیر کلیک کنید:"
                    f"{discount_text}"
                )
                keyboard = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=btn_renew_text,
                                callback_data=f"sub_renew_{email}",
                                style="success",
                            )
                        ]
                    ]
                )
                try:
                    await bot.send_message(
                        chat_id=tg_id,
                        text=text,
                        reply_markup=keyboard,
                        parse_mode="HTML",
                    )
                    await record_notified_alert(email, "expired_notice")
                    client_alerts.add("expired_notice")
                    notified_map[(email, "expired_notice")] = time.time()
                    logger.info("Sent expired_notice alert to %s (%s)", email, tg_id)
                except (TelegramForbiddenError, TelegramBadRequest):
                    pass
                except Exception as e:
                    logger.warning("Failed to send expired_notice to %s: %s", email, e)

            if auto_delete_enabled and auto_delete_days > 0:
                expired_days = 0.0

                if is_time_expired and expiry_time > 0:
                    time_days = (now_ms - expiry_time) / (86400 * 1000)
                    expired_days = max(expired_days, time_days)

                if is_volume_expired:
                    notified_ts = notified_map.get((email, "expired_notice"))
                    if notified_ts:
                        now_sec = now_ms / 1000
                        vol_days = (now_sec - notified_ts) / 86400
                        expired_days = max(expired_days, vol_days)

                if (
                    expired_days >= auto_delete_days
                    and "auto_deleted" not in client_alerts
                ):
                    try:
                        logger.info(
                            "Auto-deleting expired client %s (expired %.1f days ago, threshold %d days)",
                            email,
                            expired_days,
                            auto_delete_days,
                        )
                        await xui_api.delete_client(email)
                        if deleted_emails is not None:
                            deleted_emails.add(email)
                        if is_time_expired and expiry_time > 0:
                            exp_iso = datetime.fromtimestamp(
                                expiry_time / 1000, tz=timezone.utc
                            ).isoformat()
                            exp_reason = "time"
                        else:
                            notified_ts = notified_map.get((email, "expired_notice"))
                            exp_iso = (
                                datetime.fromtimestamp(
                                    notified_ts, tz=timezone.utc
                                ).isoformat()
                                if notified_ts
                                else datetime.fromtimestamp(
                                    now_ms / 1000, tz=timezone.utc
                                ).isoformat()
                            )
                            exp_reason = "volume"
                        await mark_subscription_deleted(
                            email,
                            reason="auto_delete",
                            expired_at=exp_iso,
                            expire_reason=exp_reason,
                        )
                        await clear_notified_alerts(email)
                        client_alerts.clear()

                        try:
                            del_text = (
                                f"🗑 <b>اطلاعیه حذف اشتراک منقضی‌شده</b>\n\n"
                                f"🏷 <b>نام سرویس:</b> <code>{email}</code>\n\n"
                                f"اشتراک فوق به دلیل گذشت بیش از {to_persian_digits(auto_delete_days)} روز "
                                f"از تاریخ انقضا، حذف گردید."
                            )
                            await bot.send_message(
                                chat_id=tg_id, text=del_text, parse_mode="HTML"
                            )
                        except Exception:
                            pass

                    except Exception as e:
                        logger.error(
                            "Failed to auto-delete expired client %s: %s", email, e
                        )

            return

        if low_gb_enabled and total > 0 and not is_test_sub:
            rem_bytes = max(0, total - used)
            rem_gb = rem_bytes / (1024**3)

            if 0 < rem_gb <= min_gb:
                step_gb = int(math.ceil(rem_gb))
                alert_key = f"low_gb_{step_gb}"

                if alert_key not in client_alerts:
                    rem_gb_str = format_detailed_traffic(rem_bytes)
                    step_title = (
                        f"کمتر از {to_persian_digits(step_gb)} گیگ"
                        if step_gb > 0
                        else "کمتر از ۱ گیگ"
                    )
                    discount_text = (
                        f"\n\n🎁 <b>پیشنهاد ویژه:</b> تمدید این اشتراک هم‌اکنون با <b>{to_persian_digits(renewal_discount_percent)}٪ تخفیف</b> محاسبه خواهد شد!"
                        if (renewal_discount_enabled and renewal_discount_percent > 0)
                        else ""
                    )
                    text = (
                        f"⚠️ <b>هشدار اتمام حجم ترافیک ({step_title})</b>\n\n"
                        f"🏷 <b>نام سرویس:</b> <code>{email}</code>\n"
                        f"📊 <b>حجم باقی‌مانده:</b> <b>{rem_gb_str}</b>\n\n"
                        f"ترافیک اشتراک شما روبه‌اتمام است. برای جلوگیری از قطعی سرویس، می‌توانید همین حالا آن را تمدید بفرمایید."
                        f"{discount_text}"
                    )
                    keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=btn_renew_text,
                                    callback_data=f"sub_renew_{email}",
                                    style="success",
                                )
                            ]
                        ]
                    )
                    try:
                        await bot.send_message(
                            chat_id=tg_id,
                            text=text,
                            reply_markup=keyboard,
                            parse_mode="HTML",
                        )
                        await record_notified_alert(email, alert_key)
                        client_alerts.add(alert_key)
                        logger.info("Sent %s alert to %s (%s)", alert_key, email, tg_id)
                    except (TelegramForbiddenError, TelegramBadRequest):
                        pass
                    except Exception as e:
                        logger.warning(
                            "Failed to send %s alert to %s: %s", alert_key, email, e
                        )

        if expiring_days_enabled and expiry_time > 0 and not is_test_sub:
            rem_ms = expiry_time - now_ms
            rem_days = int(rem_ms / (86400 * 1000))

            if 0 <= rem_days <= min_days:
                alert_key = f"expiring_day_{rem_days}"

                if alert_key not in client_alerts:
                    rem_days_str = (
                        f"{to_persian_digits(rem_days)} روز"
                        if rem_days > 0
                        else "کمتر از ۲۴ ساعت"
                    )
                    discount_text = (
                        f"\n\n🎁 <b>هدیه ویژه تمدید:</b> تمدید اشتراک شما هم‌اکنون شامل <b>{to_persian_digits(renewal_discount_percent)}٪ تخفیف اختصاصی</b> است. پیش از پایان مهلت از این تخفیف استفاده کنید!"
                        if (renewal_discount_enabled and renewal_discount_percent > 0)
                        else ""
                    )
                    text = (
                        f"⏳ <b>یادآور روزانه اتمام زمان اشتراک</b>\n\n"
                        f"🏷 <b>نام سرویس:</b> <code>{email}</code>\n"
                        f"⏱ <b>زمان باقی‌مانده:</b> <b>{rem_days_str}</b>\n\n"
                        f"مدت اعتبار اشتراک شما به زودی به پایان می‌رسد. جهت تمدید سرویس روی دکمه زیر کلیک نمایید."
                        f"{discount_text}"
                    )
                    keyboard = InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text=btn_renew_text,
                                    callback_data=f"sub_renew_{email}",
                                    style="success",
                                )
                            ]
                        ]
                    )
                    try:
                        await bot.send_message(
                            chat_id=tg_id,
                            text=text,
                            reply_markup=keyboard,
                            parse_mode="HTML",
                        )
                        await record_notified_alert(email, alert_key)
                        client_alerts.add(alert_key)
                        logger.info("Sent %s alert to %s (%s)", alert_key, email, tg_id)
                    except (TelegramForbiddenError, TelegramBadRequest):
                        pass
                    except Exception as e:
                        logger.warning(
                            "Failed to send %s alert to %s: %s", alert_key, email, e
                        )


_WINBACK_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _parse_utc_iso(iso_str: str | None) -> datetime | None:
    if not iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def format_winback_discount_label(discount_type: str, amount: int) -> str:
    if discount_type == "fixed":
        return format_price(amount)
    return f"{to_persian_digits(amount)}٪"


def format_winback_message(
    template: str,
    code: str,
    discount_type: str,
    amount: int,
    validity_hours: int,
) -> str:
    discount_str = format_winback_discount_label(discount_type, amount)
    return (
        template.replace("{code}", code)
        .replace("{discount}", discount_str)
        .replace("{hours}", to_persian_digits(validity_hours))
    )


def select_winback_targets(
    cfg: dict[str, Any],
    candidates: dict[str, Any],
    now_dt: datetime,
    global_discount_blocks_coupons: bool = False,
) -> list[tuple[int, str, str, str, bool]]:
    if not cfg.get("enabled", False) or global_discount_blocks_coupons:
        return []

    banned_ids: set[int] = candidates.get("banned_ids", set())
    non_expired_paid_users: set[int] = candidates.get("non_expired_paid_users", set())
    all_paid_log_users: set[int] = candidates.get("all_paid_log_users", set())
    tracked_expired: dict[int, tuple[str, str, str]] = candidates.get(
        "tracked_expired", {}
    )
    test_users: list[tuple[int, str]] = candidates.get("test_users", [])
    paid_buyer_ids: set[int] = candidates.get("paid_buyer_ids", set())
    recent_logs: dict[tuple[int, str], tuple[str, set[str]]] = candidates.get(
        "recent_logs", {}
    )

    # (tg_id, scenario, trigger_ref, last_email, can_renew_directly)
    targets: list[tuple[int, str, str, str, bool]] = []

    exp_cfg = cfg.get("expired") or {}
    if exp_cfg.get("enabled", False):
        exp_enabled_at = _parse_utc_iso(exp_cfg.get("enabled_at"))
        delay_td = timedelta(days=max(1, int(exp_cfg.get("delay_days", 5))))
        cooldown_td = timedelta(days=max(0, int(exp_cfg.get("cooldown_days", 30))))

        for tg_id, (expired_at_iso, last_email, last_status) in tracked_expired.items():
            if tg_id in banned_ids or tg_id in non_expired_paid_users:
                continue
            exp_dt = _parse_utc_iso(expired_at_iso)
            if not exp_dt:
                continue
            if exp_enabled_at and exp_dt < exp_enabled_at:
                continue
            if now_dt - exp_dt < delay_td:
                continue
            last_sent_iso, sent_refs = recent_logs.get((tg_id, "expired"), ("", set()))
            if expired_at_iso in sent_refs:
                continue
            last_sent_dt = _parse_utc_iso(last_sent_iso)
            if last_sent_dt and cooldown_td.total_seconds() > 0:
                if now_dt - last_sent_dt < cooldown_td:
                    continue
            can_renew = bool(last_email) and last_status == "expired"
            targets.append((tg_id, "expired", expired_at_iso, last_email, can_renew))

    test_cfg = cfg.get("test") or {}
    if test_cfg.get("enabled", False):
        test_enabled_at = _parse_utc_iso(test_cfg.get("enabled_at"))
        delay_td = timedelta(hours=max(1, int(test_cfg.get("delay_hours", 48))))
        cooldown_td = timedelta(days=max(0, int(test_cfg.get("cooldown_days", 30))))

        for tg_id, last_test_at_iso in test_users:
            if (
                tg_id in banned_ids
                or tg_id in paid_buyer_ids
                or tg_id in all_paid_log_users
            ):
                continue
            test_dt = _parse_utc_iso(last_test_at_iso)
            if not test_dt:
                continue
            if test_enabled_at and test_dt < test_enabled_at:
                continue
            if now_dt - test_dt < delay_td:
                continue
            last_sent_iso, sent_refs = recent_logs.get((tg_id, "test"), ("", set()))
            if last_test_at_iso in sent_refs:
                continue
            last_sent_dt = _parse_utc_iso(last_sent_iso)
            if last_sent_dt and cooldown_td.total_seconds() > 0:
                if now_dt - last_sent_dt < cooldown_td:
                    continue
            targets.append((tg_id, "test", last_test_at_iso, "", False))

    return targets


async def process_winback_campaigns(bot: Bot, now_ms: int) -> None:
    cfg = await get_winback_config()
    if not cfg.get("enabled", False):
        return

    now_dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc)
    await cleanup_expired_winback_codes(grace_days=7)

    g_cfg = await get_global_discount_config()
    blocks_coupons = is_global_discount_active(g_cfg) and not g_cfg.get(
        "allow_coupon_stack", False
    )

    candidates = await get_winback_candidates_data(now_ms=now_ms)
    targets = select_winback_targets(
        cfg=cfg,
        candidates=candidates,
        now_dt=now_dt,
        global_discount_blocks_coupons=blocks_coupons,
    )

    for tg_id, scenario, trigger_ref, last_email, can_renew in targets:
        sc_cfg = cfg[scenario]
        disc_type = sc_cfg.get("discount_type", "percent")
        amount = int(sc_cfg.get("amount", 15) or 15)
        validity_hours = max(1, int(sc_cfg.get("validity_hours", 24) or 24))
        expires_at_iso = (now_dt + timedelta(hours=validity_hours)).isoformat()

        code = ""
        created = False
        for _ in range(5):
            candidate_code = "WB-" + "".join(
                random.choices(_WINBACK_CODE_ALPHABET, k=6)
            )
            rules = {
                "discount_type": disc_type,
                "amount": amount,
                "max_uses_per_user": 1,
                "expires_at": expires_at_iso,
                "allowed_users": [str(tg_id)],
                "order_type": "all",
                "source": "winback",
                "winback_scenario": scenario,
            }
            created = await create_discount_code(
                code=candidate_code,
                discount_percent=amount if disc_type == "percent" else 0,
                max_uses=1,
                rules=rules,
            )
            if created:
                code = candidate_code
                break

        if not created or not code:
            logger.warning("Could not create winback code for user %s", tg_id)
            continue

        msg_text = format_winback_message(
            template=str(sc_cfg.get("message") or ""),
            code=code,
            discount_type=disc_type,
            amount=amount,
            validity_hours=validity_hours,
        )

        action_row: list[InlineKeyboardButton] = []
        if scenario == "expired" and can_renew and last_email:
            action_row.append(
                InlineKeyboardButton(
                    text="🔄 تمدید اشتراک",
                    callback_data=f"sub_renew_{last_email}",
                    style="success",
                )
            )
        action_row.append(
            InlineKeyboardButton(
                text="🛒 خرید اشتراک",
                callback_data="buy_start",
                style="success",
            )
        )

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📋 کپی کد تخفیف",
                        copy_text=CopyTextButton(text=code),
                        style="primary",
                    )
                ],
                action_row,
            ]
        )

        try:
            await bot.send_message(
                chat_id=tg_id,
                text=msg_text,
                reply_markup=kb,
                parse_mode="HTML",
            )
            await record_winback_log(tg_id, scenario, code, trigger_ref)
            logger.info("Sent %s winback code %s to user %s", scenario, code, tg_id)
        except (TelegramForbiddenError, TelegramBadRequest):
            await delete_discount_code(code)
            await record_winback_log(tg_id, scenario, code, trigger_ref)
        except Exception as e:
            await delete_discount_code(code)
            logger.warning("Failed to send winback message to %s: %s", tg_id, e)


async def check_and_send_alerts(bot: Bot) -> None:
    try:
        config = await get_alert_config()
        if not config.get("enabled", True):
            logger.debug("Alert scheduler is disabled in config.")
            return

        min_gb = float(config["min_gb"])
        min_days = int(config["min_days"])
        auto_delete_days = int(config["auto_delete_days"])
        low_gb_enabled = bool(config.get("low_gb_enabled", True))
        expiring_days_enabled = bool(config.get("expiring_days_enabled", True))
        expired_notice_enabled = bool(config.get("expired_notice_enabled", True))
        auto_delete_enabled = bool(config.get("auto_delete_enabled", True))

        renewal_discount_cfg = await get_renewal_discount_config()
        renewal_discount_enabled = bool(renewal_discount_cfg.get("enabled", False))
        renewal_discount_percent = int(renewal_discount_cfg.get("percent", 0))

        clients = await xui_api.list_clients()
        now_ms = int(time.time() * 1000)

        notified_map = await get_all_notified_alerts_map()
        email_alerts: dict[str, set[str]] = {}
        for em, alert_type in notified_map.keys():
            email_alerts.setdefault(em, set()).add(alert_type)

        deleted_emails: set[str] = set()
        if clients:
            semaphore = asyncio.Semaphore(CONCURRENCY_LIMIT)
            tasks = [
                _process_single_client(
                    client=c,
                    now_ms=now_ms,
                    min_gb=min_gb,
                    min_days=min_days,
                    auto_delete_days=auto_delete_days,
                    low_gb_enabled=low_gb_enabled,
                    expiring_days_enabled=expiring_days_enabled,
                    expired_notice_enabled=expired_notice_enabled,
                    auto_delete_enabled=auto_delete_enabled,
                    email_alerts=email_alerts,
                    notified_map=notified_map,
                    bot=bot,
                    semaphore=semaphore,
                    renewal_discount_enabled=renewal_discount_enabled,
                    renewal_discount_percent=renewal_discount_percent,
                    deleted_emails=deleted_emails,
                )
                for c in clients
            ]
            await asyncio.gather(*tasks, return_exceptions=True)

        # Sync panel state into subscription_logs only if X-UI is reachable.
        xui_reachable = bool(clients)
        if not xui_reachable:
            try:
                await xui_api.list_inbounds()
                xui_reachable = True
            except Exception as e:
                logger.warning(
                    "Skipping subscription_logs panel sync; X-UI unreachable: %s", e
                )

        if xui_reachable:
            try:
                remaining_clients = [
                    c for c in (clients or []) if c.get("email") not in deleted_emails
                ]
                await sync_subscription_logs_from_clients(
                    remaining_clients, now_ms, notified_map
                )
            except Exception as e:
                logger.error("Error syncing subscription_logs from panel: %s", e)

        try:
            await process_winback_campaigns(bot=bot, now_ms=now_ms)
        except Exception as e:
            logger.error("Error in winback campaigns check: %s", e)

        await record_scheduler_run("alert_scheduler")

    except Exception as e:
        logger.error("Error in alert scheduler check: %s", e)


async def start_alert_scheduler(bot: Bot) -> None:
    logger.info("Starting automated subscription alert scheduler...")
    await asyncio.sleep(10)

    while True:
        try:
            config = await get_alert_config()
            if config.get("enabled", True):
                await check_and_send_alerts(bot)
            else:
                logger.debug("Alert scheduler cycle skipped (disabled).")
        except Exception as e:
            logger.error("Unexpected error in alert scheduler loop: %s", e)

        try:
            config = await get_alert_config()
            interval_minutes = int(config.get("interval_minutes", 30))
            sleep_seconds = max(60, interval_minutes * 60)
        except Exception:
            sleep_seconds = 1800

        await asyncio.sleep(sleep_seconds)
