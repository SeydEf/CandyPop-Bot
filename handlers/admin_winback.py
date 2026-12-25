from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from db.models import (
    DEFAULT_WINBACK_EXPIRED_MSG,
    DEFAULT_WINBACK_TEST_MSG,
    get_winback_config,
    get_winback_stats,
    has_admin_permission,
    list_winback_discount_codes,
    reset_winback_config,
    set_winback_config,
)
from services.alert_scheduler import (
    format_winback_discount_label,
    format_winback_message,
)
from utils.formatting import format_price, persian_to_english_digits, to_persian_digits
from utils.helpers import safe_edit_text

router = Router(name="admin_winback")

SCENARIO_TITLES: dict[str, str] = {
    "expired": "⏳ انقضای اشتراک بدون تمدید",
    "test": "🎁 تست رایگان بدون خرید",
}


class AdminWinbackStates(StatesGroup):
    waiting_input = State()


async def _require_perm(event: types.CallbackQuery | types.Message) -> bool:
    if event.from_user is None:
        return False
    if await has_admin_permission(event.from_user.id, "winback"):
        return True
    msg = "⛔️ شما دسترسی به بخش «تخفیف بازگشت مشتری» را ندارید."
    if isinstance(event, types.CallbackQuery):
        await event.answer(msg, show_alert=True)
    else:
        await event.answer(msg)
    return False


def _fmt_conversion(used: int, sent: int) -> str:
    if sent <= 0:
        return "۰٪"
    pct = round((used / sent) * 100)
    return f"{to_persian_digits(pct)}٪"


async def _render_winback_main(target: types.Message, edit: bool = True) -> None:
    cfg = await get_winback_config()
    stats = await get_winback_stats()

    master_on = cfg["enabled"]
    master_badge = "🟢 فعال" if master_on else "🔴 غیرفعال"

    exp = cfg["expired"]
    exp_badge = "🟢" if exp["enabled"] else "🔴"
    exp_disc = format_winback_discount_label(exp["discount_type"], int(exp["amount"]))

    tst = cfg["test"]
    tst_badge = "🟢" if tst["enabled"] else "🔴"
    tst_disc = format_winback_discount_label(tst["discount_type"], int(tst["amount"]))

    text = (
        f"🧲 <b>تخفیف خودکار بازگشت مشتری (Win-back)</b>\n\n"
        f"🔘 <b>وضعیت کل سیستم:</b> {master_badge}\n"
        f"ℹ️ <i>کدهای اختصاصی یک‌بارمصرف در هر چرخه بررسی هشدارها به کاربران واجد شرایط ارسال می‌شوند. "
        f"در زمان فعال بودن جشنواره همگانی غیرقابل ترکیب، ارسال به‌صورت خودکار متوقف می‌شود.</i>\n\n"
        f"⏳ <b>سناریوی انقضای اشتراک:</b> {exp_badge}\n"
        f"• تاخیر: {to_persian_digits(exp['delay_days'])} روز | تخفیف: <b>{exp_disc}</b> | "
        f"اعتبار: {to_persian_digits(exp['validity_hours'])} ساعت | کول‌داون: {to_persian_digits(exp['cooldown_days'])} روز\n"
        f"• آمار: {to_persian_digits(stats['expired_sent'])} ارسال / "
        f"{to_persian_digits(stats['expired_used'])} استفاده "
        f"({_fmt_conversion(stats['expired_used'], stats['expired_sent'])})\n\n"
        f"🎁 <b>سناریوی تست بدون خرید:</b> {tst_badge}\n"
        f"• تاخیر: {to_persian_digits(tst['delay_hours'])} ساعت | تخفیف: <b>{tst_disc}</b> | "
        f"اعتبار: {to_persian_digits(tst['validity_hours'])} ساعت | کول‌داون: {to_persian_digits(tst['cooldown_days'])} روز\n"
        f"• آمار: {to_persian_digits(stats['test_sent'])} ارسال / "
        f"{to_persian_digits(stats['test_used'])} استفاده "
        f"({_fmt_conversion(stats['test_used'], stats['test_sent'])})"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔴 غیرفعال‌سازی کل سیستم"
                    if master_on
                    else "🟢 فعال‌سازی کل سیستم",
                    callback_data="admin_wb_toggle_master",
                    style="danger" if master_on else "success",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{exp_badge} تنظیمات انقضای اشتراک",
                    callback_data="admin_wb_sc:expired",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"{tst_badge} تنظیمات تست بدون خرید",
                    callback_data="admin_wb_sc:test",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🏷️ کدهای بازگشت فعال و اخیر ({to_persian_digits(stats['active_codes'])})",
                    callback_data="admin_wb_codes",
                )
            ],
            [
                InlineKeyboardButton(
                    text="♻️ بازنشانی تنظیمات به پیش‌فرض",
                    callback_data="admin_wb_reset_confirm",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به تخفیف‌ها و هدایا",
                    callback_data="admin_discounts_hub_menu",
                )
            ],
        ]
    )

    if edit:
        await safe_edit_text(target, text, reply_markup=kb, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb, parse_mode="HTML")


