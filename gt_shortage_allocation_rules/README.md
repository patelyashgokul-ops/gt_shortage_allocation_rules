# Shortage Allocation Rules

Golok Technology · Odoo 20 Community only · OPL-1 · USD 129

Allocate scarce physical stock across confirmed customer orders with priority,
percentage quota or proportional allocation. Simulate first, submit for manager
review, record justified overrides, approve, revalidate and apply exact native
stock reservations. Approval alone does not reserve inventory.

This development release candidate is **not approved for publication**. Release
verification and outstanding gates are tracked separately in development evidence.
The current release version is 20.0.5.0.0; this is the initial commercial candidate,
not a claim of five previous commercial releases.

The application preserves original order quantities and existing reservations.
Managed reservation and delivery controls, remaining authorization after partial
delivery, native backorders, repeated cycles, controlled releases, reconciliation,
dashboard, customer analysis, audit evidence, two PDF reports and authorized CSV
exports are part of the supported workflow. Historical applied quantities remain
separate from current stock reservations and delivered quantities.

Required configuration: untracked company-owned inventory products, confirmed
make-to-stock sales, one-step customer deliveries and manual outgoing reservation.
Policies apply to one product and warehouse in one company. Restrictions begin
when a managed policy is enabled; installation alone creates no stock or sales.

Start with [installation](docs/installation.md), then follow the
[user guide](docs/user_guide.md). See [troubleshooting](docs/troubleshooting.md)
and [safe removal](docs/removal.md) before operational changes.

Excluded: lot/serial tracking, multi-step outgoing routes, MTO, dropshipping,
chained procurement, manufacturing allocation, incoming forecasts, consignment,
package/ownership restrictions, cross-warehouse transfers, reservation stealing,
automatic purchasing/delivery validation, customer portal, integrations and AI.

Support: Golok Technology — patelyash.gokul@gmail.com.
[Request Demo](mailto:patelyash.gokul@gmail.com?subject=Schedule%20Demo%20-%20Shortage%20Allocation%20Rules)
or [Contact Support](mailto:patelyash.gokul@gmail.com?subject=Support%20-%20Shortage%20Allocation%20Rules).

Source and use rights are governed by [LICENSE](LICENSE). Dependency licensing is
listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
