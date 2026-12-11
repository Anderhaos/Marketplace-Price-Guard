# NoSale — актуальный продуктовый роадмап

**Решение владельца от 03.12.2026.** Исполнимая очередь и критерии приёмки — [GitHub Issues](https://github.com/Anderhaos/Marketplace-Price-Guard/issues). Этот файл — индекс продуктовых направлений и зависимостей; не второй таск-трекер. Более ранние планы от 23.10.2026 и сохранённый ниже план адаптеров — исторические, при конфликте применяются актуальные задачи и решение владельца.

## Продукт и коммерческие границы

| Тариф | Цель | Цена и статус |
|---|---|---|
| Standard | Самостоятельная защита цен/скидок, существующие мониторинг акций, уведомления и история | 599 ₽/месяц; существующие права и условия сохраняются |
| Smart | Всё из Standard + полноценный агент управления магазином в рамках проверенного API | Цена не утверждена; ориентир 2 990–4 990 ₽ — гипотеза, не оферта; скрыт до приёмки |

WB-first: регистрация облачного сервиса подтверждена владельцем, выпуск сервисного секрета разрешён. Живое подписание, provider attribution и фактические лимиты ещё требуют доказательств. Бесплатный переходный период до 16.12.2026 включительно, тарификация с 17.12.2026. OAuth и каталог не блокируют нынешнюю разработку. Самостоятельная разработка Ozon отложена; сохранять общие контракты и существующую совместимость. Другие площадки не входят в текущий scope.

## Итерации — результат, а не количество PR

1. **01 Standard 599 ₽:** #12, #141, #142 — экономика, лимиты, scheduler, защита, нагрузка и реальная приёмка WB. Не требует Smart или OAuth. Не закрывать по одному промежуточному PR.
2. **02 Smart: фундамент агента:** #154, #155, #32, #106 — исполнение, права, цены, юнит-экономика и акции.
3. **03 Smart: коммерческое управление:** #156, #157 — реклама, продажи и аналитика.
4. **04 Smart: операционное управление:** #158, #159 — остатки, поставки, заказы, карточки и коммуникации.
5. **05 Smart: коммерческий релиз:** #153 — целостная приёмка, себестоимость, согласованные цена и права, решение владельца.

Внутри итерации выполнять связанные критерии одним крупным срезом, точечные проверки перед единым применимым CI; не дробить на микрозадачи. Продолжать до объективного gate. Источник статуса — реальные критерии Issues, не количество коммитов.

## Очередь разработки

| Направление | Приоритет | Задачи / зависимости | Статус на 03.12.2026 |
|---|---|---|---|
| R5 — коммерческая приёмка Standard | P0 | [#12](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/12), [#141](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/141), [#142](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/142) | В работе; не зависит от R6 |
| Экономика, лимиты и надёжность WB API | P0 | #141, #142; оставшиеся AC: пакетная сверка, scheduler, load и live acceptance | Частично реализовано, не закрыто |
| R6 — Smart Agent | Эпик | [#153](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/153) | Запланировано |
| R6.1 — Shared Agent Execution | P0 | [#154](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/154), #35, #38, #141/#142 | Запланировано |
| R6.2 — Юнит-экономика и акции | P0 | [#155](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/155), #32, #106, #154 | Запланировано |
| R6.3 — Реклама | P1 | [#156](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/156), #154, #155, #142 | Запланировано |
| R6.4 — Аналитика | P1 | [#157](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/157), #32, #142 | Запланировано |
| R6.5 — Остатки, поставки, заказы | P2 | [#158](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/158), #154, #157 | Запланировано |
| R6.6 — Карточки, отзывы, коммуникации | P2 | [#159](https://github.com/Anderhaos/Marketplace-Price-Guard/issues/159), #154, #142 | Запланировано |

Существующие задачи не дублировать. #32 — Finance и доказуемая экономика, #106 — UI акций, #35 — read-only MCP, #11 — ранее принятые плановые рекомендации. Остальные бизнес-возможности WB добавляются после поэндпоинтовой проверки текущего доступа. Ozon #126 — отложен как самостоятельное направление; не удалять существующий код и регрессии.

## Принципы и приёмка

- Один NoSale, общий биллинг и права (AccessGrant/OwnerTariffOffer), общий учёт API, существующий AI Platform/MCP. Не создавать параллельный продукт, подписку или механизм доступа.
- Агент: наблюдение → рекомендации → подтверждённое исполнение → ограниченная автономия после отдельной приёмки. Не выдавать произвольный HTTP модели; проверять разрешения, правила, данные, экономику, квоты, результат и аудит. Existing Smart grants не расширяются автоматически.
- Проверять конкретный метод WB, тип токена, категории, лимиты, стоимость и свежесть. Базовый токен с секретом не гарантирует доступ ко всем методам. Без скриншотов кабинета, живых ответов и доказательств не считать внешнюю приёмку выполненной.
- Standard 599 ₽ сохраняется, критичная защита приоритетнее аналитики Smart и не зависит от AI. Стоимость Smart — только после измерения расходов и решения владельца.
- Исходники и реализация: [правила доставки](docs/DELIVERY_PROCESS.md), одна задача/ветка/PR, применимые CI, self-review, merge, cleanup. Функции и релиз считать готовыми только после полного DoD, а не одного PR.

## Исторический план адаптеров (legacy, не активная очередь)

The project is now built as a universal marketplace price guard.

## Implemented

### Wildberries

- Read goods, prices, discounted prices, and seller discount.
- Check whether seller discount is higher than allowed.
- Send discount reset task in `LIVE` mode.

## Next adapters

### Ozon

Needed:

- Study seller API methods for product prices and discounts.
- Add credentials format, probably `Client-Id` + `Api-Key`.
- Create `app/marketplaces/ozon.py`.
- Normalize Ozon products to the common product shape.
- Implement discount or price update method after testing with a seller account.

### Yandex Market

Needed:

- Study campaign/business API access.
- Add token/account settings.
- Create `app/marketplaces/yandex_market.py`.
- Normalize products to the common product shape.
- Implement safe update method after testing with a seller account.

## Common product shape

Every adapter should return products like this:

```python
{
    "name": "seller article",
    "nm_id": "marketplace product id",
    "price": 1000,
    "discounted_price": 900,
    "current_discount": 10,
    "allowed_discount": 0,
    "currency": "RUB",
    "source": "MARKETPLACE_API",
}
```

The site and rules should not depend on one marketplace directly.

