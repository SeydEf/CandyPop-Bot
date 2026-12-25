from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

from aiogram import Bot, F, Router, types
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from db.models import get_broadcast_user_data
from services import xui_api
from utils.formatting import to_persian_digits
from utils.helpers import safe_edit_text

logger = logging.getLogger(__name__)
router = Router(name="admin_broadcast")

BASE_SEGMENT_LABELS: dict[str, str] = {
    "all": "همه کاربران",
    "active": "اشتراک‌های فعال",
    "expired": "منقضی‌شده‌ها",
    "test_only": "فقط تست‌گرفته‌ها",
}


async def _is_admin(event: types.CallbackQuery | types.Message) -> bool:
    from db.models import has_admin_permission

    if event.from_user is None:
        return False
    permitted = await has_admin_permission(event.from_user.id, "broadcast")
    if not permitted:
        msg = "⛔️ شما دسترسی به بخش «ارسال پیام همگانی» را ندارید."
        if isinstance(event, types.CallbackQuery):
            await event.answer(msg, show_alert=True)
        else:
            await event.answer(msg)
        return False
    return True


class AdminBroadcastStates(StatesGroup):
    waiting_broadcast_message = State()
    waiting_broadcast_confirm = State()


def _build_broadcast_segments(
    all_user_ids: list[int],
    test_used_ids: set[int],
    paid_buyer_ids: set[int],
    email_to_tg_id: dict[str, int],
    clients: list[dict[str, Any]],
    inbounds: list[dict[str, Any]],
    now_ms: int | None = None,
) -> tuple[dict[str, list[int]], dict[str, str], list[tuple[int, str, int]]]:
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    allowed_users = set(all_user_ids)
    active_users: set[int] = set()
    non_expired_paid_users: set[int] = set()
    expired_panel_users: set[int] = set()
    paid_panel_users: set[int] = set()
    inbound_users: dict[int, set[int]] = {}

    for client in clients:
        email = str(client.get("email") or "")
        if not email or "_test" in email:
            continue

        tg_id = 0
        raw_tg_id = client.get("tgId")
        try:
            tg_id = int(raw_tg_id) if raw_tg_id else 0
        except (TypeError, ValueError):
            tg_id = 0
        if tg_id <= 0:
            tg_id = email_to_tg_id.get(email, 0)
        if tg_id not in allowed_users:
            continue

        paid_panel_users.add(tg_id)

        total = client.get("totalGB", 0) or 0
        used = (client.get("up", 0) or 0) + (client.get("down", 0) or 0)
        expiry_time = client.get("expiryTime", 0) or 0
        is_expired = (total > 0 and used >= total) or (
            expiry_time > 0 and now_ms >= expiry_time
        )
        is_enabled = bool(client.get("enable", True))

        if is_expired:
            expired_panel_users.add(tg_id)
        else:
            non_expired_paid_users.add(tg_id)
            if is_enabled:
                active_users.add(tg_id)
                for raw_ib_id in client.get("inboundIds") or []:
                    try:
                        ib_id = int(raw_ib_id)
                    except (TypeError, ValueError):
                        continue
                    inbound_users.setdefault(ib_id, set()).add(tg_id)

    expired_set = (
        (expired_panel_users | paid_buyer_ids) - non_expired_paid_users
    ) & allowed_users
    test_only_set = (test_used_ids - paid_buyer_ids - paid_panel_users) & allowed_users

    segments: dict[str, list[int]] = {
        "all": list(all_user_ids),
        "active": [u for u in all_user_ids if u in active_users],
        "expired": [u for u in all_user_ids if u in expired_set],
        "test_only": [u for u in all_user_ids if u in test_only_set],
    }
    labels = dict(BASE_SEGMENT_LABELS)
    inbound_options: list[tuple[int, str, int]] = []

    for ib in inbounds:
        raw_id = ib.get("id")
        if raw_id is None:
            continue
        try:
            ib_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        remark = str(ib.get("remark") or ib.get("tag") or f"اینباند #{ib_id}")
        ib_user_set = inbound_users.get(ib_id, set())
        ib_list = [u for u in all_user_ids if u in ib_user_set]
        key = f"inbound:{ib_id}"
        segments[key] = ib_list
        labels[key] = f"اینباند {remark}"
        inbound_options.append((ib_id, remark, len(ib_list)))

    return segments, labels, inbound_options


