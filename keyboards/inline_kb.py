from __future__ import annotations

from typing import Any

from aiogram.types import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from utils.formatting import format_price, to_persian_digits


async def volume_keyboard() -> InlineKeyboardMarkup:
    from db.models import calculate_global_discount, get_global_discount_config
    from services.pricing import (
        calculate_data_price,
        format_volume_button_text,
        get_volume_plans,
        is_custom_volume_buy_enabled,
    )

    rows: list[list[InlineKeyboardButton]] = []
    vol_plans = await get_volume_plans()
    g_cfg = await get_global_discount_config()
    is_sale = g_cfg.get("enabled", False) and g_cfg.get("apply_to_buy", True)

    for item in vol_plans:
        if not item.get("enabled_buy", True):
            continue
        gb = item.get("gb", 0)
        data_price = await calculate_data_price(gb)
        if is_sale:
            disc, final_p, _ = calculate_global_discount(
                data_price, g_cfg, is_renewal=False
            )
            has_disc = disc > 0
            label = format_volume_button_text(
                item, final_p if has_disc else data_price, has_sale=has_disc
            )
        else:
            label = format_volume_button_text(item, data_price)
        btn = InlineKeyboardButton(
            text=label, callback_data=f"buy_vol_{gb}", style="primary"
        )
        rows.append([btn])

    if await is_custom_volume_buy_enabled():
        rows.append(
            [
                InlineKeyboardButton(
                    text="📝 حجم دلخواه",
                    callback_data="buy_vol_custom",
                    style="success",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="❌ انصراف از خرید", callback_data="buy_cancel", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def users_keyboard(gb: int, users: int) -> InlineKeyboardMarkup:
    dec_users = max(1, users - 1)
    inc_users = min(10, users + 1)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➖",
                    callback_data=f"buy_users_step_{gb}_{dec_users}",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text=f"👤 {to_persian_digits(users)} کاربر",
                    callback_data="buy_noop",
                ),
                InlineKeyboardButton(
                    text="➕",
                    callback_data=f"buy_users_step_{gb}_{inc_users}",
                    style="success",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✅ مرحله بعدی",
                    callback_data=f"buy_users_confirm_{gb}_{users}",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به انتخاب حجم",
                    callback_data="buy_back_volume",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text="❌ انصراف از خرید", callback_data="buy_cancel", style="danger"
                ),
            ],
        ]
    )


def format_duration_button_text(
    item: dict[str, Any], surcharge: int | None = None
) -> str:
    days = item.get("days", 0)
    surch = surcharge if surcharge is not None else item.get("surcharge", 0)
    if item.get("button_text"):
        dur_title = item["button_text"]
    elif days == 365 or (days % 30 == 0 and days // 30 == 12):
        dur_title = "۱ ساله"
    elif days % 30 == 0 and days // 30 > 0:
        dur_title = f"{to_persian_digits(days // 30)} ماهه"
    else:
        dur_title = f"{to_persian_digits(days)} روزه"

    if surch > 0:
        return f"⏱ {dur_title} (+{format_price(surch)})"
    return f"⏱ {dur_title} (بدون هزینه)"


async def duration_keyboard(
    gb: int, users: int, skip_users_step: bool = False
) -> InlineKeyboardMarkup:
    from services.pricing import (
        get_duration_plans,
        get_volume_plan_duration_surcharge,
        is_custom_duration_allowed_for_volume,
        is_custom_duration_buy_enabled,
        is_duration_allowed_for_volume,
    )

    rows: list[list[InlineKeyboardButton]] = []
    dur_plans = await get_duration_plans()

    for item in dur_plans:
        if not item.get("enabled_buy", True):
            continue
        days = item.get("days", 0)
        if not await is_duration_allowed_for_volume(gb, days, for_renew=False):
            continue
        surch = await get_volume_plan_duration_surcharge(gb, days)
        label = format_duration_button_text(item, surcharge=surch)
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"buy_dur_{gb}_{users}_{days}",
                    style="primary",
                )
            ]
        )

    if (
        await is_custom_duration_buy_enabled()
        and await is_custom_duration_allowed_for_volume(gb, for_renew=False)
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏱ مدت زمان دلخواه",
                    callback_data=f"buy_dur_custom_{gb}_{users}",
                    style="success",
                )
            ]
        )

    if skip_users_step:
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت به انتخاب حجم",
            callback_data="buy_back_volume",
            style="danger",
        )
    else:
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت به انتخاب کاربر",
            callback_data=f"buy_back_users_{gb}_{users}",
            style="danger",
        )

    rows.append(
        [
            back_btn,
            InlineKeyboardButton(
                text="❌ انصراف از خرید", callback_data="buy_cancel", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_method_keyboard(
    duration: int,
    users: int,
    gb: int,
    price: int,
    has_discount: bool = False,
    card_enabled: bool = True,
    allow_coupon: bool = True,
) -> InlineKeyboardMarkup:
    discount_btn = (
        InlineKeyboardButton(
            text="❌ حذف کد تخفیف",
            callback_data=f"buy_discount_remove_{duration}_{users}_{gb}_{price}",
            style="danger",
        )
        if has_discount
        else (
            InlineKeyboardButton(
                text="🏷️ اعمال کد تخفیف",
                callback_data=f"buy_discount_apply_{duration}_{users}_{gb}_{price}",
                style="success",
            )
            if allow_coupon
            else None
        )
    )

    rows = []
    if discount_btn:
        rows.append([discount_btn])
    rows.append(
        [
            InlineKeyboardButton(
                text="💰 کیف پول",
                callback_data=f"buy_pay_wallet_{duration}_{users}_{gb}_{price}",
                style="primary",
            ),
        ]
    )
    if card_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text="💳 کارت به کارت",
                    callback_data=f"buy_pay_card_{duration}_{users}_{gb}_{price}",
                    style="primary",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت",
                callback_data=f"buy_back_duration_{gb}_{users}",
                style="danger",
            ),
            InlineKeyboardButton(
                text="❌ انصراف از خرید", callback_data="buy_cancel", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def wallet_confirm_keyboard(
    duration: int, users: int, gb: int, price: int
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید و پرداخت",
                    callback_data=f"buy_wallet_confirm_{duration}_{users}_{gb}_{price}",
                    style="success",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ انصراف از خرید", callback_data="buy_cancel", style="danger"
                ),
            ],
        ]
    )


