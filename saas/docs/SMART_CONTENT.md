# R6.6 — read-only content and communications, 2026-12-06

Official WB docs: https://dev.wildberries.ru/docs/openapi/customer-communication
- GET /api/v1/questions and GET /api/v1/feedbacks, category Questions and Feedbacks,
  signed base 3/s, 333ms, burst 6; unsigned 5/hour. Explicit nmId,
  isAnswered, take=20, skip=0..180, dateDesc. Local 5s seller and service gate.
  Unknown price is not free, existing budget/receipt required. First/current page
  only; no aggregate counts. No buyer usernames, media, links or order data
  from provider fields stored. Seller-only encrypted snapshot of bounded text;
  free text may contain personal data, never passed to AI/MCP.
- Existing Content list POST /content/v2/get/cards/list reused with exact nmID
  selection, textSearch, withPhoto=-1, cursor.limit=100 and ascending sorting.
  Existing documented listing rate gate (80/min, 750ms), signed-only for
  Smart selected lookup. No change to ordinary Standard traversal. Separate
  read-only Content token. Current source:
  https://dev.wildberries.ru/knowledge-base/articles/01a10373-53b9-71a9-ba1c-092159861e70/edit-listing-data
- Local title/description/known characteristic preview requires explicit seller
  facts and exact snapshot revision; characteristic type/schema is not validated
  for provider writes. No change to local Product or WB. A real update requires
  current GET /content/v2/object/charcs/{subjectId}, full field/size/barcode/
  document preservation, POST /content/v2/cards/update and readback/error list.
  Not implemented as a write in this slice.
- Questions PATCH /api/v1/questions, feedback POST /api/v1/feedbacks/answer,
  subsequent GET /api/v1/question or GET /api/v1/feedback for readback:
  require separate write credential, specific approval, immutable send receipt,
  moderation handling. No write route here. Existing reply state is shown without
  claiming moderation completed. Only explicit unanswered known status gets
  local draft; unknown/replied/warned state fails closed. Editing answers, chats,
  returns, media and documents not admitted. No external model call.

Smart only, default-off readiness, separate voluntary category consent, stable
seller identity, current owned SKU, encrypted token and reports, bounded pages,
30min freshness and server revision CAS, revocation deletes local data.
Refresh replaces the current page and its draft. No production or tariff change.
Live access, attribution, category-specific write approval and readback are open.
