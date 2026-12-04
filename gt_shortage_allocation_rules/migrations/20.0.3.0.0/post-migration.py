# Copyright 2026 Golok Technology
def migrate(cr, version):
    # Phase 2 could persist simulations only. Preserve every original snapshot.
    cr.execute('''UPDATE gt_allocation_line l SET reviewed_qty=l.proposed_qty
        FROM gt_allocation_batch b WHERE l.batch_id=b.id AND b.state='simulated'
        AND COALESCE(b.review_revision,0)=0''')