def card_payment_keyboard(
    invoice_id: str, card_number: str, amount: int | str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="کپی شماره کارت",
                    copy_text=CopyTextButton(text=str(card_number)),
                )
            ],
            [
                InlineKeyboardButton(
                    text="کپی مبلغ به ریال",
                    copy_text=CopyTextButton(text=str(amount)),
                )
            ],
            [
                InlineKeyboardButton(
                    text="✅ ارسال رسید پرداختی",
                    callback_data=f"paid_{invoice_id}",
                    style="success",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ انصراف از خرید",
                    callback_data=f"cancel_inv_{invoice_id}",
                    style="danger",
                ),
            ],
        ]
    )


def admin_payment_review_keyboard(invoice_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید پرداخت",
                    callback_data=f"admin_approve_{invoice_id}",
                    style="success",
                ),
                InlineKeyboardButton(
                    text="❌ رد پرداخت",
                    callback_data=f"admin_reject_{invoice_id}",
                    style="danger",
                ),
            ]
        ]
    )


def admin_invoice_processed_keyboard(
    invoice_id: str,
    tg_id: int,
    is_rejected: bool = False,
    is_expired: bool = False,
    can_reapprove: bool = False,
    can_approve: bool = False,
    origin: str = "notif",
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if is_rejected and can_reapprove:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 بازبینی و تأیید مجدد",
                    callback_data=f"admin_inv_reapprove_ask_{invoice_id}_{origin}_0",
                )
            ]
        )
    elif is_expired and can_approve:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 انتقال به در حال بررسی",
                    callback_data=f"admin_inv_to_review_{invoice_id}_{origin}_0",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="👤 پروفایل کاربر",
                callback_data=f"admin_manage_user_{tg_id}_inv_{invoice_id}_{origin}_0",
            ),
            InlineKeyboardButton(
                text="🧾 جزئیات تراکنش",
                callback_data=f"admin_inv_view_{invoice_id}_{origin}_0",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def subscriptions_list_keyboard(
    subs: list[dict],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for sub in subs:
        email = sub["email"]
        name = sub.get("service_name", email)
        is_enable = sub.get("enable", True)
        status_icon = "🟢" if is_enable else "🔴"

        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{status_icon} {name}",
                    callback_data=f"sub_view_{email}",
                    style="primary",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def subscription_manage_keyboard(
    email: str,
    show_renew: bool = True,
    is_test_sub: bool = False,
    has_reserved: bool = False,
    can_early_activate: bool = False,
    is_reserve_mode: bool = False,
) -> InlineKeyboardMarkup:
    rows = []
    if has_reserved and can_early_activate:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚡️ فعال‌سازی زودهنگام بسته رزرو",
                    callback_data=f"sub_act_res_{email}",
                    style="primary",
                ),
            ]
        )
    elif show_renew and not is_test_sub and not has_reserved:
        renew_text = "📦 رزرو اشتراک" if is_reserve_mode else "🔄 تمدید اشتراک"
        rows.append(
            [
                InlineKeyboardButton(
                    text=renew_text,
                    callback_data=f"sub_renew_{email}",
                    style="success",
                ),
            ]
        )

    second_row = []
    if not is_test_sub:
        second_row.append(
            InlineKeyboardButton(
                text="✏️ تغییر نام", callback_data=f"sub_rename_{email}", style="primary"
            )
        )
    second_row.append(
        InlineKeyboardButton(
            text="🔄 تغییر لینک",
            callback_data=f"sub_regen_{email}",
            style="primary",
        )
    )
    rows.append(second_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="📱 QR Code",
                callback_data=f"sub_qr_{email}",
                style="primary",
            ),
            InlineKeyboardButton(
                text="🗑 حذف سرویس",
                callback_data=f"sub_delete_{email}",
                style="danger",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔗 دریافت لینک تکی کانفیگ‌ها",
                callback_data=f"sub_links_{email}",
                style="primary",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به لیست", callback_data="sub_back_list", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renew_options_keyboard(
    is_reserve_mode: bool = False,
    allow_same_plan: bool = True,
    back_callback: str = "sub_view_current",
) -> InlineKeyboardMarkup:
    same_text = "📦 رزرو با مشخصات فعلی" if is_reserve_mode else "🔄 تمدید پلن فعلی"
    change_text = (
        ("⚙️ تغییر مشخصات و رزرو" if allow_same_plan else "⚙️ انتخاب مشخصات و رزرو")
        if is_reserve_mode
        else ("⚙️ تغییر پلن و تمدید" if allow_same_plan else "⚙️ انتخاب پلن و تمدید")
    )
    rows: list[list[InlineKeyboardButton]] = []
    if allow_same_plan:
        rows.append(
            [
                InlineKeyboardButton(
                    text=same_text,
                    callback_data="renew_same",
                    style="success",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text=change_text,
                callback_data="renew_change",
                style="primary",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت", callback_data=back_callback, style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def renew_duration_keyboard(
    gb: int = 30, users: int = 1, skip_users_step: bool = False
) -> InlineKeyboardMarkup:
    from services.pricing import (
        get_duration_plans,
        get_volume_plan_duration_surcharge,
        is_custom_duration_allowed_for_volume,
        is_custom_duration_renew_enabled,
        is_duration_allowed_for_volume,
    )

    dur_plans = await get_duration_plans()
    rows: list[list[InlineKeyboardButton]] = []
    for item in dur_plans:
        if not item.get("enabled_renew", True):
            continue
        days = item.get("days", 0)
        if not await is_duration_allowed_for_volume(gb, days, for_renew=True):
            continue
        surch = await get_volume_plan_duration_surcharge(gb, days)
        label = format_duration_button_text(item, surcharge=surch)
        rows.append(
            [
                InlineKeyboardButton(
                    text=label, callback_data=f"renew_dur_{days}", style="primary"
                )
            ]
        )

    if (
        await is_custom_duration_renew_enabled()
        and await is_custom_duration_allowed_for_volume(gb, for_renew=True)
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏱ مدت زمان دلخواه",
                    callback_data="renew_dur_custom",
                    style="success",
                )
            ]
        )

    if skip_users_step:
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت به انتخاب حجم", callback_data="renew_change", style="danger"
        )
    else:
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت", callback_data="renew_back_to_users", style="danger"
        )

    rows.append(
        [
            back_btn,
            InlineKeyboardButton(
                text="❌ انصراف", callback_data="sub_view_current", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renew_users_keyboard(gb: int, users: int) -> InlineKeyboardMarkup:
    dec_users = max(1, users - 1)
    inc_users = min(10, users + 1)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➖",
                    callback_data=f"renew_users_step_{dec_users}",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text=f"👤 {to_persian_digits(users)} کاربر",
                    callback_data="buy_noop",
                ),
                InlineKeyboardButton(
                    text="➕",
                    callback_data=f"renew_users_step_{inc_users}",
                    style="success",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✅ مرحله بعدی",
                    callback_data=f"renew_users_confirm_{users}",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(text="🔙 بازگشت", callback_data="renew_change"),
                InlineKeyboardButton(
                    text="❌ انصراف", callback_data="sub_view_current", style="danger"
                ),
            ],
        ]
    )