async def _load_broadcast_segments() -> tuple[
    dict[str, list[int]], dict[str, str], list[tuple[int, str, int]], bool
]:
    (
        all_user_ids,
        test_used_ids,
        paid_buyer_ids,
        email_to_tg_id,
    ) = await get_broadcast_user_data()
    xui_ok = True
    try:
        inbounds, clients = await asyncio.gather(
            xui_api.list_inbounds(),
            xui_api.list_clients(),
        )
    except Exception as e:
        logger.warning("Failed to fetch X-UI data for broadcast filters: %s", e)
        xui_ok = False
        inbounds, clients = [], []

    segments, labels, inbound_options = _build_broadcast_segments(
        all_user_ids=all_user_ids,
        test_used_ids=test_used_ids,
        paid_buyer_ids=paid_buyer_ids,
        email_to_tg_id=email_to_tg_id,
        clients=clients,
        inbounds=inbounds,
    )
    return segments, labels, inbound_options, xui_ok


def _build_confirm_view(
    segments: dict[str, list[int]],
    labels: dict[str, str],
    inbound_options: list[tuple[int, str, int]],
    selected: str,
    xui_ok: bool,
) -> tuple[str, InlineKeyboardMarkup]:
    target_count = len(segments.get(selected, []))
    selected_label = html.escape(labels.get(selected, "همه کاربران"))

    warning_line = (
        "\n⚠️ <i>ارتباط با پنل 3x-ui برقرار نشد؛ در حال حاضر فقط «همه کاربران» در دسترس است.</i>"
        if not xui_ok
        else ""
    )
    text = (
        f"📢 <b>تایید و انتخاب مخاطب ارسال همگانی</b>\n\n"
        f"🎯 <b>مخاطب انتخاب‌شده:</b> {selected_label}\n"
        f"👥 <b>تعداد دریافت‌کنندگان:</b> {to_persian_digits(target_count)} کاربر"
        f"{warning_line}\n\n"
        f"👆 پیش‌نمایش پیام در بالا قرار دارد. مخاطب هدف را انتخاب کنید و ارسال را بزنید."
    )

    def _seg_btn(key: str, icon: str, title: str) -> InlineKeyboardButton:
        count = len(segments.get(key, []))
        is_sel = selected == key
        prefix = "✅ " if is_sel else f"{icon} "
        return InlineKeyboardButton(
            text=f"{prefix}{title} ({to_persian_digits(count)})",
            callback_data=f"admin_bc_seg:{key}",
            style="primary" if is_sel else None,
        )

    rows: list[list[InlineKeyboardButton]] = [
        [_seg_btn("all", "👥", "همه کاربران")],
    ]

    if xui_ok:
        rows.append(
            [
                _seg_btn("active", "🟢", "اشتراک فعال"),
                _seg_btn("expired", "⏳", "منقضی‌شده‌ها"),
            ]
        )
        is_ib_selected = selected.startswith("inbound:")
        ib_btn_text = (
            f"✅ {labels.get(selected, 'اینباند')} ({to_persian_digits(target_count)})"
            if is_ib_selected
            else f"🌐 فیلتر اینباند ({to_persian_digits(len(inbound_options))})"
        )
        rows.append(
            [
                _seg_btn("test_only", "🎁", "فقط تست"),
                InlineKeyboardButton(
                    text=ib_btn_text,
                    callback_data="admin_bc_inbounds",
                    style="primary" if is_ib_selected else None,
                ),
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text=f"🚀 تایید نهایی و ارسال ({to_persian_digits(target_count)} کاربر)",
                callback_data="admin_broadcast_execute",
                style="success",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ انصراف و بازگشت",
                callback_data="admin_settings_menu",
                style="danger",
            )
        ]
    )

    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _build_inbounds_view(
    inbound_options: list[tuple[int, str, int]],
    selected: str,
) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "🌐 <b>انتخاب اینباند هدف</b>\n\n"
        "اینباند مورد نظر را انتخاب کنید (تعداد کاربران دارای اشتراک فعال روی هر اینباند):"
    )
    rows: list[list[InlineKeyboardButton]] = []
    for ib_id, remark, count in inbound_options:
        key = f"inbound:{ib_id}"
        is_sel = selected == key
        prefix = "✅ " if is_sel else "🌐 "
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{prefix}{remark} ({to_persian_digits(count)} کاربر)",
                    callback_data=f"admin_bc_seg:{key}",
                    style="primary" if is_sel else None,
                )
            ]
        )
    if not rows:
        text += "\n\n⚠️ هیچ اینباندی روی سرور یافت نشد."

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به انتخاب مخاطب",
                callback_data="admin_bc_back",
            )
        ]
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("send_all"))
@router.callback_query(F.data == "admin_broadcast_start")
async def admin_broadcast_start(
    event: types.Message | types.CallbackQuery, state: FSMContext
) -> None:
    if not await _is_admin(event):
        return

    await state.clear()
    await state.set_state(AdminBroadcastStates.waiting_broadcast_message)

    text = (
        "📢 <b>ارسال پیام همگانی</b>\n\n"
        "لطفاً پیام اطلاعیه خود را ارسال کنید.\n"
        "• می‌توانید متن ساده، متن با فرمت HTML، عکس با کپشن یا ویدیو بفرستید.\n"
        "• در مرحله بعد می‌توانید مخاطب هدف (همه، فعال‌ها، منقضی‌شده‌ها، تست یا اینباند خاص) را انتخاب کنید.\n\n"
        "💡 <i>برای انصراف از دکمه زیر یا دستور /cancel استفاده کنید.</i>"
    )

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data="admin_settings_menu",
                    style="danger",
                )
            ]
        ]
    )

    if isinstance(event, types.Message):
        await event.answer(text, reply_markup=keyboard, parse_mode="HTML")
    else:
        await safe_edit_text(
            event.message,
            text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )
        await event.answer()


