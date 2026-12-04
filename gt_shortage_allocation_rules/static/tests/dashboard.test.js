import { expect, test } from "@odoo/hoot";
import { AllocationDashboard, LatestRequest } from "@gt_shortage_allocation_rules/dashboard";

test("newer filter response invalidates older success and error", () => {
    const requests = new LatestRequest();
    const first = requests.next();
    const second = requests.next();
    expect(requests.current(first)).toBe(false);
    expect(requests.current(second)).toBe(true);
    requests.invalidate();
    expect(requests.current(second)).toBe(false);
});

test("late RPC success cannot overwrite a newer filter result", async () => {
    const first = Promise.withResolvers();
    const second = Promise.withResolvers();
    const replies = [first, second];
    const dashboard = { latest: new LatestRequest(), state: { filters: {} }, orm: { call: () => replies.shift().promise } };
    const oldRequest = AllocationDashboard.prototype.refresh.call(dashboard);
    dashboard.state.filters = { product_id: 51 };
    const newRequest = AllocationDashboard.prototype.refresh.call(dashboard);
    second.resolve({ company_id: 2, quantities: { reserved: 70 } });
    await newRequest;
    first.resolve({ company_id: 1, quantities: { reserved: 100 } });
    await oldRequest;
    expect(dashboard.state.data.company_id).toBe(2);
    expect(dashboard.state.data.quantities.reserved).toBe(70);
    expect(dashboard.state.loading).toBe(false);
});

test("late RPC error cannot hide a newer successful refresh", async () => {
    const first = Promise.withResolvers();
    const second = Promise.withResolvers();
    const replies = [first, second];
    const dashboard = { latest: new LatestRequest(), state: { filters: {} }, orm: { call: () => replies.shift().promise } };
    const oldRequest = AllocationDashboard.prototype.refresh.call(dashboard);
    const newRequest = AllocationDashboard.prototype.refresh.call(dashboard);
    second.resolve({ company_id: 2 });
    await newRequest;
    first.reject(new Error("obsolete request"));
    await oldRequest;
    expect(dashboard.state.data.company_id).toBe(2);
    expect(dashboard.state.error).toBe("");
});