async def renew_volume_keyboard(
    duration: int = 30, users: int = 1
) -> InlineKeyboardMarkup:
    from db.models import calculate_global_discount, get_global_discount_config
    from services.pricing import (
        calculate_data_price,
        format_volume_button_text,
        get_volume_plans,
        is_custom_volume_renew_enabled,
    )

    vol_plans = await get_volume_plans()
    rows: list[list[InlineKeyboardButton]] = []
    g_cfg = await get_global_discount_config()
    is_sale = g_cfg.get("enabled", False) and g_cfg.get("apply_to_renew", True)

    for item in vol_plans:
        if not item.get("enabled_renew", True):
            continue
        gb = item.get("gb", 0)
        data_price = await calculate_data_price(gb)
        if is_sale:
            disc, final_p, _ = calculate_global_discount(
                data_price, g_cfg, is_renewal=True
            )
            has_disc = disc > 0
            label = format_volume_button_text(
                item, final_p if has_disc else data_price, has_sale=has_disc
            )
        else:
            label = format_volume_button_text(item, data_price)
        btn = InlineKeyboardButton(
            text=label, callback_data=f"renew_vol_{gb}", style="primary"
        )
        rows.append([btn])

    if await is_custom_volume_renew_enabled():
        rows.append(
            [
                InlineKeyboardButton(
                    text="📝 حجم دلخواه",
                    callback_data="renew_vol_custom",
                    style="success",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت", callback_data="sub_renew_current", style="danger"
            ),
            InlineKeyboardButton(
                text="❌ انصراف", callback_data="sub_view_current", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renew_payment_method_keyboard(
    is_change_plan: bool = False,
    has_discount: bool = False,
    card_enabled: bool = True,
    allow_coupon: bool = True,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if has_discount:
        rows.append(
            [
                InlineKeyboardButton(
                    text="❌ حذف کد تخفیف",
                    callback_data="renew_discount_remove",
                    style="danger",
                )
            ]
        )
    elif allow_coupon:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🏷️ اعمال کد تخفیف",
                    callback_data="renew_discount_apply",
                    style="success",
                )
            ]
        )

    back_callback = "renew_back_to_duration" if is_change_plan else "sub_renew_current"

    rows.append(
        [
            InlineKeyboardButton(
                text="💰 کیف پول",
                callback_data="renew_pay_wallet",
                style="primary",
            ),
        ]
    )
    if card_enabled:
        rows.append(
            [
                InlineKeyboardButton(
                    text="💳 کارت به کارت",
                    callback_data="renew_pay_card",
                    style="primary",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت", callback_data=back_callback, style="danger"
            ),
            InlineKeyboardButton(
                text="❌ انصراف", callback_data="sub_view_current", style="danger"
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def renew_wallet_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ تأیید و پرداخت",
                    callback_data="renew_wallet_confirm",
                    style="success",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data="sub_view_current",
                    style="danger",
                ),
            ],
        ]
    )


