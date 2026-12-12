# QY fictional sample pack (青屿样板商贸)

Status: `implementation_preview`, not released. The pack, the isolated sample
command and the try-bundle exporter are verified locally and in unit tests.
A full 30-day run on a blank Ubuntu host with the pinned public images is a
Wave 5 task and has **not** been done yet.

## What it is

`examples/qingyu-trading/` is a 100% fictional second sample company for the
generic installer. Company 青屿样板商贸（QY）, customers 样板门店甲/乙, supplier
样板配件厂 and employee 样板经办甲 do not exist. Every image says
`虚构样本，不可报销`; there are no payment codes, phone numbers, tax numbers or
deliverable addresses (mail uses `example.invalid`). 13% is a sample tax
assumption, not tax advice.

| Group | Content |
|---|---|
| `manifest.json` | pack version, required installer/core/ledger capabilities, date anchors (opening 2026-03-31, period 2026-04-01..30, `Asia/Shanghai`, `CNY`, two decimals, whole-month shift), every file with exact SHA-256, enabled items, budgets and forbidden egress. Pure data only. |
| `masters/`, `opening/` | company settings, Data Import style CSVs (customer, supplier, item, UOM, price, warehouse) plus BOM, employee, accounts and tax; opening stock, opening invoices, balance openings and trial balance (debit 10,900 = credit 10,900); one opening-invoice copy with a bad row. |
| `events/`, `evidence/` | `events.jsonl` covers days 01–30 of the blueprint table in order; evidence is generated from blank layouts: JPEG/PNG photos (rotated and blurred pages), text PDF, tax XML, OFD with embedded XML, CSV/XLSX statements, a synthetic tonal WAV placeholder, and an EML with a PDF attachment. Signatures are deliberately absent and shown as unverified. |
| `expected/` | hand-calculated daily controls and period-end formulas. They are never generated from a run. |
| `variants/partial-receipt-25/` | separate blank scenario: one order line of 25, receipts of 20 and 5, a third receipt of 1 blocked. Not part of the monthly controls. |

Period end: funds 10,274 (bank 10,161, WeChat 0, Alipay 113), customers owe
39, owed to supplier 400, stock 960, net sales 600, cost 240, gross 360,
office 60, charges 1, result 299; both sides 11,377; cash bridge
`299 + 461 − 560 + 100 − 26 = 274`; 10 account transactions, 2 open reviews,
1 open attention; a second full resend changes nothing.

## Commands

```sh
./bizhubctl sample verify-pack --pack examples/qingyu-trading
./bizhubctl sample export-try-bundle --pack examples/qingyu-trading --output /tmp/qy-try
./bizhubctl sample init --pack examples/qingyu-trading --sample-root /srv/qy-sample        # plan only
sudo ./bizhubctl sample init --pack examples/qingyu-trading --sample-root /srv/qy-sample --approve <plan_hash>
```

`verify-pack` checks the manifest schema and every SHA-256, rejects extra or
symlinked files, executable expressions, URLs, XML entities, active PDF
elements, spreadsheet formulas, real-looking contacts and private markers, then
replays all 30 days through an independent double-entry and stock model and
compares each day with `expected/`.

`init` only plans or starts a disposable project: pinned public images, a new
Compose project derived from the sample root, new empty volumes, loopback
access, worker and cloud duty off, fresh secrets. It refuses an existing or
non-sample site, a root inside an installation, any volume, module, company
merge, copied secrets or real channel (WeCom, Feishu, DingTalk, mail), an
unverified pack, and any host that already has BizHub state or containers.
The ledger starts empty; events are fed later through the normal intake,
preview, confirm and readback path.

`export-try-bundle` writes a static bundle from a verified pack using a fixed
field whitelist: five numbers, the 39 trace (904 − 226 − 300 − 226 − 113),
the two different 226 steps, one page-only review choice, preset replies and
metadata-stripped synthetic images. It rejects unknown fields, URLs, markup,
tool/session/secret fields and images that are not public synthetic pack
images. Data must stay within 250 KiB gzip (first screen 350 KiB). Nothing is
published to the website by this command.

## Rebuilding the pack

`scripts/build_qingyu_sample.py` regenerates everything except `expected/`
(hand-written) on macOS: glyphs come from an OFL font through
`scripts/rasterize_text.swift`, all encoders use the Python standard library,
and the output is byte-for-byte repeatable. Installers never run it.
