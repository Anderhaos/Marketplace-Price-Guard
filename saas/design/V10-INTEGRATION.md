# v0.10 seller interface migration (#242)

Approved reference: NoSale-reference-v10.html, SHA256 e80bcb29d01b691c50c5f3b317ff3007b3b8c6139698b191694818fde626516b.
Baseline: 76e250b9aea7546d9384bfde6245ce40f7e25243. The old rejected layout PR is not merged.
The exact pinned Platform Kits artifacts from bc76b189fab578b68b37a12f3ef992c9a89cb19e are reused.

First slice: quick actions with accessible native anchored disclosure as a transitional SSR adapter; actual generated Kit submit component; global WB discount uses the existing signed preview, limits, ownership, access policy and queued confirmation. No marketplace write occurs during preview. More than 1000 products is rejected, not silently truncated.

Pending: actual interactive Kit Popover adapter, full header/sidebar, catalogue and batch modes, filters/sorting, settings, promotions, history, desktop/mobile light/dark visual acceptance and CI before deployment. No demo data or credentials in repository.