def confirm_delete_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ بله، حذف شود",
                    callback_data=f"sub_confirm_del_{email}",
                    style="danger",
                ),
                InlineKeyboardButton(
                    text="❌ خیر",
                    callback_data=f"sub_view_{email}",
                ),
            ]
        ]
    )


def confirm_regen_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ بله، لینک جدید بساز",
                    callback_data=f"sub_confirm_regen_{email}",
                    style="primary",
                ),
                InlineKeyboardButton(
                    text="❌ خیر",
                    callback_data=f"sub_view_{email}",
                ),
            ]
        ]
    )


def sub_config_links_keyboard(email: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔗 دریافت لینک تکی کانفیگ‌ها",
                    callback_data=f"sub_links_{email}",
                    style="primary",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📖 راهنمای اتصال",
                    callback_data="guide_back_os",
                )
            ],
        ]
    )


def deposit_amount_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="50,000 تومان", callback_data="deposit_select_50000"
                ),
                InlineKeyboardButton(
                    text="100,000 تومان", callback_data="deposit_select_100000"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="200,000 تومان", callback_data="deposit_select_200000"
                ),
                InlineKeyboardButton(
                    text="500,000 تومان", callback_data="deposit_select_500000"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="✏️ مبلغ دلخواه",
                    callback_data="deposit_select_custom",
                    style="primary",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data="deposit_cancel",
                    style="danger",
                ),
            ],
        ]
    )


def profile_dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💳 افزایش موجودی",
                    callback_data="profile_topup",
                    style="success",
                ),
                InlineKeyboardButton(
                    text="🧾 تاریخچه سفارشات",
                    callback_data="profile_orders_0",
                    style="primary",
                ),
            ],
        ]
    )


def orders_pagination_keyboard(page: int, total_pages: int) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if total_pages > 1:
        prev_btn = (
            InlineKeyboardButton(
                text="◀️ قبلی",
                callback_data=f"profile_orders_{page - 1}",
                style="primary",
            )
            if page > 0
            else InlineKeyboardButton(
                text=" ⬛️ ", callback_data="buy_noop", style="danger"
            )
        )

        page_indicator = InlineKeyboardButton(
            text=f"صفحه {to_persian_digits(page + 1)} از {to_persian_digits(total_pages)}",
            callback_data="buy_noop",
        )

        next_btn = (
            InlineKeyboardButton(
                text="بعدی ▶️",
                callback_data=f"profile_orders_{page + 1}",
                style="primary",
            )
            if page < total_pages - 1
            else InlineKeyboardButton(
                text=" ⬛️ ", callback_data="buy_noop", style="danger"
            )
        )

        rows.append([prev_btn, page_indicator, next_btn])

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به پروفایل",
                callback_data="profile_main",
                style="danger",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def bulk_gift_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📊 هدیه حجم عمومی (+GB)",
                    callback_data="admin_bulk_gift_gb_start",
                )
            ],
            [
                InlineKeyboardButton(
                    text="⏱ هدیه تمدید زمان عمومی (+روز)",
                    callback_data="admin_bulk_gift_days_start",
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


def bulk_gift_gb_stepper_keyboard(gb: int) -> InlineKeyboardMarkup:
    dec_gb = max(1, gb - 1)
    inc_gb = gb + 1
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕", callback_data=f"admin_bulk_gift_gb_step_{inc_gb}"
                ),
                InlineKeyboardButton(
                    text=f"📊 هدیه: +{to_persian_digits(gb)} گیگ",
                    callback_data="buy_noop",
                ),
                InlineKeyboardButton(
                    text="➖", callback_data=f"admin_bulk_gift_gb_step_{dec_gb}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🚀 اعمال هدیه به همه کاربران",
                    callback_data=f"admin_bulk_gift_gb_confirm_{gb}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به منوی هدیه",
                    callback_data="admin_bulk_gift_menu",
                )
            ],
        ]
    )