async def _render_scenario_menu(
    target: types.Message, scenario: str, edit: bool = True
) -> None:
    cfg = await get_winback_config()
    sc: dict[str, Any] = cfg[scenario]
    is_on = bool(sc["enabled"])
    disc_type = sc.get("discount_type", "percent")
    amount = int(sc.get("amount", 15))
    disc_label = format_winback_discount_label(disc_type, amount)
    type_label = "درصدی (٪)" if disc_type == "percent" else "مبلغ ثابت (تومان)"

    if scenario == "expired":
        delay_str = f"{to_persian_digits(sc['delay_days'])} روز پس از انقضا"
        delay_btn = f"⏱ تغییر تاخیر ({to_persian_digits(sc['delay_days'])} روز)"
    else:
        delay_str = f"{to_persian_digits(sc['delay_hours'])} ساعت پس از دریافت تست"
        delay_btn = f"⏱ تغییر تاخیر ({to_persian_digits(sc['delay_hours'])} ساعت)"

    cooldown_val = int(sc.get("cooldown_days", 30))
    cooldown_str = (
        "بدون محدودیت زمانی"
        if cooldown_val <= 0
        else f"{to_persian_digits(cooldown_val)} روز"
    )
    msg_snippet = html.escape(str(sc.get("message") or "").strip())
    if len(msg_snippet) > 220:
        msg_snippet = msg_snippet[:220] + "…"

    text = (
        f"<b>{SCENARIO_TITLES[scenario]}</b>\n\n"
        f"🔘 <b>وضعیت سناریو:</b> {'🟢 فعال' if is_on else '🔴 غیرفعال'}\n"
        f"⏱ <b>زمان ارسال:</b> {delay_str}\n"
        f"🏷 <b>نوع تخفیف:</b> {type_label}\n"
        f"💰 <b>مقدار تخفیف:</b> <b>{disc_label}</b>\n"
        f"⏳ <b>مهلت اعتبار کد:</b> {to_persian_digits(sc['validity_hours'])} ساعت\n"
        f"🔁 <b>کول‌داون هر کاربر:</b> {cooldown_str}\n\n"
        f"📝 <b>متن پیام فعلی:</b>\n"
        f"<blockquote>{msg_snippet}</blockquote>\n"
        f"💡 <i>متغیرهای مجاز در متن:</i> <code>{{code}}</code>، <code>{{discount}}</code>، <code>{{hours}}</code>"
    )

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔴 غیرفعال کردن سناریو" if is_on else "🟢 فعال کردن سناریو",
                    callback_data=f"admin_wb_act:{scenario}:toggle",
                    style="danger" if is_on else "success",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🔁 نوع تخفیف: {type_label}",
                    callback_data=f"admin_wb_act:{scenario}:type",
                ),
                InlineKeyboardButton(
                    text=f"💰 مقدار ({disc_label})",
                    callback_data=f"admin_wb_edit:{scenario}:amount",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=delay_btn,
                    callback_data=f"admin_wb_edit:{scenario}:delay",
                ),
                InlineKeyboardButton(
                    text=f"⏳ اعتبار ({to_persian_digits(sc['validity_hours'])} ساعت)",
                    callback_data=f"admin_wb_edit:{scenario}:validity",
                ),
            ],
            [
                InlineKeyboardButton(
                    text=f"🔁 کول‌داون ({to_persian_digits(cooldown_val)} روز)",
                    callback_data=f"admin_wb_edit:{scenario}:cooldown",
                ),
                InlineKeyboardButton(
                    text="👁 پیش‌نمایش پیام",
                    callback_data=f"admin_wb_act:{scenario}:preview",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ ویرایش متن پیام",
                    callback_data=f"admin_wb_edit:{scenario}:message",
                ),
                InlineKeyboardButton(
                    text="♻️ متن پیش‌فرض",
                    callback_data=f"admin_wb_act:{scenario}:reset_msg",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به بازگشت مشتری",
                    callback_data="admin_winback_menu",
                )
            ],
        ]
    )

    if edit:
        await safe_edit_text(target, text, reply_markup=kb, parse_mode="HTML")
    else:
        await target.answer(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data == "admin_winback_menu")
