# Troubleshooting and support

| Symptom | Check and corrective action |
|---|---|
| No applicable policy | Company, product variant, warehouse, enabled revision and effective dates. Create an eligible draft then enable it through the manager workflow. |
| Unsupported product | Use an active untracked inventory product, eligible company ownership and make-to-stock route. Tracked, MTO and forecast demand are excluded. |
| Invalid warehouse configuration | One-step outgoing, correct company and internal source subtree, customer destination, active operation and manual reservation. Avoid packages/consignment. |
| Invalid quota | Commercial customer, one row per policy/customer, percentage precision and total at most 100%; change through a policy revision. |
| Stale allocation | Stock, demand, priority, quota or configuration changed. Preserve the old evidence, create a replacement simulation, review and approve again. |
| Insufficient stock | Recalculate current eligible owned physical stock after protected reservations. Do not change order quantities to make a batch fit. |
| Execution failure | Inspect exception and native stock records. A failed stock-changing batch must roll back in full. Reconcile, correct the source and follow the permitted retry/replacement workflow. |
| Unauthorized reservation or delivery | Compare authorization and current reservations. Obtain a new approved allocation or controlled normal-stock release where eligible. Do not bypass using imports, direct writes or context flags. |
| Backorder reconciliation issue | Verify native split links, delivered quantity and remaining rights; run manager reconciliation. Never copy historical applied quantities into a new entitlement. |
| Reservation drift | Check native quants, moves, deliveries and current coverage. A manager can retire measured missing rights with a reason or correct the native inventory problem. Preserve audit evidence. |
| Restricted record visibility | Allocation role, native stock/sales permissions, current and allowed companies, source record rules. Broad sudo access is not a troubleshooting fix. |
| PDF missing or glyphs absent | Verify native PDF engine, wkhtmltopdf, reachable local report URL and installed fonts. Render a real PDF, not just HTML. |
| Reporting exceeds limits | Select product/warehouse/customer and a narrower historical range. Avoid combining incompatible UoMs. |
| Uninstall refused | Follow the safe removal guide across every company, including archived revisions; reconcile and retire operational scopes first. |
| Native filestore GC assertion | The pristine Windows verification runtime has an unresolved native Odoo attachment-cleanup failure. This candidate is not certified for publication. Use an officially corrected supported runtime and repeat verification; do not patch core files or delete customer attachment data as an addon workaround. |

Contact Golok Technology at patelyash.gokul@gmail.com. Include module/Odoo version,
operation, redacted error text, selected company/warehouse configuration, timestamps
and minimal reproduction steps using fictional data. Provide a redacted screenshot
only when needed. Do not send passwords, API keys, full production database dumps
or confidential customer/stock data by default. No response-time guarantee or
external support service is implied.