def bulk_gift_days_stepper_keyboard(days: int) -> InlineKeyboardMarkup:
    dec_days = max(1, days - 1)
    inc_days = days + 1
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="➕", callback_data=f"admin_bulk_gift_days_step_{inc_days}"
                ),
                InlineKeyboardButton(
                    text=f"⏱ تمدید: +{to_persian_digits(days)} روز",
                    callback_data="buy_noop",
                ),
                InlineKeyboardButton(
                    text="➖", callback_data=f"admin_bulk_gift_days_step_{dec_days}"
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🚀 اعمال هدیه به همه کاربران",
                    callback_data=f"admin_bulk_gift_days_confirm_{days}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به منوی هدیه",
                    callback_data="admin_bulk_gift_menu",
                )
            ],
        ]
    )


def admin_manage_admins_keyboard(admins: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for adm in admins:
        tg_id = adm["tg_id"]
        username = adm.get("username", "")
        name_str = f"@{username}" if username else f"ID: {tg_id}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⚙️ دسترسی‌های {name_str}",
                    callback_data=f"admin_perm_panel_{tg_id}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="➕ افزودن ادمین جدید",
                callback_data="admin_add_admin_start",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🗑 عزل / حذف ادمین",
                callback_data="admin_remove_admin_menu",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به مدیریت کاربران", callback_data="admin_sub_users_menu"
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_permissions_keyboard(
    tg_id: int, perms: dict[str, bool]
) -> InlineKeyboardMarkup:
    from db.models import PERMISSION_TITLES

    rows: list[list[InlineKeyboardButton]] = []

    for perm_key, title in PERMISSION_TITLES.items():
        is_active = perms.get(perm_key, False)
        status_icon = "🟢" if is_active else "🔴"
        btn_text = f"{status_icon} {title}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=btn_text,
                    callback_data=f"admin_toggle_perm_{tg_id}_{perm_key}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🗑 عزل و حذف دسترسی این ادمین",
                callback_data=f"admin_remove_admin_confirm_{tg_id}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به لیست ادمین‌ها",
                callback_data="admin_manage_admins_menu",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_remove_admins_keyboard(admins: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for adm in admins:
        tg_id = adm["tg_id"]
        username = adm.get("username", "")
        name_str = f"@{username}" if username else f"ID: {tg_id}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"🗑 عزل {name_str}",
                    callback_data=f"admin_remove_admin_confirm_{tg_id}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به مدیریت ادمین‌ها",
                callback_data="admin_manage_admins_menu",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_stats_keyboard(online_count: int = 0) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text="📈 تحلیل آماری و نمودارها",
                callback_data="admin_analytics_overview",
            )
        ],
        [
            InlineKeyboardButton(
                text=f"🟢 مشاهده کاربران آنلاین ({to_persian_digits(online_count)})",
                callback_data="admin_online_clients_0",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 بروزرسانی آمار",
                callback_data="admin_stats_menu",
            )
        ],
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به پنل اصلی",
                callback_data="admin_price_main",
            )
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_analytics_keyboard(
    current_view: str, current_period: str = "30d"
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    if current_view in ("sales", "users"):
        periods = [
            ("7d", "۷ روز"),
            ("30d", "۳۰ روز"),
            ("90d", "۹۰ روز"),
            ("all", "کل دوران"),
        ]
        p_row = []
        for p_key, p_label in periods:
            text = f"🔘 {p_label}" if p_key == current_period else p_label
            p_row.append(
                InlineKeyboardButton(
                    text=text,
                    callback_data=f"admin_analytics_{current_view}_{p_key}",
                )
            )
        rows.append(p_row)

    overview_text = (
        "🔘 📊 داشبورد جامع" if current_view == "overview" else "📊 داشبورد جامع"
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=overview_text,
                callback_data="admin_analytics_overview",
            )
        ]
    )

    sales_text = "🔘 📈 روند فروش" if current_view == "sales" else "📈 روند فروش"
    users_text = "🔘 👥 رشد کاربران" if current_view == "users" else "👥 رشد کاربران"
    rows.append(
        [
            InlineKeyboardButton(
                text=sales_text,
                callback_data=f"admin_analytics_sales_{current_period if current_view == 'sales' else '30d'}",
            ),
            InlineKeyboardButton(
                text=users_text,
                callback_data=f"admin_analytics_users_{current_period if current_view == 'users' else '30d'}",
            ),
        ]
    )

    plans_text = "🔘 📦 پلن‌های حجم" if current_view == "plans" else "📦 پلن‌های حجم"
    durations_text = (
        "🔘 ⏱ مدت زمان‌ها" if current_view == "durations" else "⏱ مدت زمان‌ها"
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=plans_text,
                callback_data="admin_analytics_plans",
            ),
            InlineKeyboardButton(
                text=durations_text,
                callback_data="admin_analytics_durations",
            ),
        ]
    )

    payments_text = (
        "🔘 💳 روش‌های پرداخت" if current_view == "payments" else "💳 روش‌های پرداخت"
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=payments_text,
                callback_data="admin_analytics_payments",
            )
        ]
    )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 بروزرسانی",
                callback_data=f"admin_analytics_refresh_{current_view}_{current_period}",
            ),
            InlineKeyboardButton(
                text="🔙 بازگشت به آمار",
                callback_data="admin_stats_menu",
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_online_clients_keyboard(
    clients_page: list[dict[str, Any]],
    current_page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for c in clients_page:
        email = c.get("email", "")
        if not email:
            continue
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⚙️ مدیریت: {email}",
                    callback_data=f"admin_manage_sub_{email}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="◀️ صفحه قبل",
                callback_data=f"admin_online_clients_{current_page - 1}",
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"صفحه {to_persian_digits(current_page + 1)} از {to_persian_digits(total_pages)}",
            callback_data="admin_users_list_noop",
        )
    )
    if current_page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="صفحه بعد ▶️",
                callback_data=f"admin_online_clients_{current_page + 1}",
            )
        )
    if nav_row:
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 بروزرسانی لیست",
                callback_data=f"admin_online_clients_{current_page}",
            ),
            InlineKeyboardButton(
                text="🔙 بازگشت به آمار",
                callback_data="admin_stats_menu",
            ),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_users_list_keyboard(
    users: list[dict[str, Any]],
    current_page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    for u in users:
        tg_id = u["tg_id"]
        username = u.get("username")
        full_name = u.get("full_name") or "بدون نام"
        display_name = f"@{username}" if username else full_name
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"👤 مدیریت کاربر {display_name} ({tg_id})",
                    callback_data=f"admin_manage_user_{tg_id}_p{current_page}",
                )
            ]
        )

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ قبلی",
                callback_data=f"admin_users_list_{current_page - 1}",
            )
        )
    else:
        nav_row.append(
            InlineKeyboardButton(
                text="⛔️",
                callback_data="admin_users_list_noop",
            )
        )

    nav_row.append(
        InlineKeyboardButton(
            text=f"📄 {current_page + 1} / {total_pages}",
            callback_data="admin_users_list_noop",
        )
    )

    if current_page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="بعدی ➡️",
                callback_data=f"admin_users_list_{current_page + 1}",
            )
        )
    else:
        nav_row.append(
            InlineKeyboardButton(
                text="⛔️",
                callback_data="admin_users_list_noop",
            )
        )
    rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔍 جستجوی کاربر",
                callback_data="admin_search_start",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به مدیریت کاربران",
                callback_data="admin_sub_users_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_invoices_list_keyboard(
    invoices: list[dict[str, Any]],
    status_filter: str,
    current_page: int,
    total_pages: int,
    search_query: str | None = None,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []

    all_badge = "🔘 همه" if status_filter == "all" else "همه"
    approved_badge = (
        "🔘 🟢 پرداخت‌شده" if status_filter == "approved" else "🟢 پرداخت‌شده"
    )
    pending_badge = "🔘 🟡 در انتظار" if status_filter == "pending" else "🟡 در انتظار"
    rejected_badge = "🔘 🔴 رد شده" if status_filter == "rejected" else "🔴 رد شده"
    expired_badge = "🔘 ⌛️ منقضی" if status_filter == "expired" else "⌛️ منقضی"

    rows.append(
        [
            InlineKeyboardButton(text=all_badge, callback_data="admin_invoices_all_0"),
            InlineKeyboardButton(
                text=approved_badge, callback_data="admin_invoices_approved_0"
            ),
            InlineKeyboardButton(
                text=pending_badge, callback_data="admin_invoices_pending_0"
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=rejected_badge, callback_data="admin_invoices_rejected_0"
            ),
            InlineKeyboardButton(
                text=expired_badge, callback_data="admin_invoices_expired_0"
            ),
        ]
    )

    digit_emojis = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣"]
    detail_buttons: list[InlineKeyboardButton] = []
    for idx, inv in enumerate(invoices):
        emoji = digit_emojis[idx] if idx < len(digit_emojis) else f"{idx + 1}"
        detail_buttons.append(
            InlineKeyboardButton(
                text=f"{emoji}",
                callback_data=f"admin_inv_view_{inv['id']}_{status_filter}_{current_page}",
            )
        )
    if detail_buttons:
        rows.append(detail_buttons)

    nav_row: list[InlineKeyboardButton] = []
    if current_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ قبلی",
                callback_data=f"admin_invoices_{status_filter}_{current_page - 1}",
            )
        )
    else:
        nav_row.append(
            InlineKeyboardButton(
                text="⛔️",
                callback_data="admin_users_list_noop",
            )
        )

    nav_row.append(
        InlineKeyboardButton(
            text=f"📄 {current_page + 1} / {total_pages}",
            callback_data="admin_users_list_noop",
        )
    )

    if current_page < total_pages - 1:
        nav_row.append(
            InlineKeyboardButton(
                text="بعدی ➡️",
                callback_data=f"admin_invoices_{status_filter}_{current_page + 1}",
            )
        )
    else:
        nav_row.append(
            InlineKeyboardButton(
                text="⛔️",
                callback_data="admin_users_list_noop",
            )
        )
    rows.append(nav_row)

    if search_query:
        rows.append(
            [
                InlineKeyboardButton(
                    text="❌ لغو جستجو و نمایش همه فاکتورها",
                    callback_data="admin_inv_search_clear",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔍 جستجوی مجدد در فاکتورها",
                    callback_data="admin_inv_search_start",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔍 جستجو در فاکتورها",
                    callback_data="admin_inv_search_start",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 بروزرسانی لیست",
                callback_data=f"admin_invoices_{status_filter}_{current_page}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به قیمت و مالی",
                callback_data="admin_pricing_menu",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_invoice_search_prompt_keyboard(
    status_filter: str = "all", page: int = 0
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🔙 انصراف و بازگشت به لیست فاکتورها",
                    callback_data=f"admin_invoices_{status_filter}_{page}",
                )
            ]
        ]
    )