async def admin_winback_menu(callback: types.CallbackQuery, state: FSMContext) -> None:
    if not await _require_perm(callback):
        return
    await state.clear()
    await _render_winback_main(callback.message, edit=True)
    await callback.answer()


@router.callback_query(F.data == "admin_wb_toggle_master")
async def admin_winback_toggle_master(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    cfg = await get_winback_config()
    cfg["enabled"] = not cfg["enabled"]
    await set_winback_config(cfg)
    await _render_winback_main(callback.message, edit=True)
    await callback.answer(
        "🟢 سیستم بازگشت مشتری فعال شد."
        if cfg["enabled"]
        else "🔴 سیستم بازگشت مشتری غیرفعال شد."
    )


@router.callback_query(F.data.startswith("admin_wb_sc:"))
async def admin_winback_scenario_menu(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    scenario = (callback.data or "").split(":", 1)[1]
    if scenario not in SCENARIO_TITLES:
        await callback.answer("❌ سناریو نامعتبر است.", show_alert=True)
        return
    await state.clear()
    await _render_scenario_menu(callback.message, scenario, edit=True)
    await callback.answer()


@router.callback_query(F.data.startswith("admin_wb_act:"))
async def admin_winback_scenario_action(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or parts[1] not in SCENARIO_TITLES:
        await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
        return

    scenario, action = parts[1], parts[2]
    cfg = await get_winback_config()
    sc = cfg[scenario]

    if action == "toggle":
        sc["enabled"] = not sc["enabled"]
        await set_winback_config(cfg)
        await _render_scenario_menu(callback.message, scenario, edit=True)
        await callback.answer(
            "🟢 سناریو فعال شد." if sc["enabled"] else "🔴 سناریو غیرفعال شد."
        )
        return

    if action == "type":
        if sc.get("discount_type", "percent") == "percent":
            sc["discount_type"] = "fixed"
            if int(sc.get("amount", 0)) <= 100:
                sc["amount"] = 20000
        else:
            sc["discount_type"] = "percent"
            if int(sc.get("amount", 0)) > 100 or int(sc.get("amount", 0)) < 1:
                sc["amount"] = 15
        await set_winback_config(cfg)
        await _render_scenario_menu(callback.message, scenario, edit=True)
        await callback.answer("✅ نوع تخفیف تغییر کرد.")
        return

    if action == "reset_msg":
        sc["message"] = (
            DEFAULT_WINBACK_EXPIRED_MSG
            if scenario == "expired"
            else DEFAULT_WINBACK_TEST_MSG
        )
        await set_winback_config(cfg)
        await _render_scenario_menu(callback.message, scenario, edit=True)
        await callback.answer("♻️ متن پیام به حالت پیش‌فرض برگشت.")
        return

    if action == "preview":
        sample_code = "WB-DEMO99"
        rendered = format_winback_message(
            template=str(sc.get("message") or ""),
            code=sample_code,
            discount_type=sc.get("discount_type", "percent"),
            amount=int(sc.get("amount", 15)),
            validity_hours=int(sc.get("validity_hours", 24)),
        )
        preview_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="📋 کپی کد تخفیف",
                        copy_text=CopyTextButton(text=sample_code),
                        style="primary",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="🛒 خرید اشتراک",
                        callback_data="admin_wb_noop",
                        style="success",
                    )
                ],
            ]
        )
        try:
            await callback.message.answer(
                f"👁 <b>پیش‌نمایش پیام ارسالی به کاربر:</b>\n────────────────────\n{rendered}",
                reply_markup=preview_kb,
                parse_mode="HTML",
            )
            await callback.answer()
        except Exception:
            await callback.answer(
                "⚠️ متن پیام دارای تگ HTML نامعتبر است. آن را ویرایش یا بازنشانی کنید.",
                show_alert=True,
            )


