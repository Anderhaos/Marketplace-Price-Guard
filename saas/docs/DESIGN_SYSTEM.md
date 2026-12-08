# NoSale: product design and UI authority

Canonical donor: [Platform Kits design system](https://github.com/Anderhaos/platform-kits/blob/bc76b189fab578b68b37a12f3ef992c9a89cb19e/docs/design-system/README.md), exact SHA `bc76b189fab578b68b37a12f3ef992c9a89cb19e`. Read the integration guide, component gallery, actual exports and contract at that SHA. OrbitAI's own kit SSOT tests are a reference for enforcement, not a source to copy. AI Platform policy `policies/platform-kits.md` governs reuse.

## Consumer boundary

NoSale is a Django SSR portal; do not rewrite it as a SPA or copy shared Kit source. The official `pnpm design:pack` distribution archives are pinned by SHA256 in `design/kit.lock.json`, installed with npm lockfile, and contain the real Kit packages. For SSR-compatible presentation primitives, `design/build.mjs` uses React's static renderer on the actual Kit exports (Card, Button, IconButton, StatusPill) to generate Django templates; it does not reconstruct their HTML manually. Theme is an inherited `nosale` preset based on `default`, dark, retaining the existing violet brand. Kit CSS is the unmodified distributed stylesheet. The generated artifacts are checked byte-for-byte; never edit them. No production Node process or network package install is required. Interactive controls/overlays that require Kit hooks need a proper React integration, not a second native replica.

Build: `cd saas/design && npm ci && node build.mjs`. Verify: `node build.mjs --check`. The latter runs actual package design-lint on migrated templates and domain CSS, no disabled rules. Browser CI also checks desktop/narrow layouts, readability, no horizontal overflow, permission states and real interaction flow. Product geometry is centralized in `portal/static/design/theme/geometry.css`; semantic colors/type/spacing/radii are from the Kit. The scope is explicitly transitional: legacy template/CSS, native forms/dialogs and legacy press handler elsewhere are NOT claimed compliant. Migrate rather than append overrides.

## Product handoff

| Screen | Purpose | Structure |
|---|---|---|
| Products | Daily operations | Store, protection and factual freshness, search/filter/sort, synchronized list/cards, selectable rows, current and original price, actual discount vs effective limit, truthful status. Secondary rules and pricing editors on demand. |
| Promotions | Decide what needs attention | Participation and candidates, violations/unknowns first, evidence and dates; explicit actions, never invent profit or enrollment. |
| Settings | Configure service | Subscription and checks including current paid amount and period, future quote only when verified; stores/tokens, notifications, account. |

Desktop catalogue defaults to aligned list; cards remain a valid user preference. Narrow view has one readable column or compact list, not a scaled-down desktop. Price and limit are distinct; unknown/stale data is never green. Status is semantic, not decorative. Full names and articles must be readable, including 320px. Images are identifiers rather than advertisements. Bulk actions are contextual. No UI change may alter CSRF, seller/store scope, access, marketplace writes or billing semantics.

## Migration acceptance

1. Catalogue card/list: Kit-generated shared surface, actions, status and tokens. Remove superseded card CSS rather than layering it.
2. Common seller shell and controls: one Kit adapter/entry, accessible search/selection/forms/feedback; migrate all legacy local styles and dialogs.
3. Promotions and settings: Kit components and meaningful hierarchy; preserve product data and permissions.
4. Full migration: visual review at 320/390/768/1365/1920 with realistic product titles, all loading/empty/error/offline/disabled states, keyboard/touch, actual Kit runtime audit. Full static lint of seller surfaces with zero findings; no baseline or blanket exceptions. Only then call the seller UI compliant. User review of actual production UI remains required.

New changes to migrated components must pass the same checks; do not import a second UI kit or add per-screen color/button/card definitions.