def admin_invoice_detail_keyboard(
    invoice: dict[str, Any],
    status_filter: str,
    page: int,
    can_approve: bool = False,
    can_reapprove: bool = False,
    can_delete: bool = False,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    status = invoice.get("status")

    if can_approve and status in ("pending", "under_review"):
        rows.append(
            [
                InlineKeyboardButton(
                    text="✅ تأیید پرداخت",
                    callback_data=f"admin_approve_{invoice['id']}",
                ),
                InlineKeyboardButton(
                    text="❌ رد پرداخت",
                    callback_data=f"admin_reject_{invoice['id']}",
                ),
            ]
        )

    if can_reapprove and status == "rejected":
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 بازبینی و تأیید مجدد",
                    callback_data=f"admin_inv_reapprove_ask_{invoice['id']}_{status_filter}_{page}",
                )
            ]
        )

    if can_approve and status == "expired":
        rows.append(
            [
                InlineKeyboardButton(
                    text="🔄 انتقال به در حال بررسی",
                    callback_data=f"admin_inv_to_review_{invoice['id']}_{status_filter}_{page}",
                )
            ]
        )

    if invoice.get("receipt_file_id"):
        rows.append(
            [
                InlineKeyboardButton(
                    text="🖼 مشاهده تصویر رسید واریز",
                    callback_data=f"admin_inv_receipt_{invoice['id']}_{status_filter}_{page}",
                )
            ]
        )

    tg_id = invoice.get("tg_id")
    if tg_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👤 مدیریت این کاربر",
                    callback_data=f"admin_manage_user_{tg_id}_inv_{invoice['id']}_{status_filter}_{page}",
                )
            ]
        )

    if can_delete:
        rows.append(
            [
                InlineKeyboardButton(
                    text="🗑 حذف فاکتور از دیتابیس",
                    callback_data=f"admin_inv_del_ask_{invoice['id']}_{status_filter}_{page}",
                )
            ]
        )

    if status_filter == "notif":
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت به پیام فاکتور",
            callback_data=f"admin_notif_return_{invoice['id']}",
        )
    else:
        back_btn = InlineKeyboardButton(
            text="🔙 بازگشت به لیست فاکتورها",
            callback_data=f"admin_invoices_{status_filter}_{page}",
        )
    rows.append([back_btn])

    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_invoice_reapprove_confirm_keyboard(
    invoice_id: str,
    status_filter: str,
    page: int,
) -> InlineKeyboardMarkup:
    if status_filter == "notif":
        cancel_cb = f"admin_notif_return_{invoice_id}"
    else:
        cancel_cb = f"admin_inv_view_{invoice_id}_{status_filter}_{page}"

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ بله، تأیید و فعال‌سازی مجدد",
                    callback_data=f"admin_inv_reapprove_confirm_{invoice_id}_{status_filter}_{page}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data=cancel_cb,
                )
            ],
        ]
    )


