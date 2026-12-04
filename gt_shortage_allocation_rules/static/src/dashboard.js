import { Component, onWillStart, onWillDestroy, proxy, useProps, t } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { useChart } from "@web/core/utils/chart_hook";
import { formatFloat } from "@web/views/fields/formatters";
import { deserializeDateTime, formatDateTime } from "@web/core/l10n/dates";
import { _t } from "@web/core/l10n/translation";
import { standardActionServiceProps } from "@web/webclient/actions/action_plugin";

export class AllocationChart extends Component {
    static template = "gt_shortage_allocation_rules.Chart";
    props = useProps({ labels: t.array(t.string()), datasets: t.array(t.object()), title: t.string(), horizontal: t.boolean().optional() });
    setup() {
        this.chart = useChart(() => ({
            type: "bar",
            data: { labels: this.props.labels, datasets: this.props.datasets },
            options: {
                responsive: true, maintainAspectRatio: false,
                indexAxis: this.props.horizontal ? "y" : "x",
                scales: { x: { stacked: !!this.props.horizontal }, y: { stacked: !!this.props.horizontal, beginAtZero: true } },
                plugins: { legend: { display: true }, title: { display: true, text: this.props.title } },
            },
        }));
    }
}

// The monotonically increasing generation also invalidates pending work when
// destroyed or when company changes. Old successes AND errors are discarded.
export class LatestRequest {
    generation = 0;
    next() { return ++this.generation; }
    current(value) { return value === this.generation; }
    invalidate() { this.generation++; }
}

