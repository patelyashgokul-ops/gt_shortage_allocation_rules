# Copyright 2026 Golok Technology
from odoo import _, api, fields, models
from odoo.exceptions import AccessError
from odoo.fields import Domain
from .planning import STATES


class PerformanceReport(models.Model):
    """One row per batch. Quantity measures deliberately stay in product tables.

    A direct projection has stable identities and cannot multiply native demand.
    ORM access additionally requires full original batch/source visibility.
    """
    _name = 'gt.allocation.performance.report'
    _description = 'Historical Allocation Batch Performance'
    _auto = False
    _rec_name = 'name'
    _order = 'id desc'

    name = fields.Char(readonly=True)
    batch_id = fields.Many2one('gt.allocation.batch', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', readonly=True)
    product_id = fields.Many2one('product.product', readonly=True)
    requested_by = fields.Many2one('res.users', readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    applied_by = fields.Many2one('res.users', readonly=True)
    state = fields.Selection(STATES, readonly=True)
    allocation_timestamp = fields.Datetime(readonly=True)
    approved_at = fields.Datetime(readonly=True)
    applied_at = fields.Datetime(readonly=True)
    strategy_snapshot = fields.Char(readonly=True)
    policy_revision_snapshot = fields.Integer(readonly=True, aggregator=False)
    approval_hours = fields.Float(readonly=True, aggregator='avg')
    execution_hours = fields.Float(readonly=True, aggregator='avg')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            domain &= Domain('product_id', 'access', 'read') & Domain('warehouse_id', 'access', 'read')
            domain &= Domain('batch_id', 'any!', Domain('policy_id', 'access', 'read'))
        return domain

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Performance records are read-only projections of authorized allocation evidence.'))

    def write(self, values):
        raise AccessError(_('Performance records are read-only projections of authorized allocation evidence.'))

    def unlink(self):
        raise AccessError(_('Performance records are read-only projections of authorized allocation evidence.'))

    def init(self):
        self.env.cr.execute('''CREATE OR REPLACE VIEW gt_allocation_performance_report AS
            SELECT id, id AS batch_id, name, company_id, warehouse_id, product_id,
                   requested_by, approved_by, applied_by, state, allocation_timestamp,
                   approved_at, applied_at, strategy_snapshot, policy_revision_snapshot,
                   CASE WHEN approved_at IS NOT NULL AND submitted_at IS NOT NULL
                        THEN EXTRACT(EPOCH FROM (approved_at-submitted_at))/3600 END AS approval_hours,
                   CASE WHEN applied_at IS NOT NULL AND approved_at IS NOT NULL AND execution_reference IS NOT NULL
                        THEN EXTRACT(EPOCH FROM (applied_at-approved_at))/3600 END AS execution_hours
            FROM gt_allocation_batch''')


class LinePerformance(models.Model):
    """Stable line projection. Quantities cannot become mixed-product measures."""
    _name = 'gt.allocation.line.performance'
    _description = 'Historical Customer Allocation Performance'
    _auto = False
    _rec_name = 'name'
    _order = 'id desc'

    name = fields.Char(readonly=True)
    line_id = fields.Many2one('gt.allocation.line', readonly=True)
    batch_id = fields.Many2one('gt.allocation.batch', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    warehouse_id = fields.Many2one('stock.warehouse', readonly=True)
    product_id = fields.Many2one('product.product', readonly=True)
    product_uom_id = fields.Many2one('uom.uom', readonly=True)
    customer_id = fields.Many2one('res.partner', readonly=True)
    priority = fields.Char(readonly=True)
    strategy = fields.Char(readonly=True)
    revision = fields.Integer(readonly=True, aggregator=False)
    requested_by = fields.Many2one('res.users', readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    applied_by = fields.Many2one('res.users', readonly=True)
    simulated_at = fields.Datetime(readonly=True)
    approved_at = fields.Datetime(readonly=True)
    applied_at = fields.Datetime(readonly=True)
    state = fields.Selection(STATES, readonly=True)
    proposed = fields.Float(readonly=True, aggregator=False)
    reviewed = fields.Float(readonly=True, aggregator=False)
    approved = fields.Float(readonly=True, aggregator=False)
    applied = fields.Float(readonly=True, aggregator=False)
    override_difference = fields.Float(readonly=True, aggregator=False)
    overridden = fields.Boolean(readonly=True)
    approval_hours = fields.Float(readonly=True, aggregator='avg')
    execution_hours = fields.Float(readonly=True, aggregator='avg')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            for field in ('line_id', 'batch_id', 'product_id', 'product_uom_id', 'warehouse_id', 'customer_id'):
                domain &= Domain(field, 'access', 'read')
            domain &= Domain('batch_id', 'any!', Domain('policy_id', 'access', 'read'))
        return domain

    create = PerformanceReport.create
    write = PerformanceReport.write
    unlink = PerformanceReport.unlink

    def init(self):
        self.env.cr.execute('''CREATE OR REPLACE VIEW gt_allocation_line_performance AS
            SELECT l.id, l.id AS line_id, b.id AS batch_id, b.name, b.company_id,
                   b.warehouse_id, l.product_id, l.product_uom_id,
                   l.commercial_partner_id AS customer_id, l.customer_priority_snapshot AS priority,
                   b.strategy_snapshot AS strategy, b.policy_revision_snapshot AS revision,
                   b.requested_by, b.approved_by, b.applied_by, b.allocation_timestamp AS simulated_at,
                   b.approved_at, b.applied_at, b.state, l.proposed_qty AS proposed,
                   l.reviewed_qty AS reviewed, l.approved_qty AS approved,
                   CASE WHEN b.execution_reference IS NOT NULL AND b.execution_status IN ('applied','attention','closed')
                        THEN l.actual_reserved_qty ELSE 0 END AS applied,
                   l.reviewed_qty-l.proposed_qty AS override_difference,
                   COALESCE(l.override_reason != '', FALSE) AS overridden,
                   CASE WHEN b.approved_at IS NOT NULL AND b.submitted_at IS NOT NULL
                        THEN EXTRACT(EPOCH FROM (b.approved_at-b.submitted_at))/3600 END AS approval_hours,
                   CASE WHEN b.applied_at IS NOT NULL AND b.approved_at IS NOT NULL AND b.execution_reference IS NOT NULL
                        THEN EXTRACT(EPOCH FROM (b.applied_at-b.approved_at))/3600 END AS execution_hours
            FROM gt_allocation_line l JOIN gt_allocation_batch b ON b.id=l.batch_id''')