def admin_invoice_delete_confirm_keyboard(
    invoice_id: str,
    status_filter: str,
    page: int,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚠️ بله، برای همیشه حذف شود",
                    callback_data=f"admin_inv_del_confirm_{invoice_id}_{status_filter}_{page}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 انصراف و بازگشت",
                    callback_data=f"admin_inv_view_{invoice_id}_{status_filter}_{page}",
                )
            ],
        ]
    )


def admin_user_ban_scope_keyboard(tg_id: int, is_banned: bool) -> InlineKeyboardMarkup:
    if not is_banned:
        btn1 = InlineKeyboardButton(
            text="🤖 فقط مسدودسازی دسترسی به ربات",
            callback_data=f"admin_user_banscope_{tg_id}_bot",
        )
        btn2 = InlineKeyboardButton(
            text="🚫 مسدودسازی ربات + غیرفعال‌سازی سرویس‌ها",
            callback_data=f"admin_user_banscope_{tg_id}_both",
        )
    else:
        btn1 = InlineKeyboardButton(
            text="🤖 فقط رفع مسدودی دسترسی به ربات",
            callback_data=f"admin_user_banscope_{tg_id}_bot",
        )
        btn2 = InlineKeyboardButton(
            text="✅ رفع مسدودی ربات + فعال‌سازی مجدد سرویس‌ها",
            callback_data=f"admin_user_banscope_{tg_id}_both",
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn1],
            [btn2],
            [
                InlineKeyboardButton(
                    text="🔙 انصراف و بازگشت",
                    callback_data=f"admin_manage_user_{tg_id}_back",
                )
            ],
        ]
    )


