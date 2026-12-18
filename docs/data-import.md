# Data and action contracts

## Current v0.7 preview boundary

`v0.7.0-preview.1` deliberately stops carrying a second public batch-import
implementation. Customer CSV, JSON, ERP, mail, or browser adapters stay outside
the server and translate source evidence into the four typed common Owner
actions exposed by the one MCP:

- `master_data`: create/replay parties, products, units, and locations through
  the catalog Owner;
- `inventory`: immutable movement, stocktake, and reversal actions;
- `procurement`: order, revise/cancel, and receipt actions;
- `sales`: order, revise/cancel, fulfillment, and return actions.

Every mutation remains:

`typed input → preview → explicit approval → apply → exact readback`

Preview binds the complete action and current state generation. Apply recomputes
the action inside the Owner transaction. Input drift, state drift, missing
dependency, unknown master data, negative stock, over-receipt/fulfillment/return,
or reused idempotency identity with different content fails closed. Exact replay
returns the existing receipt/readback without another write.

The public `bizhub-mcp` plugin is strictly read-only and uses a `0600`
`BIZHUB_AI_TOKEN_FILE` holding a standard ERPNext native API token (never a login
password). It exposes seven bounded installation, health, five-state
`bizhub_backup_status`, resource-query, and `bizhub_action_preview` tools
(`master_data`, `inventory`, `procurement`, or `sales`), and never performs direct
mutations.

Controlled ERPNext configuration, custom fields, print formats, and batch CSV
imports run directly against Frappe `v16.61.0` native `POST /api/v2/mcp` (13
built-in tools), REST v2, and `/api/method/upload_file` + `Data Import` once an
administrator has explicitly opened business (`site_stage: "live"`); backup age
never blocks these writes. Permissions rely
100% on ERPNext native accounts and roles (administrator/developer accounts carry
full authority; employee accounts remain restricted to their assigned ERPNext
roles), while opening balances go through the single opening-balance Owner
(`preview → owner confirmation → apply`). It never accepts a database path, SQL,
arbitrary URL, shell command, or credential value. Credentials and
customer-specific source interpretation remain outside chat and repository files;
see
[`plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md`](../plugins/bizhub-core/skills/bizhub-bootstrap/SKILL.md).

## Historical preview contracts

The immutable `v0.5` and `v0.6` previews demonstrated external-identity
reconcile, successor identity, aliases, and one atomic dependency-aware party
bundle. Those tagged releases and their evidence remain available under
[`docs/verification/`](verification/), but their separate
`/api/imports/*` implementation is not an active endpoint in `v0.7`.

Reintroducing batch import, external mapping, or dependency bundles requires
moving the customer-neutral contract into the canonical common source and
shipping a new common artifact. It must not be restored by adding features to
the retired legacy public directory.
