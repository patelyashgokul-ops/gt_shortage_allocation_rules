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
