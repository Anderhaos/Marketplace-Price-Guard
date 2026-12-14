"""Versioned R5 acceptance evidence. Historical receipts are not launch approval."""
from datetime import date

ROOT = "https://github.com/Anderhaos/Marketplace-Price-Guard/"
RECEIPTS = {
    "wb_saas_permission": (
        "2026-12-04", "WB developer account / NoSale",
        ROOT+"issues/141#issuecomment-7412970715",
        "Регистрация NoSale и выделенные лимиты подтверждены в кабинете WB. Числовой профиль и атрибуция — отдельная проверка.",
    ),
    "wb_signed_traffic": (
        "2026-12-04", "Локальный подписанный трафик / базовый токен",
        ROOT+"issues/141#issuecomment-7413223539",
        "Подписанные HTTP 200 и официальная документация лимитов; отчёт за предшествующий период пуст. Это не сверка провайдера.",
    ),
    "wb_pricing": (
        "2026-12-07", "Прайс 26.10.2026 / модель пакетных расходов",
        ROOT+"issues/142#issuecomment-7478324937",
        "235 методов / 75 пакетов, локальная модель. Фактических списаний в доказательстве нет.",
    ),
    "seller_onboarding": (
        "2026-11-11", "Два синтетических продавца / изоляция",
        ROOT+"issues/12#issuecomment-6797602291",
        "Два синтетических магазина проверены; не заменяет нового реального продавца.",
    ),
    "bank_card": (
        "2026-11-11", "Точка / активный merchant, card + SBP",
        ROOT+"issues/12#issuecomment-6792061685",
        "Read-only preflight и банковская сверка: карточный способ доступен, покупка по публичной цене не подтверждена.",
    ),
    "bank_sbp": (
        "2026-11-11", "СБП / исторические тестовые операции 1 ₽",
        ROOT+"issues/12#issuecomment-6792061685",
        "Две оплаченные операции и один возврат сверены с банком; чек продажи и выдача/отзыв доступа зафиксированы в #12.",
    ),
    "owner_refund": (
        "2026-11-11", "Ручной банковский возврат / отзыв доступа",
        ROOT+"issues/12#issuecomment-6792061685",
        "Возврат и отзыв доступа доказаны. Не было приёмки кнопки возврата NoSale.",
    ),
    "legal": (
        "2026-12-01", "Публичная редакция 1.5 / Standard 599 ₽",
        ROOT+"issues/12",
        "Публикация документов разрешена владельцем и зафиксирована в релизном тикете. Новые коммерческие условия требуют сверки.",
    ),
    "offsite_backup": (
        "2026-11-11", "Независимый recovery host / encrypted offsite restore",
        ROOT+"issues/12#issuecomment-6791944141",
        "Расшифровка и восстановление PostgreSQL выполнены. Офлайн-escrow recovery key отдельно не подтверждён.",
    ),
    "ci_and_review": (
        "2026-12-13", "SHA 0f59f4fe6827e815ad61de8f10e0dcbb5ba8a368",
        ROOT+"pull/264#issuecomment-7675201609",
        "CI 3/3, миграция, восстановление и production smoke подтверждены. Владелец принял авторское ревью для технического деплоя; независимое коммерческое ревью не подтверждено.",
    ),
    "promotion_enrollment": (
        "2026-12-05", "Обычные акции WB / source PR #180",
        ROOT+"pull/180",
        "Реализован защищённый сценарий вступления и readback; живое вступление в акцию не подтверждено.",
    ),
    "support": (
        "2026-12-01", "Feedback endpoint / office mailbox",
        ROOT+"issues/12",
        "Доставка обратной связи подтверждена; это не подтверждает входящую почту support@nosale.pro.",
    ),
}

# A historical pass satisfies only the demonstrated criterion, not runtime
# readiness. Commercial changes require fresh legal acceptance.
HISTORICAL_PASS = frozenset({"wb_saas_permission", "offsite_backup", "legal"})


def evidence_rows(requirements, *, now, legal_edition, standard_price, published_bands,
                  formula_selected=False):
    rows=[]
    for key,label in requirements:
        raw=RECEIPTS.get(key)
        if key == "ci_and_review" and now.date() < date(2026,12,13):
            raw = ("2026-12-07", "SHA 3e421f12f317b194b77ab6d008418cbf62f2e517",
                ROOT+"actions/runs/47887063296", "CI 3/3; независимая приёмка новой версии отсутствует.")
        receipt=None
        if raw and date.fromisoformat(raw[0])<=now.date():
            receipt=dict(date=raw[0],scope=raw[1],source=raw[2],summary=raw[3])
        applicable=bool(receipt and key in HISTORICAL_PASS)
        if key=="legal":
            applicable=(applicable and legal_edition=="1.5" and standard_price==59900
                        and not published_bands and not formula_selected)
        rows.append(dict(id=key,requirement=label,
            # Evidence is reviewed history, not a local re-execution.
            verified_locally=False,
            satisfied=applicable,
            status="historical_pass" if applicable else "partial" if receipt else "required",
            receipt=receipt))
    return rows