@router.message(AdminBroadcastStates.waiting_broadcast_message)
async def admin_broadcast_message_received(
    message: types.Message, state: FSMContext
) -> None:
    if not await _is_admin(message):
        return

    if message.text and message.text.strip() == "/cancel":
        await state.clear()
        await message.answer("❌ ارسال همگانی لغو شد.")
        return

    # shortcut: segments are cached in FSM memory during confirmation; re-send message to refresh counts.
    segments, labels, inbound_options, xui_ok = await _load_broadcast_segments()
    selected = "all"

    await state.update_data(
        broadcast_msg_id=message.message_id,
        broadcast_chat_id=message.chat.id,
        broadcast_segments=segments,
        broadcast_labels=labels,
        broadcast_inbound_options=inbound_options,
        broadcast_xui_ok=xui_ok,
        broadcast_selected=selected,
    )
    await state.set_state(AdminBroadcastStates.waiting_broadcast_confirm)

    await message.bot.copy_message(
        chat_id=message.chat.id,
        from_chat_id=message.chat.id,
        message_id=message.message_id,
    )

    confirm_text, keyboard = _build_confirm_view(
        segments=segments,
        labels=labels,
        inbound_options=inbound_options,
        selected=selected,
        xui_ok=xui_ok,
    )
    await message.answer(confirm_text, reply_markup=keyboard, parse_mode="HTML")


