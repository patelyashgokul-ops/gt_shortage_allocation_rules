import { expect, test } from "@odoo/hoot";
import { LatestRequest } from "@gt_shortage_allocation_rules/dashboard";

test("newer filter response invalidates older success and error", () => {
    const requests = new LatestRequest();
    const first = requests.next();
    const second = requests.next();
    expect(requests.current(first)).toBe(false);
    expect(requests.current(second)).toBe(true);
    requests.invalidate();
    expect(requests.current(second)).toBe(false);
});