def admin_user_ban_notify_keyboard(
    tg_id: int, is_banned: bool, scope: str
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="⚡️ بدون ارسال پیام به کاربر",
                    callback_data=f"admin_user_banaction_{tg_id}_{scope}_none",
                )
            ],
            [
                InlineKeyboardButton(
                    text="📢 ارسال پیام پیش‌فرض سیستمی",
                    callback_data=f"admin_user_banaction_{tg_id}_{scope}_default",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✍️ ارسال پیام دلخواه ادمین",
                    callback_data=f"admin_user_banaction_{tg_id}_{scope}_custom",
                )
            ],
            [
                InlineKeyboardButton(
                    text="🔙 بازگشت به مرحله قبل",
                    callback_data=f"admin_user_ban_{tg_id}",
                )
            ],
        ]
    )


def admin_user_ban_cancel_keyboard(tg_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data=f"admin_manage_user_{tg_id}_back",
                )
            ]
        ]
    )


def admin_user_subs_list_keyboard(
    clients: list[dict[str, Any]],
    tg_id: int,
    current_page: int,
    total_pages: int,
    page_size: int = 5,
) -> InlineKeyboardMarkup:

    rows: list[list[InlineKeyboardButton]] = []
    start_idx = current_page * page_size

    for i, c in enumerate(clients):
        global_idx = start_idx + i
        email = c.get("email", "نامشخص")
        enable = c.get("enable", True)
        st_icon = "🟢" if enable else "🔴"

        btn_text = f"{st_icon} {email}"
        rows.append(
            [
                InlineKeyboardButton(
                    text=btn_text,
                    callback_data=f"admin_user_sub_idx_{global_idx}",
                )
            ]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if current_page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ قبلی",
                    callback_data=f"admin_user_subs_{tg_id}_{current_page - 1}",
                )
            )
        else:
            nav_row.append(
                InlineKeyboardButton(
                    text="⛔️",
                    callback_data="admin_users_list_noop",
                )
            )

        nav_row.append(
            InlineKeyboardButton(
                text=f"📄 {current_page + 1} / {total_pages}",
                callback_data="admin_users_list_noop",
            )
        )

        if current_page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="بعدی ➡️",
                    callback_data=f"admin_user_subs_{tg_id}_{current_page + 1}",
                )
            )
        else:
            nav_row.append(
                InlineKeyboardButton(
                    text="⛔️",
                    callback_data="admin_users_list_noop",
                )
            )
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 بازگشت به مدیریت کاربر",
                callback_data=f"admin_manage_user_{tg_id}_back",
            )
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def admin_user_msg_preview_keyboard(
    tg_id: int, with_header: bool = True
) -> InlineKeyboardMarkup:
    header_btn_text = (
        "🔘 سربرگ مدیریت: فعال ✅" if with_header else "⚪️ سربرگ مدیریت: غیرفعال ❌"
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=header_btn_text,
                    callback_data=f"admin_user_msgtoggle_{tg_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✅ تأیید و ارسال به کاربر",
                    callback_data=f"admin_user_msgsend_{tg_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="✍️ ارسال مجدد پیام",
                    callback_data=f"admin_user_msg_{tg_id}",
                ),
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data=f"admin_manage_user_{tg_id}_back",
                ),
            ],
        ]
    )


def admin_user_msg_cancel_keyboard(tg_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="❌ انصراف و بازگشت",
                    callback_data=f"admin_manage_user_{tg_id}_back",
                )
            ]
        ]
    )