async def _render_confirm_from_state(
    callback: types.CallbackQuery, state: FSMContext, selected: str | None = None
) -> None:
    data = await state.get_data()
    segments: dict[str, list[int]] = data.get("broadcast_segments") or {}
    labels: dict[str, str] = data.get("broadcast_labels") or dict(BASE_SEGMENT_LABELS)
    inbound_options: list[tuple[int, str, int]] = (
        data.get("broadcast_inbound_options") or []
    )
    xui_ok: bool = bool(data.get("broadcast_xui_ok", True))
    active_key = (
        selected if selected is not None else (data.get("broadcast_selected") or "all")
    )

    if active_key not in segments:
        await callback.answer("❌ این فیلتر در دسترس نیست.", show_alert=True)
        return

    if selected is not None:
        await state.update_data(broadcast_selected=active_key)

    confirm_text, keyboard = _build_confirm_view(
        segments=segments,
        labels=labels,
        inbound_options=inbound_options,
        selected=active_key,
        xui_ok=xui_ok,
    )
    await safe_edit_text(
        callback.message, confirm_text, reply_markup=keyboard, parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(
    F.data.startswith("admin_bc_seg:"), AdminBroadcastStates.waiting_broadcast_confirm
)
async def admin_broadcast_select_segment(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _is_admin(callback):
        return
    key = (callback.data or "").split(":", 1)[1]
    await _render_confirm_from_state(callback, state, selected=key)


@router.callback_query(
    F.data == "admin_bc_inbounds", AdminBroadcastStates.waiting_broadcast_confirm
)
async def admin_broadcast_inbounds_menu(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _is_admin(callback):
        return

    data = await state.get_data()
    inbound_options: list[tuple[int, str, int]] = (
        data.get("broadcast_inbound_options") or []
    )
    selected: str = data.get("broadcast_selected") or "all"

    text, keyboard = _build_inbounds_view(inbound_options, selected)
    await safe_edit_text(
        callback.message, text, reply_markup=keyboard, parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(
    F.data == "admin_bc_back", AdminBroadcastStates.waiting_broadcast_confirm
)
async def admin_broadcast_back_to_confirm(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _is_admin(callback):
        return
    await _render_confirm_from_state(callback, state)


@router.callback_query(
    F.data == "admin_broadcast_execute", AdminBroadcastStates.waiting_broadcast_confirm
)
async def admin_broadcast_execute(
    callback: types.CallbackQuery, state: FSMContext, bot: Bot
) -> None:
    if not await _is_admin(callback):
        return

    data = await state.get_data()
    msg_id = data.get("broadcast_msg_id")
    chat_id = data.get("broadcast_chat_id")
    segments: dict[str, list[int]] = data.get("broadcast_segments") or {}
    labels: dict[str, str] = data.get("broadcast_labels") or dict(BASE_SEGMENT_LABELS)
    selected: str = data.get("broadcast_selected") or "all"
    user_ids: list[int] = segments.get(selected) or []

    if not msg_id or not chat_id:
        await state.clear()
        await callback.answer("❌ اطلاعات اطلاعیه یافت نشد.", show_alert=True)
        return

    if not user_ids:
        await callback.answer(
            "⚠️ هیچ کاربری در دسته انتخاب‌شده وجود ندارد.", show_alert=True
        )
        return

    await state.clear()
    total_users = len(user_ids)
    selected_label = html.escape(labels.get(selected, "همه کاربران"))

    status_msg = await callback.message.answer(
        f"⏳ <b>در حال ارسال همگانی اطلاعیه...</b>\n"
        f"🎯 <b>مخاطب:</b> {selected_label}\n"
        f"📊 پیشرفت: ۰ از {to_persian_digits(total_users)} کاربر",
        parse_mode="HTML",
    )
    await callback.answer()

    success_count = 0
    fail_count = 0

    for idx, u_id in enumerate(user_ids, 1):
        try:
            await bot.copy_message(
                chat_id=u_id,
                from_chat_id=chat_id,
                message_id=msg_id,
            )
            success_count += 1
        except (TelegramForbiddenError, TelegramBadRequest):
            fail_count += 1
        except Exception as e:
            logger.warning("Broadcast failed to user %s: %s", u_id, e)
            fail_count += 1

        if idx % 50 == 0 or idx == total_users:
            try:
                await status_msg.edit_text(
                    f"⏳ <b>در حال ارسال همگانی اطلاعیه...</b>\n"
                    f"🎯 <b>مخاطب:</b> {selected_label}\n"
                    f"📊 پیشرفت: {to_persian_digits(idx)} از {to_persian_digits(total_users)} کاربر\n"
                    f"✅ موفق: {to_persian_digits(success_count)} | ❌ ناموفق: {to_persian_digits(fail_count)}",
                    parse_mode="HTML",
                )
            except Exception:
                pass

        await asyncio.sleep(0.04)

    report_text = (
        f"🎉 <b>ارسال همگانی اطلاعیه با موفقیت به پایان رسید!</b>\n\n"
        f"🎯 <b>مخاطب هدف:</b> {selected_label}\n"
        f"👥 <b>کل کاربران هدف:</b> {to_persian_digits(total_users)} کاربر\n"
        f"✅ <b>تحویل موفق:</b> {to_persian_digits(success_count)} کاربر\n"
        f"❌ <b>ناموفق / بلاک‌شده:</b> {to_persian_digits(fail_count)} کاربر"
    )

    await status_msg.edit_text(report_text, parse_mode="HTML")