export class AllocationDashboard extends Component {
    static template = "gt_shortage_allocation_rules.Dashboard";
    static components = { AllocationChart };
    props = useProps(standardActionServiceProps);
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.notification = useService("notification");
        this.latest = new LatestRequest();
        this.state = proxy({ loading: true, error: "", data: null, options: null,
            tab: this.props.action.params?.tab || "live", filters: {}, exporting: false, customerQuery: "", searchingCustomers: false,
            tableFilter: "all", query: "", sort: "product", descending: false, group: "", page: 0 });
        this.tabs = [
            { key: "live", label: _t("Shortage Analysis") },
            { key: "customers", label: _t("Customer Allocation") },
            { key: "pending", label: _t("Pending Demand") },
            { key: "history", label: _t("Allocation Performance") },
            { key: "reconciliation", label: _t("Reservation Reconciliation") },
            { key: "exceptions", label: _t("Exceptions") },
        ];
        this.recordFilters = [
            { key: "company_id", source: "companies", label: _t("Company") },
            { key: "warehouse_id", source: "warehouses", label: _t("Warehouse") },
            { key: "product_id", source: "products", label: _t("Product") },
            { key: "category_id", source: "categories", label: _t("Product Category") },
            { key: "policy_id", source: "policies", label: _t("Allocation Policy Revision") },
            { key: "customer_id", source: "customers", label: _t("Customer (customer analysis)") },
            { key: "priority_id", source: "priorities", label: _t("Customer Priority (customer analysis)") },
        ];
        this.chartTitles = { workflow: _t("Allocation Workflow Distribution"), customers: _t("Customer Reservation Coverage — Selected Product"),
            shortage: _t("Shortage Cases by Product"), historical: _t("Proposed vs Approved vs Applied — Selected Product"),
            priority: _t("Affected Customers by Current Priority"), trend: _t("Allocation Activity by Event Date") };
        this.historicalCards = [
            { key: "simulated_batches", label: _t("Simulation Activity — Batches") },
            { key: "approved_batches", label: _t("Approval Activity — Batches") },
            { key: "overridden_batches", label: _t("Approved Batches With Overrides") },
            { key: "override_rate", label: _t("Override Rate %") },
            { key: "rejected_batches", label: _t("Rejection Activity — Batches") },
            { key: "closed_batches", label: _t("Closure Activity — Batches") },
        ];
        onWillStart(() => this.initialize());
        onWillDestroy(() => this.latest.invalidate());
    }
    async initialize() {
        try {
            this.state.options = await this.orm.call("gt.allocation.reporting", "filter_options", []);
            this.state.filters.company_id = this.state.options.company_id;
            await this.refresh();
        } catch {
            this.state.error = _t("Unable to load reporting. Check allocation permissions and native stock access, then refresh.");
            this.state.loading = false;
        }
    }
    async refresh() {
        const generation = this.latest.next();
        this.state.page = 0;
        this.state.loading = true;
        this.state.data = null;
        this.state.error = "";
        try {
            const data = await this.orm.call("gt.allocation.reporting", "dashboard", [JSON.parse(JSON.stringify(this.state.filters))]);
            if (this.latest.current(generation)) {
                this.state.data = data;
                this.state.filters.date_from = data.date_from;
                this.state.filters.date_to = data.date_to;
            }
        } catch {
            if (this.latest.current(generation)) this.state.error = _t("Reporting unavailable. Review your filters, company permissions and source configuration, then refresh.");
        } finally {
            if (this.latest.current(generation)) this.state.loading = false;
        }
    }
    async findCustomers() {
        const company = this.state.filters.company_id;
        this.state.searchingCustomers = true;
        try {
            const options = await this.orm.call("gt.allocation.reporting", "search_customers", [this.state.customerQuery, company]);
            if (company !== this.state.filters.company_id) return;
            const selected = this.state.options.customers.find(row => row.id === this.state.filters.customer_id);
            this.state.options.customers = selected && !options.some(row => row.id === selected.id) ? [selected, ...options] : options;
            this.state.options.customer_limit = false;
        } catch {
            this.notification.add(_t("Enter at least two characters and select an authorized company. Customer search returns at most 50 matches."), { type: "warning" });
        } finally { this.state.searchingCustomers = false; }
    }
    async changeFilter(key, event) {
        const value = event.target.value;
        this.state.filters[key] = key.endsWith("_id") ? (value ? Number(value) : false) : value;
        if (key === "company_id") {
            this.latest.invalidate();
            this.state.data = null;
            this.state.loading = true;
            this.state.filters = { company_id: Number(value) };
            this.state.options = { companies: this.state.options.companies, warehouses: [], products: [], categories: [],
                policies: [], customers: [], priorities: [], company_id: Number(value) };
            const generation = this.latest.next();
            try {
                const options = await this.orm.call("gt.allocation.reporting", "filter_options", [Number(value)]);
                if (!this.latest.current(generation)) return;
                this.state.options = options;
            } catch {
                if (this.latest.current(generation)) {
                    this.state.error = _t("Company scope unavailable. Check active company permissions.");
                    this.state.loading = false;
                }
                return;
            }
        }
        await this.refresh();
    }
    fmt(value) { return value === null || value === undefined ? _t("Not Applicable") : formatFloat(value, { digits: [16, 2] }); }
    metric(value) { return value === null || value === undefined ? _t("Unavailable") : String(value); }
    date(value) { return value ? formatDateTime(deserializeDateTime(value)) : "—"; }
    open(action) { return this.action.doAction(action); }
    selectTab(key) {
        Object.assign(this.state, { tab: key, tableFilter: "all", query: "", page: 0, sort: "product", group: "" });
    }
    tableChange(key, event) { this.state[key] = event.target.value; this.state.page = 0; }
    get tableFilterOptions() {
        const common = [{ key: "all", label: _t("All Records") }];
        const options = {
            live: [["shortage", _t("Shortage Only")], ["blocking", _t("Blocking Exception")]],
            customers: [["unreserved", _t("Unreserved Demand")], ["partial", _t("Partially Reserved")], ["full", _t("Fully Reserved")]],
            pending: [["unreserved", _t("Unreserved Demand")], ["partial", _t("Partially Reserved")], ["full", _t("Fully Reserved")],
                ["overdue", _t("Overdue Scheduled Delivery")], ["priority", _t("Highest Current Priority")], ["awaiting", _t("Awaiting Allocation")],
                ["blocking", _t("Blocking Exception")], ["normal", _t("Normal-stock Release Review")]],
            reconciliation: [["drift", _t("Reservation Drift")], ["review", _t("Requires Review")], ["pending", _t("Pending Fulfillment")], ["closed", _t("Closed")]],
            exceptions: [["unresolved", _t("Unresolved")], ["resolved", _t("Resolved")], ["blocking", _t("Blocking")], ["warning", _t("Warning")], ["information", _t("Information")],
                ["stock", _t("Stock Availability")], ["policy", _t("Policy Configuration")], ["stale", _t("Stale Source")], ["execution", _t("Execution Failure")],
                ["drift", _t("Reservation Drift")], ["backorder", _t("Backorder Attribution")], ["security", _t("Security or Access Error")]],
            history: [["unapplied", _t("Approved but Not Applied")], ["override", _t("Contains Manager Overrides")]],
        };
        return [...common, ...options[this.state.tab].map(([key, label]) => ({ key, label }))];
    }
    get filteredRows() {
        const rows = this.state.data?.[this.state.tab] || [];
        const filter = this.state.tableFilter;
        const highest = Math.min(...rows.map(r => r.priority_sequence ?? Infinity));
        const categories = { stock: /STOCK|AVAILAB|QUANT/, policy: /POLICY|CONFIG|QUOTA|UOM|ROUTE|TRACK/,
            stale: /STALE|FINGERPRINT|SOURCE/, execution: /EXECUTION|RESERVATION_FAILED|APPLY/,
            drift: /DRIFT|DISCREPANCY/, backorder: /BACKORDER|ATTRIBUT/, security: /SECURITY|ACCESS|PERMISSION/ };
        const predicates = {
            shortage: r => r.shortage > 0, blocking: r => r.severity ? r.severity === "blocking" && !r.resolved : !!r.blocking_exceptions || !!r.reason,
            unreserved: r => r.pending > 0, partial: r => r.reserved > 0 && r.pending > 0, full: r => r.outstanding > 0 && r.pending === 0,
            overdue: r => r.overdue, priority: r => r.priority_sequence === highest, awaiting: r => !r.hold, normal: r => r.normal_candidate,
            unresolved: r => !r.resolved, resolved: r => r.resolved, warning: r => r.severity === "warning", information: r => r.severity === "information",
            unapplied: r => r.unapplied_approval, override: r => r.overridden_lines > 0,
        };
        const query = this.state.query.toLocaleLowerCase();
        const selected = rows.filter(r => (filter === "all" || (this.state.tab === "reconciliation" ? r.status_code === filter :
            categories[filter] && this.state.tab === "exceptions" ? categories[filter].test(r.code) : predicates[filter]?.(r))) &&
            (!query || this.columns.some(c => String(r[c.key] ?? "").toLocaleLowerCase().includes(query))));
        const key = this.state.sort;
        return selected.sort((a, b) => {
            // Every numeric quantity is ordered within its product/UoM group.
            if (typeof a[key] === "number" && typeof b[key] === "number") {
                const unitOrder = `${a.product}/${a.uom}`.localeCompare(`${b.product}/${b.uom}`);
                if (unitOrder) return unitOrder;
            }
            const order = typeof a[key] === "number" && typeof b[key] === "number" ? a[key]-b[key] : String(a[key] ?? "").localeCompare(String(b[key] ?? ""));
            return this.state.descending ? -order : order;
        });
    }
    get pageCount() { return Math.max(1, Math.ceil(this.filteredRows.length / 50)); }
    get tableGroups() {
        const groups = new Map();
        const page = Math.min(this.state.page, this.pageCount-1);
        for (const row of this.filteredRows.slice(page*50, (page+1)*50)) {
            const label = this.state.group ? row[this.state.group] || _t("Unspecified") : "";
            if (!groups.has(label)) groups.set(label, []);
            groups.get(label).push(row);
        }
        return [...groups].map(([label, rows]) => ({ label, rows }));
    }
    openRow(row) {
        const model = { live: "gt.allocation.scope", customers: "res.partner", pending: "stock.move", history: "gt.allocation.batch", reconciliation: "gt.allocation.entitlement", exceptions: "gt.allocation.exception" }[this.state.tab];
        return this.open({ type: "ir.actions.act_window", res_model: model, res_id: row.customer_id || row.id, views: [[false, "form"]],
            context: { allowed_company_ids: [this.state.data.company_id] } });
    }
    simulate() {
        return this.open({ type: "ir.actions.act_window", res_model: "gt.allocation.generate.wizard", views: [[false, "form"]], target: "new",
            context: { allowed_company_ids: [this.state.filters.company_id], default_company_id: this.state.filters.company_id, default_warehouse_id: this.state.filters.warehouse_id, default_product_id: this.state.filters.product_id } });
    }
    async exportCsv() {
        this.state.exporting = true;
        try {
            const result = await this.orm.call("gt.allocation.reporting", "export_csv", [this.state.tab, JSON.parse(JSON.stringify(this.state.filters))]);
            const url = URL.createObjectURL(new Blob([result.content], { type: "text/csv;charset=utf-8" }));
            const link = document.createElement("a");
            link.href = url; link.download = result.filename; link.click();
            setTimeout(() => URL.revokeObjectURL(url), 1000);
        } catch {
            this.notification.add(_t("Export unavailable. Narrow the filters or resolve unavailable scopes."), { type: "warning" });
        } finally { this.state.exporting = false; }
    }
    async customerPdf() {
        try {
            const action = await this.orm.call("gt.allocation.reporting", "customer_report_action", [JSON.parse(JSON.stringify(this.state.filters))]);
            await this.open(action);
        } catch { this.notification.add(_t("Select one authorized customer and a supported reporting scope."), { type: "warning" }); }
    }
    get customerLabels() { return this.state.data.customers.slice(0, 12).map(r => `${r.customer} / ${r.product} (${r.uom})`); }
    get customerDatasets() {
        return [
            { label: _t("Current Reservation"), data: this.state.data.customers.slice(0, 12).map(r => r.reserved), backgroundColor: "#2864d7" },
            { label: _t("Pending Unreserved Demand"), data: this.state.data.customers.slice(0, 12).map(r => r.pending), backgroundColor: "#df861f" },
        ];
    }
    get workflowLabels() { return this.state.data.workflow.map(r => r.label); }
    get workflowDatasets() { return [{ label: _t("Batches"), data: this.state.data.workflow.map(r => r.count), backgroundColor: "#2864d7" }]; }
    get shortageLabels() { return this.state.data.live.slice(0, 12).map(r => `${r.product} / ${r.warehouse}`); }
    get shortageDatasets() {
        const rows = this.state.data.live.slice(0, 12);
        if (this.state.data.quantities) return [
            { label: _t("Eligible Unmet Demand"), data: rows.map(r => r.pending), backgroundColor: "#8b96aa" },
            { label: _t("Unreserved Stock"), data: rows.map(r => r.available), backgroundColor: "#238345" },
            { label: _t("Current Shortage"), data: rows.map(r => r.shortage), backgroundColor: "#df861f" },
        ];
        return [{ label: _t("Shortage Cases"), data: rows.map(r => r.shortage > 0 ? 1 : 0), backgroundColor: "#df861f" }];
    }
    get historyLabels() { return this.state.data.historical_groups.map(r => `${r.product} (${r.uom})`); }
    get historyDatasets() { return [
        { label: _t("Proposed"), data: this.state.data.historical_groups.map(r => r.proposed), backgroundColor: "#8b96aa" },
        { label: _t("Approved"), data: this.state.data.historical_groups.map(r => r.approved), backgroundColor: "#2864d7" },
        { label: _t("Successfully Applied"), data: this.state.data.historical_groups.map(r => r.applied), backgroundColor: "#238345" },
    ]; }
    get priorityLabels() { return this.state.data.priority_groups.slice(0, 12).map(r => r.priority); }
    get priorityDatasets() { return [{ label: _t("Commercial Customers"), data: this.state.data.priority_groups.slice(0, 12).map(r => r.customers), backgroundColor: "#2864d7" }, { label: _t("Pending Shortage Cases"), data: this.state.data.priority_groups.slice(0, 12).map(r => r.pending_cases), backgroundColor: "#df861f" }]; }
    get trendLabels() { return this.state.data.trend.map(r => r.date); }
    get trendDatasets() { return [
        { label: _t("Submitted"), data: this.state.data.trend.map(r => r.submitted || 0), backgroundColor: "#8b96aa" },
        { label: _t("Approved"), data: this.state.data.trend.map(r => r.approved || 0), backgroundColor: "#2864d7" },
        { label: _t("Applied"), data: this.state.data.trend.map(r => r.applied || 0), backgroundColor: "#238345" },
        { label: _t("Stale"), data: this.state.data.trend.map(r => r.stale || 0), backgroundColor: "#df861f" },
    ]; }
    get columns() {
        const common = [["company", _t("Company")], ["warehouse", _t("Warehouse")], ["product", _t("Product")], ["uom", _t("UoM")]];
        const fields = {
            live: [["physical", _t("Physical Stock")], ["pool_reservations", _t("All Pool Reservations")], ["available", _t("Unreserved Stock")], ["outstanding", _t("Outstanding Demand")], ["reserved", _t("Demand Reservation")], ["pending", _t("Unmet Demand")], ["shortage", _t("Shortage")], ["coverage", _t("Coverage %")]],
            customers: [["customer", _t("Customer")], ["priority", _t("Current Priority")], ["quota", _t("Current Quota %")], ["outstanding", _t("Outstanding Demand")], ["protected", _t("Protected Coverage")], ["managed", _t("Managed Reservation")], ["reserved", _t("Total Reservation")], ["pending", _t("Pending Demand")], ["coverage", _t("Coverage %")], ["orders", _t("Orders")]],
            pending: [["customer", _t("Customer")], ["order", _t("Sales Order")], ["picking", _t("Delivery")], ["scheduled", _t("Scheduled")], ["overdue", _t("Overdue")], ["outstanding", _t("Outstanding")], ["reserved", _t("Reserved")], ["pending", _t("Pending")], ["hold", _t("Managed Hold")], ["reason", _t("Blocking Reason")]],
            history: [["reference", _t("Allocation")], ["state", _t("State")], ["revision", _t("Policy Revision")], ["proposed", _t("Simulation Activity")], ["approved", _t("Approval Activity")], ["applied", _t("Successful Execution Activity")], ["unapplied_approval", _t("Unapplied Approval")], ["approval_hours", _t("Approval Hours")], ["execution_hours", _t("Execution Hours")]],
            reconciliation: [["reference", _t("Allocation")], ["customer", _t("Customer")], ["applied", _t("Historical Applied")], ["reserved", _t("Current Managed Reservation")], ["delivered", _t("Attributed Delivered")], ["released", _t("Released")], ["remaining", _t("Remaining Authorization")], ["status", _t("Status")], ["reason", _t("Exception Reason")]],
            exceptions: [["code", _t("Code")], ["severity", _t("Severity")], ["description", _t("Description")], ["detected", _t("Detected")], ["resolved", _t("Resolved")], ["advice", _t("Recommended Action")]],
        };
        if (this.state.tab === "live") fields.live.push(["excluded_demand_count", _t("Excluded Demand Cases")],
            ["diagnostic_reason", _t("Demand Exclusion Reasons")], ["excluded_stock", _t("Excluded Physical Stock")],
            ["stock_exclusion_reasons", _t("Stock Exclusion Reasons")], ["reference", _t("Internal Reference")], ["category", _t("Product Category")],
            ["policy", _t("Policy")], ["strategy", _t("Strategy")], ["protected", _t("Protected Coverage")], ["customers", _t("Affected Customers")],
            ["orders", _t("Affected Orders")], ["earliest", _t("Earliest Delivery")], ["blocking_exceptions", _t("Blocking Exceptions")], ["calculated_at", _t("Calculated At")]);
        if (this.state.tab === "customers") fields.customers.push(["earliest", _t("Earliest Delivery")], ["batches", _t("Active Allocations")], ["exceptions", _t("Exceptions")]);
        if (this.state.tab === "pending") fields.pending.push(["priority", _t("Current Priority")], ["allocation_status", _t("Allocation Status")], ["batches", _t("Allocation References")], ["normal_candidate", _t("Full-scope Release Review")]);
        if (this.state.tab === "history") fields.history.push(["policy", _t("Policy")], ["strategy", _t("Strategy")], ["requested_by", _t("Requested By")],
            ["approved_by", _t("Approved By")], ["applied_by", _t("Executed By")], ["simulation_at", _t("Simulation Date")], ["approved_at", _t("Approval Date")],
            ["applied_at", _t("Execution Date")], ["reviewed", _t("Final Reviewed Snapshot")], ["override_difference", _t("Override Difference")], ["overridden_lines", _t("Overridden Lines")],
            ["proposal_coverage", _t("Proposal Coverage %")], ["approval_coverage", _t("Approval Coverage %")]);
        if (this.state.tab === "reconciliation") fields.reconciliation.push(["execution", _t("Execution Reference")], ["order", _t("Sales Order")],
            ["picking", _t("Original Delivery")], ["original_move", _t("Original Move")], ["current_moves", _t("Current Moves / Backorders")], ["approved", _t("Approved Snapshot")], ["cancelled", _t("Cancelled Authorization")]);
        if (this.state.tab === "exceptions") fields.exceptions.push(["reference", _t("Allocation")], ["age_hours", _t("Age in Hours")], ["responsible", _t("Responsible Reviewer")], ["expected", _t("Expected Quantity")], ["actual", _t("Actual Quantity")], ["native_move", _t("Native Stock Move")]);
        return [...common, ...fields[this.state.tab]].map(([key, label]) => ({ key, label }));
    }
    cell(row, key) {
        const value = row[key];
        const selections = { priority: _t("Priority"), quota: _t("Quota"), proportional: _t("Proportional"), draft: _t("Draft"),
            simulated: _t("Simulated"), submitted: _t("Submitted"), approved: _t("Approved"), applied: _t("Applied"),
            stale: _t("Stale"), rejected: _t("Rejected"), cancelled: _t("Cancelled"), closed: _t("Closed"),
            blocking: _t("Blocking"), warning: _t("Warning"), information: _t("Information") };
        if (["state", "strategy", "severity"].includes(key)) return selections[value] || value || "—";
        if (["scheduled", "detected", "simulation_at", "approved_at", "applied_at", "earliest", "calculated_at"].includes(key)) return this.date(value);
        if (typeof value === "number") return this.fmt(value);
        if (typeof value === "boolean") return value ? _t("Yes") : _t("No");
        return value === null ? _t("Not Applicable") : value || "—";
    }
}
registry.category("actions").add("gt_shortage_allocation_dashboard", AllocationDashboard);
