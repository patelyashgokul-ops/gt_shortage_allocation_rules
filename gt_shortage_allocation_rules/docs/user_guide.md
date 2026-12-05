# Configuration and operation

## Roles and companies

Allocation User can analyze, simulate and submit. Allocation Manager reviews,
overrides, approves, applies, reconciles, releases and closes. Allocation Auditor
has read-only allocation access. Ordinary warehouse users retain their native
operations subject to managed authorization limits. An internal user without an
allocation role cannot access confidential allocation reporting. Native stock and
sales permissions remain necessary. Never use administrator credentials for daily
work. Users must select a permitted company; records and physical pools are
company-specific even when product variants are shared.

## Configure customer priorities, policies and quotas

Open Inventory's allocation menus. Customer Priorities contains company priority
levels with stable codes and ordering; lower sequence has higher priority. Assign
the Allocation Priority on the commercial customer in the appropriate company.
Child contacts aggregate to their commercial customer. Company assignments can
differ for a shared customer.

Create an Allocation Policy with company, warehouse, product, strategy and effective
dates. Do not overlap enabled revisions for the same scope. Add Customer Quotas on
the draft policy: one commercial customer per policy, valid percentages and a total
at most 100%. Use 50/30/15/5 for the four-dealer example. Quotas apply to the current
allocation pool; they are not recurring monthly entitlements. Demand caps and UoM
rounding apply, and usable unused quota is redistributed deterministically.
Customers without quota do not get an invented fixed quota.

Enable only after checking the source configuration and existing reservations.
Enabled policy revisions are immutable. Retire a revision and create a New Revision
to change its terms. Retirement, expiry or archival does not remove unresolved
managed coverage; retire the operational scope only after reconciliation.

## Detect, simulate, review and apply

1. Open the dashboard and select company, warehouse and product. Current stock and
   demand come from eligible native moves and owned physical inventory. Forecast
   receipts do not increase the available pool.
2. Choose Analyze and Simulate / Generate Allocation. Calculate Allocation displays
   physical availability, protected reservations, demand, proposed additional
   allocation and pending shortage. Saving a simulation creates historical source
   evidence. Calculation and simulation do not reserve stock.
3. Review customer and move quantities, then Submit for Approval. The internal
   reviewer activity helps managers find submitted decisions.
4. A manager can Override Allocation with a mandatory business reason. Reviewed
   quantities must remain within stock, unmet demand and UoM constraints. Original
   proposals and revisions remain visible. Reject or cancel inappropriate batches
   through the confirmation workflow and supply the required reason.
5. Approve the reviewed decision. Approval is a decision snapshot, not a stock
   reservation or availability guarantee.
6. Apply Allocation through the protected confirmation. The server revalidates
   source stock, reservations, demand, policy, priorities, quotas and configuration.
   A changed source requires a replacement simulation and fresh approval.
7. Confirm the applied status, actual additional quantity and native delivery move
   reservations. Original sales quantities remain intact. Retrying an already
   applied batch must not reserve the stock twice.

Priority allocation fills the highest-ranked customers first. Proportional
allocation follows eligible unmet customer demand. Quota allocation begins with
configured shares of the current pool. All use the same live calculation engine;
different strategies should be compared with independent stock fixtures.

## Distributor example (illustrative units)

Physical stock 700, protected reservations 100, order demand 1,000: unmet demand
900, allocation pool 600, shortage 300. Quota proposal for A/B/C/D is 300/180/90/30.
A justified manager override to 250/180/120/50 still allocates exactly 600.
With protected reservations 50/20/20/10 the resulting total reservations are
300/200/140/60. Pending unreserved demand is 100/100/60/40, totaling 300.
Coverage is 70%; no delivery is implied and physical stock remains 700 until an
actual delivery. These are example data, not customer results.

## Inventory lifecycle

Check Availability, schedulers and direct native quantity writes cannot grant
extra coverage for managed demand. Existing legitimate reservations are protected;
the addon does not steal another customer's reservation. Unsupported configurations
must be corrected before proceeding, rather than bypassed with a context flag.

Use native delivery validation for authorized quantities. For demand 100 with
additional authorization 60 and delivery 40, historical applied remains 60,
outstanding demand becomes 60 and unused original authorization is at most 20.
Create the native backorder when requested; splitting does not duplicate rights.
Remaining demand needs stock and a new approved cycle before extra reservation.
Increasing sales quantities does not increase authorization. Reductions,
cancellations and returns are reconciled against the original coverage; returns
do not automatically refund consumed allocation rights.

After new physical stock arrives, simulate the remaining shortage again, approve
and apply the next cycle. When the entire eligible unmet scope can be covered,
a manager may use Normal-stock Release on Managed Delivery Scopes, with its
confirmation and reason. This revalidates sufficiency and grants/reserves only
the eligible remaining demand. It is not an automatic receipt action.

Use Reconcile Managed Demand and batch reconciliation to compare actual native
reservation/delivery against entitlement balances. Investigate drift. Controlled
Release can release attributable reserved coverage or retire measured missing
authorization with a reason; it does not invent stock. Consume, cancel or release
remaining rights, resolve blocking exceptions, and Close reconciled applied
allocations. Scope retirement has additional demand/policy prerequisites. Closing
a batch alone does not disable managed demand protection.

## Dashboard, reports and audit

The dashboard offers Shortage Analysis, Customer Allocation, Allocation Performance,
Reservation Reconciliation, Pending Demand and Exceptions. Select a single product
for quantity totals; Units and kg must not share a quantity sum. Customer filters
do not redefine the physical allocation pool. Current demand excludes done/cancelled
moves and deduplicates native backorders. Current reservations come from native
stock, while original proposal, reviewed, approved and historical applied quantities
retain their own meanings. Execution accuracy measures verified applied against
approved execution, not current delivery or customer service performance.

Use the historical date basis and period consistently; snapshots are not current
demand. The maximum historical range is 366 days, live scopes 100, and report/CSV
rows 5,000; narrow filters if limits are reached. Customer pickers initially show
200 customers and support authorized search.

Print Shortage Allocation Summary and Customer Allocation Statement through their
report actions. Authorized CSV exports respect the selected dataset and filters,
UoM and company access. Inspect exports with your usual spreadsheet protections.
Audit History records overrides, decisions, application, delivery/release attribution
and reconciliation evidence. Application users cannot edit this history; database
administrators remain privileged and are outside application-level immutability.

Native execution can take tens of seconds on representative distributor data;
wait for the operation and inspect its result before repeating it. No execution
latency SLA is offered. See troubleshooting for blocked operations.
