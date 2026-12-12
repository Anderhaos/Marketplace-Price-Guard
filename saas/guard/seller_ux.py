"""Read-only presentation state; never authorizes or schedules an operation."""


def protection_state(*, enabled, read_only, token_readonly, reconnecting,
                     expired, permitted, checks_enabled, emergency_stop,
                     write_hold, error, stale):
    def state(key, label, detail):
        return dict(key=key, label=label, detail=detail)
    if reconnecting:
        return state("paused", "Проверка ключа", "Автоматические изменения приостановлены до проверки нового ключа.")
    if expired:
        return state("attention", "Ключ истёк", "Замените API-токен в настройках.")
    if read_only or token_readonly:
        return state("readonly", "Только чтение", "NoSale не изменяет цены WB; локальные правила сохраняются.")
    if not enabled:
        return state("off", "Выключена", "Автоматическая защита не запрошена.")
    if not permitted or not checks_enabled or emergency_stop:
        return state("paused", "Приостановлена", "Проверки недоступны: проверьте доступ, настройки сервиса и бюджет API.")
    if write_hold:
        return state("attention", "Ожидает подтверждения", "WB ещё не подтвердил операцию; новые изменения приостановлены.")
    if error:
        return state("attention", "Сбой синхронизации", "Защита запрошена, но последняя проверка не завершена. Смотрите причину и срок следующей попытки.")
    if stale:
        return state("attention", "Проверка задерживается", "Защита запрошена. Часть сохранённых цен вышла за выбранный интервал; новые цены ещё не подтверждены.")
    return state("on", "Включена", "Правила включены, данные актуальны. Исправления зависят от WB API.")
