"""Owner-facing labels for the canonical read-only release report.

No separate readiness calculation, manual approvals, or provider requests.
"""

CHECKS = {
    "security": ("Безопасность", "Проверить HTTPS, cookie, email/PIN и контроль доступа."),
    "owner": ("Учётная запись владельца", "Проверить состав активных администраторов."),
    "wb": ("Сохранённые данные WB за 24 часа", "Проверить актуальные цены и незавершённые операции. Это не гарантия выбранного интервала."),
    "offers": ("Действующий коммерческий договор", "Сверить тариф и возможности с утверждёнными условиями."),
    "bank_fiscal": ("Настройки оплаты и чеков", "Проверить шлюз и кассу; реальные платежи подтверждаются отдельно."),
    "admin_refund": ("Возврат через NoSale", "Подтвердить согласованный возврат и отзыв доступа."),
    "wb_secret": ("Сервисный секрет WB", "Проверить атрибуцию и числовой профиль в кабинете WB."),
    "wb_price_catalog": ("Прайс API WB", "Сверить выбранный прайс и его срок действия."),
    "wb_scheduler_rollout": ("Технический допуск планировщика", "Приёмка лимитов и активация расширенного режима отдельно."),
    "standard_formula_rollout": ("Формульная стоимость", "Проверить оплату по выбранной формуле и действующему прайсу WB."),
    "standard_operational_limits": ("Операционные лимиты Standard", "Утвердить интервалы цен и акций."),
    "wb_budget_rollout": ("Бюджет API", "Закрыть начальный учёт, неизвестные операции и утвердить лимиты."),
}


def present_release(report):
    checks = [
        {**row, "label": CHECKS.get(row["id"], (row["id"], ""))[0],
         "next_step": CHECKS.get(row["id"], (row["id"], ""))[1]}
        for row in report["checks"]
    ]
    return {**report, "checks":checks}
