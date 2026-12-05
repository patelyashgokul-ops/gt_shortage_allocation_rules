# Installation and prerequisites

Use Odoo 20 Community. Other versions and Enterprise are outside the supported
release. Required addons: stock, sale_stock, mail and web. The web dependency is
used directly by the dashboard, Chart.js and PDF layouts. Use a Python/PostgreSQL
combination supported by your Odoo server; verification environment details belong
to the release evidence, not a universal deployment guarantee.

Use a maintained official Odoo 20 revision. Earlier native attachment garbage
collection code could pass a cleanup suffix into a path validator and fail during
test cleanup. The official 20.0 branch at commit
44f5a49d6f6ea75f4e96f4ba80cad09ce272d584 includes the native recovery correction.
Rehearse attachment maintenance on your deployment; Windows read-only-file cleanup
warnings require separate administrator attention. The addon does not patch native
attachment storage or disable test cleanup.

1. Back up your database and filestore. Test in a separate database first.
2. Place the single gt_shortage_allocation_rules directory on the addons path.
3. Restart Odoo, update the Apps list and install Shortage Allocation Rules.
   Administrators may also use the standard odoo-bin -i option with a selected
   database, addons path and --stop-after-init. Supply server credentials through
   protected configuration, never the command history.
4. Grant the intended allocation role and the native stock/sales permissions
   needed for that person's work. Allocation roles do not grant broad native
   stock or sales administration rights. Select allowed companies explicitly.
5. Set a company allocation reviewer for internal review activities. Check that
   the reviewer can read that company's records.
6. Configure each supported warehouse for one-step outgoing customer deliveries
   and manual reservation. Use active, untracked inventory products and
   company-owned stock in the policy warehouse's internal source subtree.
7. Assign customer priorities and prepare a draft policy/quota set before enabling
   the policy. Enabling establishes the managed scope and preserves valid existing
   reservation coverage; it is an operational action, not just a visual setting.

The database owner must be permitted to create this addon's PostgreSQL coordination
tables, functions and triggers. These protect concurrent native stock writes;
installation fails if they cannot be installed. No Odoo core files are patched.

The native Odoo PDF engine and wkhtmltopdf must be working. Configure a reachable
local report URL and fonts with the glyphs your reports require. HTML previews
alone do not establish that your deployment can generate PDF files.

No demo customers, orders or stock are loaded by standard installation. Company
priority defaults and a batch sequence are initialized. Restrictions apply only
to explicitly managed product/warehouse scopes.

For distributor-scale workloads, have the database administrator review PostgreSQL
query planning and JIT settings. Final large-fixture verification uses `jit=off`
on its disposable database. Default-JIT diagnostics produced prolonged guarded
snapshot reads. Keep autovacuum/ANALYZE enabled and planner statistics current;
rollback-only bulk test fixtures require an explicit statistics refresh before
measurement. This tuning changes query execution, not permissions or transaction
safety; it is not applied automatically by the addon. Rehearse your own workload
before production and allow for slow native stock application. No latency SLA is
offered, and default-JIT distributor-scale latency is not certified by this release.

For upgrades, back up first, replace the addon, restart all workers and use the
standard selected-database -u gt_shortage_allocation_rules procedure. Retain
historical allocation, scope and entitlement data. Do not reset tables or lower
the installed version to force a downgrade. This initial candidate retains the
existing development version 20.0.5.0.0 and includes existing migration resources.
