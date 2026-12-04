# Copyright 2026 Golok Technology
import math
from odoo import _, api, fields, models
from odoo.fields import Domain
from odoo.exceptions import AccessError, ValidationError

STATES = [(v, v.title()) for v in ('draft', 'simulated', 'submitted', 'approved', 'applied', 'stale', 'rejected', 'cancelled', 'closed')]


def trusted_defaults(model, names):
    """Immutable evidence uses declared defaults, never RPC/ir.default metadata."""
    return {name: model._fields[name].default(model) for name in names
            if name in model._fields and model._fields[name].default}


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
    product_uom_id = fields.Many2one('uom.uom', readonly=True, ondelete='restrict')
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
    algorithm_version = fields.Char(readonly=True)
    source_snapshot = fields.Json(readonly=True)
    diagnostics_snapshot = fields.Json(readonly=True)
    metrics_snapshot = fields.Json(readonly=True)
    location_scope_snapshot = fields.Json(readonly=True)
    source_move_ids = fields.Many2many('stock.move', 'gt_allocation_source_move_rel', readonly=True)
    source_quant_ids = fields.Many2many('stock.quant', 'gt_allocation_source_quant_rel', readonly=True)
    source_order_ids = fields.Many2many('sale.order', 'gt_allocation_source_order_rel', readonly=True)
    source_partner_ids = fields.Many2many('res.partner', 'gt_allocation_source_partner_rel', readonly=True)
    source_picking_ids = fields.Many2many('stock.picking', 'gt_allocation_source_picking_rel', readonly=True)
    source_sale_line_ids = fields.Many2many('sale.order.line', 'gt_allocation_source_sale_line_rel', readonly=True)
    source_reservation_line_ids = fields.Many2many('stock.move.line', 'gt_allocation_source_reservation_rel', readonly=True)
    source_location_ids = fields.Many2many('stock.location', 'gt_allocation_source_location_rel', readonly=True)

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            # Every original source record must remain readable. Trusted Domain
            # objects use native any! so hidden sources cannot vanish in a join.
            for field in ('source_move_ids', 'source_quant_ids', 'source_order_ids', 'source_partner_ids', 'source_picking_ids', 'source_sale_line_ids', 'source_reservation_line_ids', 'source_location_ids'):
                domain &= Domain(field, 'not any!', ~Domain('id', 'access', 'read'))
            for field in ('picking_id', 'sale_line_id'):
                domain &= Domain('source_move_ids', 'not any!', Domain(field, '!=', False) & ~Domain(field, 'access', 'read'))
        return domain
    line_ids = fields.One2many('gt.allocation.line', 'batch_id', readonly=True)
    event_ids = fields.One2many('gt.allocation.event', 'batch_id', readonly=True)
    state = fields.Selection(STATES, default='draft', required=True, readonly=True)

    @api.model
    def default_get(self, field_names):
        result = trusted_defaults(self, field_names)
        # Scope selectors remain normal user defaults; all evidence is trusted.
        result.update(super().default_get([name for name in field_names if name in ('company_id', 'policy_id')]))
        return result

    @api.model_create_multi
    def create(self, vals_list):
        self.check_access('create')
        for vals in vals_list:
            if set(vals) - {'policy_id', 'company_id'}:
                raise AccessError(_('Only company and policy may be supplied for a draft batch.'))
            company = self.env['res.company'].browse(vals.get('company_id', self.env.company.id))
            if company not in self.env.companies:
                raise AccessError(_('Company is not allowed.'))
            policy = self.env['gt.allocation.policy'].browse(vals.get('policy_id'))
            policy.check_access('read')
            if policy.company_id != company:
                raise ValidationError(_('Policy and batch companies must match.'))
            reference = self.env['ir.sequence'].with_company(company).next_by_code('gt.allocation.batch')
            if not reference:
                raise ValidationError(_('An allocation batch sequence must be configured for this company.'))
            vals.update(name=reference, requested_by=self.env.uid, requested_at=fields.Datetime.now(), product_uom_id=policy.product_id.uom_id.id)
        return super().create(vals_list)

    def write(self, vals):
        raise AccessError(_('Batch updates require controlled server-side workflow actions.'))

    def _workflow_write(self, vals):
        """Private capability: never exposed by RPC or a context flag."""
        return super(Batch, self).write(vals)

    def unlink(self):
        raise AccessError(_('Allocation evidence cannot be deleted.'))

    @api.model
    def _save_simulation(self, company, warehouse, product, _normal=False):
        from ..services.calculation import VERSION, canonical
        engine = self.env['gt.allocation.engine']
        engine._authorize(company)
        self.check_access('create')
        with self.env.cr.savepoint():
            result = engine._calculate(company, warehouse, product)
            if not result['rows'] or (not _normal and result['shortage'] <= 0):
                raise ValidationError(_('Only a nonempty shortage simulation can be saved. No-shortage results remain previews.'))
            if _normal and (result['shortage'] > 0 or result['unmet'] <= 0 or result['allocated'] != result['unmet']):
                raise ValidationError(_('NORMAL_STOCK_RELEASE_INVALID: all eligible unmet demand must be fully coverable.'))
            batch = self.create({'company_id': company.id, 'policy_id': result['policy'].id})
            batch.check_access('write')
            metrics = {k: result[k] for k in ('pool', 'outstanding', 'reserved', 'unmet', 'shortage', 'allocated', 'remaining', 'unused', 'precision_residual', 'fill_rate', 'coverage', 'excluded_physical')}
            metrics.update(customer_count=len(result['customers']), order_count=len({r['order'] for r in result['rows']}),
                           excluded_count=len(result['exclusions']), configuration_exceptions=0)
            metrics.update(affected_customer_count=sum(c['unmet'] > c['grant'] for c in result['customers']),
                affected_order_count=len({r['order'] for r in result['rows'] if r['remaining']}),
                customers=[{k:v for k,v in c.items() if k != 'rows'} for c in result['customers']])
            super(Batch, batch).write(dict(state='simulated', policy_revision_snapshot=result['policy'].revision,
                strategy_snapshot=result['policy'].strategy, allocation_timestamp=fields.Datetime.now(),
                physical_stock_snapshot=float(result['physical']), protected_reserved_quantity_snapshot=float(result['protected']),
                eligible_available_quantity_snapshot=float(result['pool']), outstanding_demand_snapshot=float(result['outstanding']),
                eligible_unmet_demand_snapshot=float(result['unmet']), shortage_quantity=float(result['shortage']),
                proposed_allocation_quantity=float(result['allocated']), remaining_demand_quantity=float(result['remaining']),
                source_fingerprint=result['fingerprint'], algorithm_version=VERSION, source_snapshot=result['source'],
                diagnostics_snapshot={'demand':result['exclusions'], 'stock':result['stock_exclusions']},
                metrics_snapshot=canonical(metrics), location_scope_snapshot=result['locations'],
                source_move_ids=[fields.Command.set([m['id'] for m in result['source']['moves']])],
                source_quant_ids=[fields.Command.set([q[0] for q in result['source']['quants']])],
                source_order_ids=[fields.Command.set(sorted({m['order'] for m in result['source']['moves'] if m['order']}))],
                source_partner_ids=[fields.Command.set(sorted({m[k] for m in result['source']['moves'] for k in ('partner', 'picking_partner', 'order_partner') if m[k]} | set(result['quotas'])))],
                source_picking_ids=[fields.Command.set(sorted({m['picking'] for m in result['source']['moves'] if m['picking']}))],
                source_sale_line_ids=[fields.Command.set(sorted({m['sale'] for m in result['source']['moves'] if m['sale']}))],
                source_reservation_line_ids=[fields.Command.set(sorted({r[0] for r in result['source']['reservation_lines']} | {r[0] for m in result['source']['moves'] for r in m['lines']}))],
                source_location_ids=[fields.Command.set([r[0] for r in result['source']['locations']])]))
            vals = [self.env['gt.allocation.line']._snapshot_values(row, result, batch.id) for row in result['rows']]
            # Narrow elevation for immutable, server-generated lines only. All related
            # records were checked by the completeness gate; clients supply no values.
            super(Line, self.env['gt.allocation.line'].sudo()).create(vals)
            self.env['gt.allocation.event']._record_event(batch, 'simulation', 'draft', 'simulated', reason='Read-only shortage simulation saved.')
            if abs(sum(batch.line_ids.mapped('proposed_qty')) - float(result['allocated'])) > 1e-8:
                raise ValidationError(_('Simulation lines do not reconcile with the batch.'))
            if result['committed_guard'] != engine._committed_versions(company, warehouse, product):
                raise ValidationError(_('Simulation inputs changed while saving; calculate again.'))
            return batch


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
    reviewed_qty = fields.Float(readonly=True)
    approved_qty = fields.Float()
    actual_reserved_qty = fields.Float()
    remaining_qty = fields.Float()
    allocation_reason = fields.Text()
    reason_codes = fields.Json(readonly=True)
    initial_quota_qty = fields.Float(readonly=True)
    redistributed_qty = fields.Float(readonly=True)
    rounding_adjustment_qty = fields.Float(readonly=True)
    exception_reason = fields.Text()
    override_reason = fields.Text()
    state = fields.Selection(STATES, default='draft', required=True)
    _move_unique = models.Constraint('UNIQUE(batch_id, stock_move_id)', 'A move may appear only once per batch.')

    @api.model
    def default_get(self, field_names):
        return trusted_defaults(self, field_names)

    @api.constrains('stock_move_id', 'batch_id', 'sale_order_id', 'sale_order_line_id', 'picking_id', 'commercial_partner_id', 'product_id', 'product_uom_id', 'outstanding_demand_snapshot', 'existing_reservation_snapshot', 'eligible_unmet_demand_snapshot', 'proposed_qty', 'approved_qty', 'actual_reserved_qty', 'remaining_qty')
    def _validate_snapshot(self):
        quantities = ('outstanding_demand_snapshot', 'existing_reservation_snapshot', 'eligible_unmet_demand_snapshot', 'proposed_qty', 'approved_qty', 'actual_reserved_qty', 'remaining_qty')
        for batch in self.batch_id:
            for name in ('proposed_qty', 'approved_qty', 'actual_reserved_qty'):
                if sum(batch.line_ids.mapped(name)) > batch.eligible_available_quantity_snapshot + 1e-8:
                    raise ValidationError(_('Batch allocations cannot exceed its eligible pool.'))
        for rec in self:
            batch, move = rec.batch_id, rec.stock_move_id
            move.check_access('read')
            if (move.company_id != batch.company_id or move.product_id != batch.product_id or rec.product_id != batch.product_id or rec.product_uom_id != batch.product_uom_id or rec.picking_id != move.picking_id or rec.sale_order_line_id != move.sale_line_id or not move.sale_line_id or rec.sale_order_id != move.sale_line_id.order_id or rec.commercial_partner_id != rec.sale_order_id.partner_id.commercial_partner_id):
                raise ValidationError(_('Inconsistent allocation demand relationships.'))
            wh = batch.warehouse_id
            if move.restrict_partner_id or move.picking_id.owner_id or move.move_line_ids.filtered('owner_id'):
                raise ValidationError(_('Third-party-owned demand and reservations are not supported.'))
            if (move.state not in ('confirmed', 'partially_available', 'assigned', 'waiting') or rec.sale_order_id.state != 'sale' or move.picking_type_id != wh.out_type_id or move.location_id != wh.lot_stock_id or move.location_dest_id.usage != 'customer' or move.procure_method != 'make_to_stock' or move.move_orig_ids or move.move_dest_ids or move.product_id.tracking or not move.product_id.is_storable):
                raise ValidationError(_('Unsupported demand cannot be included.'))
            for name in quantities:
                value = rec[name]
                if not math.isfinite(value) or value < 0 or abs(value - rec.product_uom_id.round(value)) > 1e-8:
                    raise ValidationError(_('Quantities must be finite, nonnegative and use product base UoM precision.'))
            if any(rec[x] > rec.eligible_unmet_demand_snapshot for x in ('proposed_qty', 'approved_qty', 'actual_reserved_qty')):
                raise ValidationError(_('An allocation cannot exceed eligible unmet demand.'))

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Only the future trusted simulation service may create demand snapshots.'))

    def write(self, vals):
        raise AccessError(_('Demand snapshots are protected.'))

    def _review_write(self, vals):
        result = super(Line, self).write(vals)
        self.env['gt.allocation.customer'].invalidate_model()
        return result

    def unlink(self):
        raise AccessError(_('Demand snapshots cannot be deleted.'))

    @api.model
    def _snapshot_values(self, row, result, batch_id=False):
        from odoo import _
        strategy = result['policy'].strategy
        codes = ['quota_entitlement' if strategy == 'quota' else strategy + '_allocation']
        if row['reserved']:
            codes.append('demand_already_reserved')
        if row['remaining']:
            codes.append('insufficient_available_stock')
        if row['capacity'] < row['unmet']:
            codes.append('uom_restriction')
        if row['redistributed']:
            codes.append('unused_quota_redistribution')
        if row['rounding']:
            codes.append('rounding_adjustment')
        if not row['unmet']:
            codes.append('no_remaining_demand')
        message = _('%(strategy)s proposed %(quantity)s additional units; protected %(reserved)s; remaining %(remaining)s.',
                    strategy=strategy, quantity=str(row['allocation']), reserved=str(row['reserved']), remaining=str(row['remaining']))
        if strategy == 'quota':
            message += _(' Initial quota: %(initial)s; priority redistribution: %(extra)s.', initial=str(row['initial']), extra=str(row['redistributed']))
        return dict(batch_id=batch_id, stock_move_id=row['move'], sale_order_id=row['order'], sale_order_line_id=row['sale_line'],
            picking_id=row['picking'], commercial_partner_id=row['partner'], product_id=result['policy'].product_id.id,
            product_uom_id=result['policy'].product_id.uom_id.id, customer_priority_snapshot=row['priority_name'],
            quota_percentage_snapshot=result['quotas'].get(row['partner'], 0), scheduled_date_snapshot=row['scheduled'] or False,
            outstanding_demand_snapshot=float(row['outstanding']), existing_reservation_snapshot=float(row['reserved']),
            eligible_unmet_demand_snapshot=float(row['unmet']), proposed_qty=float(row['allocation']), reviewed_qty=float(row['allocation']), remaining_qty=float(row['remaining']),
            allocation_reason=message, reason_codes=codes, initial_quota_qty=float(row['initial']) if strategy == 'quota' else 0,
            redistributed_qty=float(row['redistributed']), rounding_adjustment_qty=float(row['rounding']), state='simulated')


