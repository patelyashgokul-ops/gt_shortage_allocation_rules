# Safe retirement, uninstall and reinstallation

Use a disposable database to rehearse removal. Back up production database and
filestore and agree an operational cutover with the stock manager before removal.
Uninstallation removes custom allocation history under native Odoo behavior;
export required audit/report evidence first. Reinstallation does not restore it.

1. Stop new managed sales/approvals during retirement and review every company,
   including archived policies and expired revisions.
2. Cancel or reject submitted and approved unapplied allocations through their
   protected reason/confirmation workflow.
3. Reconcile reservations, actual deliveries, backorders, remaining customer demand,
   entitlements and blocking exceptions. Complete or cancel native demand using
   normal business procedures. Use controlled release only where justified;
   never automatically unreserve customer commitments as a removal shortcut.
4. Consume/cancel/release remaining authorization, resolve discrepancies and close
   eligible applied batches. Preserve historical applied and approval evidence.
5. Retire every enabled planning revision. Retire each operational Managed Delivery
   Scope with a reason once its outstanding demand and authorization are zero.
   Archiving or expiry alone is insufficient. Batch closure alone is insufficient.
6. Confirm all companies are retired. An addon guard refuses native uninstall while
   scopes, enabled revisions, submitted/approved or unclosed applied batches remain.
   This is an application prerequisite; privileged SQL/database administrators can
   still bypass application protections and must follow the same procedure.
7. Uninstall using Odoo's standard Apps procedure in a maintenance window. The hook
   removes only addon coordination objects; it does not delete native orders,
   deliveries or stock and does not automatically unreserve inventory.
8. Inspect native physical/reserved quantities and delivery states after uninstall.
   Standard stock behavior resumes without this addon's controls. Do not reopen
   formerly managed demand assuming old authorization is still enforced.
9. To reinstall, install normally and configure new policies deliberately. Verify
   default priorities/sequence and native stock consistency. Historical custom
   records removed by uninstall require restoration from a suitable backup if needed.

Do not remove source files or force uninstall while active managed inventory remains.
