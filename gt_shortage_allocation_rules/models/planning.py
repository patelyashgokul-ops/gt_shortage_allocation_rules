# Copyright 2026 Golok Technology
import math
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

STATES = [(v, v.title()) for v in ('draft', 'simulated', 'submitted', 'approved', 'applied', 'stale', 'rejected', 'cancelled', 'closed')]


class Batch(models.Model):
    _name = 'gt.allocation.batch'
    _description = 'Allocation Planning Batch'
    _order = 'id desc'
    _check_company_auto = True

    name = fields.Char(required=True, default='New', readonly=True, copy=False)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    policy_id = fields.Many2one('gt.allocation.policy', required=True, check_company=True, ondelete='restrict')
    warehouse_id = fields.Many2one(related='policy_id.warehouse_id', store=True)
    product_id = fields.Many2one(related='policy_id.product_id', store=True)
    product_uom_id = fields.Many2one(related='product_id.uom_id', store=True)
    policy_revision_snapshot = fields.Integer(readonly=True)
    strategy_snapshot = fields.Char(readonly=True)
    allocation_timestamp = fields.Datetime(readonly=True)
    physical_stock_snapshot = fields.Float(readonly=True)
    protected_reserved_quantity_snapshot = fields.Float(readonly=True)
    eligible_available_quantity_snapshot = fields.Float(readonly=True)
    outstanding_demand_snapshot = fields.Float(readonly=True)
    eligible_unmet_demand_snapshot = fields.Float(readonly=True)
    shortage_quantity = fields.Float(readonly=True)
    proposed_allocation_quantity = fields.Float(readonly=True)
    approved_allocation_quantity = fields.Float(readonly=True)
    actual_reserved_quantity = fields.Float(readonly=True)
    remaining_demand_quantity = fields.Float(readonly=True)
    requested_by = fields.Many2one('res.users', readonly=True)
    requested_at = fields.Datetime(readonly=True)
    approved_by = fields.Many2one('res.users', readonly=True)
    approved_at = fields.Datetime(readonly=True)
    applied_by = fields.Many2one('res.users', readonly=True)
    applied_at = fields.Datetime(readonly=True)
    override_reason = fields.Text(readonly=True)
    rejection_reason = fields.Text(readonly=True)
    cancellation_reason = fields.Text(readonly=True)
    source_fingerprint = fields.Char(readonly=True)
    line_ids = fields.One2many('gt.allocation.line', 'batch_id', readonly=True)
    event_ids = fields.One2many('gt.allocation.event', 'batch_id', readonly=True)
    state = fields.Selection(STATES, default='draft', required=True, readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access('create')
        for vals in vals_list:
            if set(vals) - {'policy_id', 'company_id'}:
                raise AccessError('Only company and policy may be supplied for a draft batch.')
            company = self.env['res.company'].browse(vals.get('company_id', self.env.company.id))
            if company not in self.env.companies:
                raise AccessError('Company is not allowed.')
            policy = self.env['gt.allocation.policy'].browse(vals.get('policy_id'))
            policy.check_access('read')
            if policy.company_id != company:
                raise ValidationError('Policy and batch companies must match.')
            reference = self.env['ir.sequence'].with_company(company).next_by_code('gt.allocation.batch')
            if not reference:
                raise ValidationError('An allocation batch sequence must be configured for this company.')
            vals.update(name=reference, requested_by=self.env.uid, requested_at=fields.Datetime.now())
        return super().create(vals_list)

    def write(self, vals):
        raise AccessError('Batch updates require server-side workflow actions, deferred to subsequent phases.')

    def unlink(self):
        raise AccessError('Allocation evidence cannot be deleted.')


class Line(models.Model):
    _name = 'gt.allocation.line'
    _description = 'Allocation Demand Snapshot'
    _check_company_auto = True

    batch_id = fields.Many2one('gt.allocation.batch', required=True, ondelete='restrict', check_company=True)
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    sale_order_id = fields.Many2one('sale.order', check_company=True, ondelete='restrict')
    sale_order_line_id = fields.Many2one('sale.order.line', check_company=True, ondelete='restrict')
    picking_id = fields.Many2one('stock.picking', check_company=True, ondelete='restrict')
    stock_move_id = fields.Many2one('stock.move', required=True, check_company=True, ondelete='restrict')
    commercial_partner_id = fields.Many2one('res.partner', check_company=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', check_company=True, ondelete='restrict')
    product_uom_id = fields.Many2one('uom.uom', ondelete='restrict')
    customer_priority_snapshot = fields.Char()
    quota_percentage_snapshot = fields.Float()
    scheduled_date_snapshot = fields.Datetime()
    outstanding_demand_snapshot = fields.Float()
    existing_reservation_snapshot = fields.Float()
    eligible_unmet_demand_snapshot = fields.Float()
    proposed_qty = fields.Float()
    approved_qty = fields.Float()
    actual_reserved_qty = fields.Float()
    remaining_qty = fields.Float()
    allocation_reason = fields.Text()
    exception_reason = fields.Text()
    override_reason = fields.Text()
    state = fields.Selection(STATES, default='draft', required=True)
    _move_unique = models.Constraint('UNIQUE(batch_id, stock_move_id)', 'A move may appear only once per batch.')

    @api.constrains('stock_move_id', 'batch_id', 'sale_order_id', 'sale_order_line_id', 'picking_id', 'commercial_partner_id', 'product_id', 'product_uom_id', 'outstanding_demand_snapshot', 'existing_reservation_snapshot', 'eligible_unmet_demand_snapshot', 'proposed_qty', 'approved_qty', 'actual_reserved_qty', 'remaining_qty')
    def _validate_snapshot(self):
        quantities = ('outstanding_demand_snapshot', 'existing_reservation_snapshot', 'eligible_unmet_demand_snapshot', 'proposed_qty', 'approved_qty', 'actual_reserved_qty', 'remaining_qty')
        for rec in self:
            batch, move = rec.batch_id, rec.stock_move_id
            move.check_access('read')
            if (move.company_id != batch.company_id or move.product_id != batch.product_id or rec.product_id != batch.product_id or rec.product_uom_id != batch.product_uom_id or rec.picking_id != move.picking_id or rec.sale_order_line_id != move.sale_line_id or not move.sale_line_id or rec.sale_order_id != move.sale_line_id.order_id or rec.commercial_partner_id != rec.sale_order_id.partner_id.commercial_partner_id):
                raise ValidationError('Inconsistent allocation demand relationships.')
            wh = batch.warehouse_id
            if move.restrict_partner_id or move.picking_id.owner_id or move.move_line_ids.filtered('owner_id'):
                raise ValidationError('Third-party-owned demand and reservations are not supported.')
            if (move.state not in ('confirmed', 'partially_available', 'assigned', 'waiting') or rec.sale_order_id.state != 'sale' or move.picking_type_id != wh.out_type_id or move.location_id != wh.lot_stock_id or move.location_dest_id.usage != 'customer' or move.procure_method != 'make_to_stock' or move.move_orig_ids or move.move_dest_ids or move.product_id.tracking or not move.product_id.is_storable):
                raise ValidationError('Unsupported demand cannot be included.')
            for name in quantities:
                value = rec[name]
                if not math.isfinite(value) or value < 0 or abs(value - rec.product_uom_id.round(value)) > 1e-8:
                    raise ValidationError('Quantities must be finite, nonnegative and use product base UoM precision.')
            if any(rec[x] > rec.eligible_unmet_demand_snapshot for x in ('proposed_qty', 'approved_qty', 'actual_reserved_qty')):
                raise ValidationError('An allocation cannot exceed eligible unmet demand.')
            for name in ('proposed_qty', 'approved_qty', 'actual_reserved_qty'):
                if sum(batch.line_ids.mapped(name)) > batch.eligible_available_quantity_snapshot:
                    raise ValidationError('Batch allocations cannot exceed its eligible pool.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Only the future trusted simulation service may create demand snapshots.')

    def write(self, vals):
        raise AccessError('Demand snapshots are protected.')

    def unlink(self):
        raise AccessError('Demand snapshots cannot be deleted.')


class Event(models.Model):
    _name = 'gt.allocation.event'
    _description = 'Immutable Allocation Business Event'
    _order = 'id'
    _check_company_auto = True

    batch_id = fields.Many2one('gt.allocation.batch', required=True, ondelete='restrict', check_company=True)
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    event_type = fields.Selection([(x, x.title()) for x in ('simulation', 'submission', 'approval', 'rejection', 'manual_override', 'stale_detection', 'allocation_execution', 'execution_exception', 'cancellation', 'closure')], required=True)
    actor_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    event_timestamp = fields.Datetime(required=True)
    previous_state = fields.Selection(STATES)
    new_state = fields.Selection(STATES)
    reason = fields.Text()
    old_values = fields.Json()
    new_values = fields.Json()

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Audit events can only be generated by trusted business actions.')

    def _record_event(self, batch, event_type, previous_state, new_state, reason=None, old_values=None, new_values=None):
        # Private ORM method: RPC cannot call it; no client-controlled bypass flag.
        batch.ensure_one()
        batch.check_access('write')
        return super(Event, self.sudo()).create({'batch_id': batch.id, 'event_type': event_type, 'actor_id': self.env.uid, 'event_timestamp': fields.Datetime.now(), 'previous_state': previous_state, 'new_state': new_state, 'reason': reason, 'old_values': old_values, 'new_values': new_values})

    def write(self, vals):
        raise AccessError('Audit events are immutable.')

    def unlink(self):
        raise AccessError('Audit events are immutable.')