@router.callback_query(F.data == "admin_wb_noop")
async def admin_winback_noop(callback: types.CallbackQuery) -> None:
    await callback.answer("این دکمه فقط برای پیش‌نمایش است.")


@router.callback_query(F.data.startswith("admin_wb_edit:"))
async def admin_winback_edit_start(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    parts = (callback.data or "").split(":")
    if len(parts) != 3 or parts[1] not in SCENARIO_TITLES:
        await callback.answer("❌ درخواست نامعتبر است.", show_alert=True)
        return

    scenario, field = parts[1], parts[2]
    cfg = await get_winback_config()
    sc = cfg[scenario]

    prompts = {
        "amount": (
            "💰 مقدار درصد تخفیف جدید را بین ۱ تا ۱۰۰ وارد کنید:"
            if sc.get("discount_type", "percent") == "percent"
            else "💰 مبلغ تخفیف ثابت جدید را به تومان وارد کنید (مثلاً 25000):"
        ),
        "delay": (
            "⏱ تعداد روز تاخیر پس از انقضا را وارد کنید (مثلاً 5):"
            if scenario == "expired"
            else "⏱ تعداد ساعت تاخیر پس از دریافت تست را وارد کنید (مثلاً 48):"
        ),
        "validity": "⏳ مهلت اعتبار کد تخفیف را به ساعت وارد کنید (بین ۱ تا ۷۲۰ ساعت، مثلاً 24):",
        "cooldown": "🔁 تعداد روز کول‌داون برای هر کاربر را وارد کنید (عدد ۰ یعنی بدون کول‌داون زمانی):",
        "message": (
            "✏️ متن جدید پیام را ارسال کنید (فرمت HTML پشتیبانی می‌شود).\n\n"
            "متغیرهای قابل استفاده:\n"
            "• <code>{code}</code> — کد تخفیف تولیدشده\n"
            "• <code>{discount}</code> — مقدار تخفیف (مثلاً ۱۵٪ یا ۲۰,۰۰۰ تومان)\n"
            "• <code>{hours}</code> — مهلت اعتبار به ساعت"
        ),
    }
    if field not in prompts:
        await callback.answer("❌ فیلد نامعتبر است.", show_alert=True)
        return

    await state.set_state(AdminWinbackStates.waiting_input)
    await state.update_data(wb_scenario=scenario, wb_field=field)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data=f"admin_wb_sc:{scenario}",
                    style="danger",
                )
            ]
        ]
    )
    await safe_edit_text(
        callback.message,
        f"<b>{SCENARIO_TITLES[scenario]}</b>\n\n{prompts[field]}\n\n💡 <i>برای انصراف /cancel بفرستید یا دکمه زیر را بزنید.</i>",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.message(AdminWinbackStates.waiting_input)
async def admin_winback_edit_save(message: types.Message, state: FSMContext) -> None:
    if not await _require_perm(message):
        return

    raw_text = (message.text or "").strip()
    if raw_text == "/cancel":
        data = await state.get_data()
        scenario = data.get("wb_scenario", "expired")
        await state.clear()
        await _render_scenario_menu(message, scenario, edit=False)
        return

    data = await state.get_data()
    scenario = data.get("wb_scenario")
    field = data.get("wb_field")
    if scenario not in SCENARIO_TITLES or not field:
        await state.clear()
        return

    cfg = await get_winback_config()
    sc = cfg[scenario]

    if field == "message":
        if not raw_text:
            await message.answer("❌ متن پیام نمی‌تواند خالی باشد. دوباره ارسال کنید:")
            return
        if "{code}" not in raw_text:
            await message.answer(
                "⚠️ در متن پیام حتماً باید متغیر <code>{code}</code> وجود داشته باشد تا کاربر کد را ببیند. دوباره ارسال کنید:",
                parse_mode="HTML",
            )
            return
        sc["message"] = raw_text
    else:
        eng = persian_to_english_digits(raw_text).replace(",", "").replace("٬", "")
        if not eng.isdigit():
            await message.answer("❌ لطفاً یک عدد صحیح وارد کنید:")
            return
        val = int(eng)

        if field == "amount":
            if sc.get("discount_type", "percent") == "percent":
                if not (1 <= val <= 100):
                    await message.answer("❌ درصد تخفیف باید بین ۱ تا ۱۰۰ باشد:")
                    return
            else:
                if val < 1000:
                    await message.answer("❌ مبلغ ثابت باید حداقل ۱,۰۰۰ تومان باشد:")
                    return
            sc["amount"] = val
        elif field == "delay":
            if scenario == "expired":
                if not (1 <= val <= 365):
                    await message.answer("❌ تاخیر باید بین ۱ تا ۳۶۵ روز باشد:")
                    return
                sc["delay_days"] = val
            else:
                if not (1 <= val <= 720):
                    await message.answer("❌ تاخیر باید بین ۱ تا ۷۲۰ ساعت باشد:")
                    return
                sc["delay_hours"] = val
        elif field == "validity":
            if not (1 <= val <= 720):
                await message.answer("❌ مهلت اعتبار باید بین ۱ تا ۷۲۰ ساعت باشد:")
                return
            sc["validity_hours"] = val
        elif field == "cooldown":
            if not (0 <= val <= 365):
                await message.answer("❌ کول‌داون باید بین ۰ تا ۳۶۵ روز باشد:")
                return
            sc["cooldown_days"] = val

    await set_winback_config(cfg)
    await state.clear()
    await message.answer("✅ تنظیمات ذخیره شد.")
    await _render_scenario_menu(message, scenario, edit=False)


@router.callback_query(F.data == "admin_wb_codes")
async def admin_winback_codes_list(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    await state.clear()

    codes = await list_winback_discount_codes(limit=15)
    now_dt = datetime.now(timezone.utc)

    lines = [
        f"🏷️ <b>کدهای تخفیف بازگشت مشتری (اخیر)</b>\n\n"
        f"تعداد نمایش‌داده‌شده: {to_persian_digits(len(codes))}\n"
    ]
    rows: list[list[InlineKeyboardButton]] = []

    if not codes:
        lines.append("\n<i>هنوز کد بازگشت مشتری تولید نشده است.</i>")
    else:
        for dc in codes:
            rules = dc.get("rules") or {}
            sc_icon = "⏳" if rules.get("winback_scenario") == "expired" else "🎁"
            val_str = (
                format_price(int(rules.get("amount", 0)))
                if rules.get("discount_type") == "fixed"
                else f"{to_persian_digits(dc['discount_percent'])}٪"
            )
            used = dc.get("used_count", 0) > 0
            expired = False
            exp_str = rules.get("expires_at")
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(exp_str)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    expired = now_dt > exp_dt
                except Exception:
                    pass
            if used:
                st = "✅"
            elif not dc.get("is_active"):
                st = "🔴"
            elif expired:
                st = "⌛️"
            else:
                st = "🟢"

            allowed = rules.get("allowed_users") or []
            uid_str = str(allowed[0]) if allowed else "—"
            lines.append(
                f"{st} {sc_icon} <code>{dc['code']}</code> | {val_str} | کاربر <code>{uid_str}</code>"
            )
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"{st} {dc['code']} ({val_str}) - {uid_str}",
                        callback_data=f"admin_disc_view_{dc['code']}",
                    )
                ]
            )
        lines.append("\nبرای مشاهده، ویرایش یا حذف هر کد روی دکمه آن کلیک کنید:")

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به بازگشت مشتری",
                callback_data="admin_winback_menu",
            )
        ]
    )

    await safe_edit_text(
        callback.message,
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "admin_wb_reset_confirm")
async def admin_winback_reset_confirm(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ بله، بازنشانی شود",
                    callback_data="admin_wb_reset_do",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text="❌ انصراف",
                    callback_data="admin_winback_menu",
                ),
            ]
        ]
    )
    await safe_edit_text(
        callback.message,
        "⚠️ <b>بازنشانی تنظیمات بازگشت مشتری</b>\n\n"
        "تمام تنظیمات هر دو سناریو (تاخیر، درصد، اعتبار، کول‌داون و متن پیام‌ها) به پیش‌فرض برمی‌گردد "
        "و سیستم غیرفعال می‌شود. مطمئن هستید؟",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await callback.answer()


@router.callback_query(F.data == "admin_wb_reset_do")
async def admin_winback_reset_do(
    callback: types.CallbackQuery, state: FSMContext
) -> None:
    if not await _require_perm(callback):
        return
    await reset_winback_config()
    await _render_winback_main(callback.message, edit=True)
    await callback.answer("♻️ تنظیمات بازگشت مشتری بازنشانی شد.", show_alert=True)