class Event(models.Model):
    _name = 'gt.allocation.event'
    _description = 'Immutable Allocation Business Event'
    _order = 'id'
    _check_company_auto = True

    batch_id = fields.Many2one('gt.allocation.batch', ondelete='restrict', check_company=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True, ondelete='restrict')
    scope_id = fields.Many2one('gt.allocation.scope', readonly=True, check_company=True, ondelete='restrict')
    native_move_ids = fields.Many2many('stock.move', readonly=True, check_company=True)
    execution_reference = fields.Char(readonly=True)
    _origin_required = models.Constraint('CHECK(batch_id IS NOT NULL OR scope_id IS NOT NULL)', 'An audit event requires a batch or managed scope.')
    event_type = fields.Selection([(x, x.title()) for x in ('simulation', 'submission', 'approval', 'rejection', 'manual_override', 'stale_detection', 'allocation_execution', 'execution_exception', 'cancellation', 'closure', 'replacement', 'exception_detection', 'exception_resolution', 'execution_requested', 'execution_blocked', 'entitlement_consumption', 'entitlement_cancellation', 'reservation_release', 'operational_reconciliation', 'backorder_transfer', 'scope_enrollment', 'scope_retirement', 'normal_stock_release', 'normal_stock_authorization', 'reservation_discrepancy', 'partial_delivery_reconciliation')], required=True)
    actor_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    event_timestamp = fields.Datetime(required=True)
    previous_state = fields.Selection(STATES)
    new_state = fields.Selection(STATES)
    reason = fields.Text()
    old_values = fields.Json()
    new_values = fields.Json()
    source_fingerprint = fields.Char(readonly=True)
    review_revision = fields.Integer(readonly=True)
    replacement_batch_id = fields.Many2one('gt.allocation.batch', check_company=True, ondelete='restrict')

    @api.model
    def default_get(self, field_names):
        return trusted_defaults(self, field_names)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Audit events can only be generated by trusted business actions.'))

    def _record_event(self, batch, event_type, previous_state, new_state, reason=None, old_values=None, new_values=None):
        # Private ORM method: RPC cannot call it; no client-controlled bypass flag.
        batch.ensure_one()
        batch.check_access('write')
        return super(Event, self.sudo()).create({'batch_id': batch.id, 'company_id': batch.company_id.id,
            'scope_id': batch.managed_scope_id.id, 'event_type': event_type, 'actor_id': self.env.uid,
            'event_timestamp': fields.Datetime.now(), 'previous_state': previous_state, 'new_state': new_state,
            'reason': reason, 'old_values': old_values, 'new_values': new_values,
            'source_fingerprint': batch.source_fingerprint, 'review_revision': batch.review_revision,
            'execution_reference': batch.execution_reference,
            'native_move_ids': [fields.Command.set((new_values or {}).get('moves') or
                ([(new_values or {})['move_id']] if (new_values or {}).get('move_id') else batch.source_move_ids.ids))],
            'replacement_batch_id': (new_values or {}).get('replacement_batch_id')})

    def _record_scope(self, scope, kind, reason, old=None, new=None):
        scope.ensure_one()
        return super(Event, self.sudo()).create(dict(scope_id=scope.id, company_id=scope.company_id.id,
            event_type=kind, actor_id=self.env.uid, event_timestamp=fields.Datetime.now(), reason=reason,
            old_values=old, new_values=new, native_move_ids=[fields.Command.set(scope.hold_ids.move_ids.ids)]))

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            domain &= Domain('native_move_ids', 'not any!', ~Domain('id', 'access', 'read'))
            domain &= Domain('native_move_ids', 'not any!', Domain('picking_id', '!=', False) & ~Domain('picking_id', 'access', 'read'))
        return domain

    def write(self, vals):
        raise AccessError(_('Audit events are immutable.'))

    def unlink(self):
        raise AccessError(_('Audit events are immutable.'))
