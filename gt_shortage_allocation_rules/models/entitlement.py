# Copyright 2026 Golok Technology
import math

from odoo import _, api, fields, models
from odoo.fields import Domain
from odoo.exceptions import AccessError, ValidationError

from .planning import trusted_defaults
from .stock_fence import install_fences, permitted
from .workflow import reason_text

P = 'gt_shortage_allocation_rules.'


class Scope(models.Model):
    _name = 'gt.allocation.scope'
    _description = 'Persistent Managed Delivery Scope'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, ondelete='restrict')
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, check_company=True, ondelete='restrict')
    policy_id = fields.Many2one('gt.allocation.policy', required=True, check_company=True, ondelete='restrict')
    location_ids = fields.Many2many('stock.location', readonly=True, check_company=True)
    state = fields.Selection([('active', 'Managed'), ('retired', 'Retired')], default='active', required=True)
    quantity_precision = fields.Integer(readonly=True, default=lambda self: self.env['decimal.precision'].precision_get('Product Unit'))
    hold_ids = fields.One2many('gt.allocation.hold', 'scope_id', readonly=True)
    batch_ids = fields.One2many('gt.allocation.batch', 'managed_scope_id', readonly=True)
    retirement_reason = fields.Text(readonly=True)
    retired_by = fields.Many2one('res.users', readonly=True)
    retired_at = fields.Datetime(readonly=True)
    _unique = models.Constraint('UNIQUE(company_id,warehouse_id,product_id)', 'One persistent allocation scope per warehouse and product.')

    def init(self):
        install_fences(self.env)

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Managed scope enrollment requires a trusted manager workflow.'))

    def write(self, values):
        raise AccessError(_('Managed scopes require controlled lifecycle actions.'))

    def unlink(self):
        raise AccessError(_('Managed stock history cannot be deleted.'))

    def _set(self, values):
        return super(Scope, self.sudo()).write(values)

    @api.model
    def _bootstrap(self, policy, system=False):
        """Trusted one-time enrollment at policy activation or module upgrade."""
        if system:
            if not self.env.su:
                raise AccessError(_('System enrollment is restricted to module lifecycle execution.'))
        elif (not self.env.user.active or self.env.user.share or
              not self.env.user.has_group(P+'group_manager') or policy.company_id not in self.env.companies):
            raise AccessError(_('An authorized manager must activate managed stock controls.'))
        if not system:
            policy.check_access('read')
            policy.warehouse_id.check_access('read')
            policy.product_id.check_access('read')
            policy.warehouse_id.out_type_id.check_access('read')
        self.env['gt.allocation.stock.fence']._configuration([policy.company_id.id], exclusive=True)
        scope = self.sudo().search([('company_id', '=', policy.company_id.id), ('warehouse_id', '=', policy.warehouse_id.id),
                                   ('product_id', '=', policy.product_id.id)], limit=1)
        if scope and scope.state == 'active':
            if scope.policy_id != policy:
                scope._set({'policy_id': policy.id})
                scope._audit('operational_reconciliation', 'Current planning revision updated; existing managed baselines and grants retained.',
                             new={'policy_id': policy.id})
            return scope
        locations = self.env['stock.location'].sudo().search([('id', 'child_of', policy.warehouse_id.lot_stock_id.id),
            ('company_id', '=', policy.company_id.id), ('warehouse_id', '=', policy.warehouse_id.id),
            ('usage', '=', 'internal'), ('active', '=', True)])
        values = dict(company_id=policy.company_id.id, warehouse_id=policy.warehouse_id.id,
            product_id=policy.product_id.id, policy_id=policy.id, location_ids=[fields.Command.set(locations.ids)], state='active',
            quantity_precision=self.env['decimal.precision'].precision_get('Product Unit'))
        if scope:
            scope._set(values)
        else:
            scope = super(Scope, self.sudo()).create(values)
        self.env['gt.allocation.stock.fence']._scope(scope)
        moves = self.env['stock.move'].sudo().search([('company_id', '=', policy.company_id.id),
            ('product_id', '=', policy.product_id.id), ('picking_type_id', '=', policy.warehouse_id.out_type_id.id),
            ('location_id', '=', policy.warehouse_id.lot_stock_id.id), ('location_dest_id.usage', '=', 'customer'),
            ('sale_line_id.order_id.state', '=', 'sale'), ('state', 'not in', ['done', 'cancel']),
            ('procure_method', '=', 'make_to_stock'), ('move_orig_ids', '=', False), ('move_dest_ids', '=', False)], limit=20001)
        if len(moves) > 20000:
            raise ValidationError(_('Initial managed enrollment exceeds the 20,000-record supported bound.'))
        if not system and moves:
            visible = moves.with_env(self.env)
            visible.check_access('read')
            visible.picking_id.check_access('read')
            visible.sale_line_id.check_access('read')
            visible.sale_line_id.order_id.check_access('read')
        for move in moves:
            if move.gt_allocation_hold_id or move.restrict_partner_id or move.picking_id.owner_id or move.origin_returned_move_id:
                continue
            if any(line.owner_id or line.package_id or line.result_package_id or line.lot_id or line.location_id not in locations for line in move.move_line_ids):
                continue
            self.env['gt.allocation.hold']._enroll(scope, move, baseline=sum(move.move_line_ids.mapped('quantity_product_uom')))
        scope._audit('scope_enrollment', 'Trusted initial enrollment captured existing native reservation baselines. Future demand receives zero new authorization.',
                     new={'policy_id': policy.id, 'native_moves': moves.ids})
        return scope

    def _manager(self):
        self.ensure_one()
        self.check_access('read')
        if (not self.env.user.active or self.env.user.share or not self.env.user.has_group(P+'group_manager') or
                self.company_id not in self.env.companies or self.company_id not in self.env.user.company_ids):
            raise AccessError(_('An authorized Allocation Manager for this company is required.'))
        self.warehouse_id.check_access('read')
        self.product_id.check_access('read')

    @api.model
    def _enroll(self, batch):
        batch._authorize_workflow(manager=True)
        scope = self.sudo().search([('company_id', '=', batch.company_id.id), ('warehouse_id', '=', batch.warehouse_id.id),
                                   ('product_id', '=', batch.product_id.id)], limit=1)
        if not scope:
            scope = super(Scope, self.sudo()).create(dict(company_id=batch.company_id.id, warehouse_id=batch.warehouse_id.id,
                product_id=batch.product_id.id, policy_id=batch.policy_id.id,
                location_ids=[fields.Command.set(batch.location_scope_snapshot)]))
        elif scope.state == 'retired':
            scope._set({'state': 'active', 'policy_id': batch.policy_id.id,
                        'quantity_precision': self.env['decimal.precision'].precision_get('Product Unit'),
                        'location_ids': [fields.Command.set(batch.location_scope_snapshot)]})
        elif set(scope.location_ids.ids) != set(batch.location_scope_snapshot):
            # A verified manager approval may expand/narrow eligible bins; old
            # demand lineage remains held and no reservation is fabricated.
            scope._set({'location_ids': [fields.Command.set(batch.location_scope_snapshot)], 'policy_id': batch.policy_id.id})
        batch._workflow_write({'managed_scope_id': scope.id})
        for line in batch.line_ids:
            hold = line.stock_move_id.sudo().gt_allocation_hold_id
            if not hold:
                hold = self.env['gt.allocation.hold']._enroll(scope, line.stock_move_id, batch, line.existing_reservation_snapshot)
            elif hold.scope_id != scope:
                raise ValidationError(_('POLICY_SCOPE_CONFLICT: demand already belongs to a different managed stock scope.'))
        return scope

    def _configuration_ok(self):
        self.ensure_one()
        wh, product = self.warehouse_id, self.product_id
        return bool(self.state == 'active' and wh.company_id == self.company_id and wh.delivery_steps == 'ship_only' and
            self.quantity_precision == self.env['decimal.precision'].precision_get('Product Unit') and
            wh.out_type_id.active and wh.out_type_id.company_id == self.company_id and wh.out_type_id.warehouse_id == wh and
            wh.out_type_id.code == 'outgoing' and wh.out_type_id.default_location_dest_id.usage == 'customer' and
            wh.out_type_id.reservation_method == 'manual' and
            wh.out_type_id.default_location_src_id == wh.lot_stock_id and product.active and product.is_storable and not product.tracking and
            product.categ_id.packaging_reserve_method != 'full' and wh.lot_stock_id in self.location_ids and
            all(loc.active and loc.usage == 'internal' and loc.company_id == self.company_id and loc.warehouse_id == wh for loc in self.location_ids) and
            (not product.company_id or product.company_id == self.company_id))

    def _audit(self, kind, reason, old=None, new=None, batch=None):
        self.ensure_one()
        batch = batch or self.batch_ids.sorted('id')[:1]
        if batch:
            # Native warehouse actors do not receive allocation write ACLs.
            # Elevation is bounded to this scope's immutable internal event;
            # env.uid remains the actual originating actor under sudo().
            self.env['gt.allocation.event']._record_event(batch.sudo(), kind, batch.state, batch.state,
                reason, old, dict(new or {}, scope_id=self.id))
        else:
            self.env['gt.allocation.event']._record_scope(self.sudo(), kind, reason, old, new)

    def action_retire(self, reason=None):
        self._manager()
        reason = reason_text(reason)
        self.env['gt.allocation.stock.fence']._configuration([self.company_id.id], exclusive=True)
        self.env['gt.allocation.stock.fence']._scope(self)
        holds = self.sudo().hold_ids
        if holds:
            holds.with_env(self.env).check_access('read')
        if any(h._outstanding() or h._authorization() for h in holds):
            raise ValidationError(_('Resolve all open managed demand and authorization before retiring its scope.'))
        if self.batch_ids.filtered(lambda b: b.state == 'approved'):
            raise ValidationError(_('Resolve outstanding approved batches before retirement.'))
        if self.env['gt.allocation.policy'].sudo().search_count([('company_id', '=', self.company_id.id),
                ('warehouse_id', '=', self.warehouse_id.id), ('product_id', '=', self.product_id.id),
                ('status', '=', 'enabled'), ('active', '=', True)]):
            raise ValidationError(_('Retire enabled planning policy revisions before final operational scope retirement.'))
        self._set(dict(state='retired', retirement_reason=reason, retired_by=self.env.uid, retired_at=fields.Datetime.now()))
        self._audit('scope_retirement', reason)
        return True

    def action_reconcile(self):
        self._manager()
        self.env['gt.allocation.stock.fence']._scope(self)
        holds = self.env['gt.allocation.hold'].sudo().search([('scope_id', '=', self.id)], order='id', limit=20001)
        if len(holds) > 20000:
            raise ValidationError(_('This historical scope exceeds 20,000 managed holds. Reconcile selected allocation batches instead.'))
        if holds:
            holds.with_env(self.env).check_access('read')
        holds._reconcile('Manager reconciliation of persistent managed scope.')
        return True


class Hold(models.Model):
    _name = 'gt.allocation.hold'
    _description = 'Managed Sales Demand Lineage'
    _check_company_auto = True
    _rec_name = 'root_move_id'

    scope_id = fields.Many2one('gt.allocation.scope', required=True, ondelete='restrict', check_company=True, index=True)
    company_id = fields.Many2one(related='scope_id.company_id', store=True)
    product_id = fields.Many2one(related='scope_id.product_id', store=True)
    root_move_id = fields.Many2one('stock.move', required=True, check_company=True, ondelete='restrict')
    sale_line_id = fields.Many2one('sale.order.line', required=True, check_company=True, ondelete='restrict', index=True)
    commercial_partner_id = fields.Many2one('res.partner', required=True, ondelete='restrict')
    move_ids = fields.One2many('stock.move', 'gt_allocation_hold_id', readonly=True)
    entitlement_ids = fields.One2many('gt.allocation.entitlement', 'hold_id', readonly=True)
    protected_qty = fields.Float(readonly=True)
    protected_consumed = fields.Float(readonly=True)
    protected_released = fields.Float(readonly=True)
    protected_cancelled = fields.Float(readonly=True)
    attention = fields.Text(readonly=True)
    last_native_reserved = fields.Float(readonly=True)
    last_native_delivered = fields.Float(readonly=True)
    _root_unique = models.Constraint('UNIQUE(root_move_id)', 'A native move can be enrolled only once.')

    def action_release_protected(self):
        self.ensure_one()
        self.check_access('read')
        self.scope_id._manager()
        wizard = self.env['gt.allocation.release.wizard'].create({'hold_id': self.id})
        return dict(type='ir.actions.act_window', res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            domain &= Domain('move_ids', 'not any!', ~Domain('id', 'access', 'read'))
            domain &= Domain('move_ids', 'not any!', Domain('picking_id', '!=', False) & ~Domain('picking_id', 'access', 'read'))
            domain &= Domain('sale_line_id', 'access', 'read')
            domain &= Domain('commercial_partner_id', 'access', 'read')
        return domain

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Protected baselines are enrolled by trusted stock workflows only.'))

    def write(self, values):
        raise AccessError(_('Managed demand evidence is protected.'))

    def unlink(self):
        raise AccessError(_('Managed demand history cannot be deleted.'))

    def _set(self, values):
        return super(Hold, self.sudo()).write(values)

    @api.model
    def _enroll(self, scope, move, batch=None, baseline=0):
        from .stock_fence import capability
        scope = scope.sudo()
        move = move.sudo()
        if move.gt_allocation_hold_id:
            return move.gt_allocation_hold_id
        if (move.company_id != scope.company_id or move.product_id != scope.product_id or not move.sale_line_id or
                move.sale_line_id.order_id.warehouse_id != scope.warehouse_id):
            raise ValidationError(_('Managed demand company, product and warehouse must agree.'))
        actual = sum(move.move_line_ids.mapped('quantity_product_uom'))
        if scope.product_id.uom_id.compare(actual, baseline):
            raise ValidationError(_('PROTECTED_RESERVATION_CHANGED: baseline must match verified existing reservations.'))
        hold = super(Hold, self.sudo()).create(dict(scope_id=scope.id, root_move_id=move.id,
            sale_line_id=move.sale_line_id.id, commercial_partner_id=move.sale_line_id.order_id.partner_id.commercial_partner_id.id,
            protected_qty=actual, last_native_reserved=actual))
        with capability('enroll', holds=[hold.id]):
            move.write({'gt_allocation_hold_id': hold.id})
        return hold

    def _protected_remaining(self):
        return max(0, self.protected_qty-self.protected_consumed-self.protected_released-self.protected_cancelled)

    def _authorization(self):
        self.ensure_one()
        return self._protected_remaining()+sum(self.entitlement_ids.mapped('remaining_qty'))

    def _assert_native_precision(self):
        current = self.env['decimal.precision'].precision_get('Product Unit')
        if any(scope.quantity_precision != current for scope in self.sudo().scope_id):
            raise ValidationError(_('Restore the original native Product Unit precision before changing managed reservations, demand or delivery quantities.'))

    def _reserved(self):
        self.ensure_one()
        return sum(self.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')).move_line_ids.mapped('quantity_product_uom'))

    def _outstanding(self):
        self.ensure_one()
        return sum(m.uom_id._compute_quantity(m.product_uom_qty, self.product_id.uom_id, round=False)
                   for m in self.move_ids if m.state not in ('done', 'cancel'))

    def _assert_identity(self):
        self.ensure_one()
        scope = self.scope_id
        if not scope._configuration_ok():
            raise ValidationError(_('Restore the supported one-step/manual/untracked managed stock configuration before reserving or delivering.'))
        for move in self.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')):
            order = move.sale_line_id.order_id
            if (move.company_id != self.company_id or move.product_id != self.product_id or move.sale_line_id != self.sale_line_id or
                order.company_id != self.company_id or order.warehouse_id != scope.warehouse_id or order.state != 'sale' or
                order.partner_id.commercial_partner_id != self.commercial_partner_id or move.location_id != scope.warehouse_id.lot_stock_id or
                move.picking_id.company_id != self.company_id or move.picking_id.partner_id.commercial_partner_id != self.commercial_partner_id or
                move.sale_line_id.product_id != self.product_id or
                move.location_dest_id.usage != 'customer' or move.picking_type_id != scope.warehouse_id.out_type_id or
                move.procure_method != 'make_to_stock' or move.move_orig_ids or move.move_dest_ids or move.origin_returned_move_id or
                move.restrict_partner_id or move.picking_id.owner_id or move.is_scrap):
                raise ValidationError(_('Managed demand identity or supported delivery route changed. Resolve it with an Allocation Manager.'))
            self.env['gt.allocation.engine'].sudo()._routes(move.route_ids | move.sale_line_id.route_ids, scope.warehouse_id)
            self.env['gt.allocation.engine'].sudo()._routes(self.product_id.route_ids | self.product_id.categ_id.total_route_ids, scope.warehouse_id)
            for line in move.move_line_ids:
                if (line.product_id != self.product_id or line.company_id != self.company_id or
                    line.picking_id != move.picking_id or
                    line.location_id not in scope.location_ids or line.location_dest_id != move.location_dest_id or
                    line.owner_id or line.package_id or line.result_package_id or line.lot_id or line.lot_name):
                    raise ValidationError(_('Managed stock reservations require eligible company-owned untracked source stock.'))

    def _assert_limit(self):
        for hold in self.sudo():
            hold._assert_identity()
            if hold.attention and not permitted({'release'}, hold.id):
                raise ValidationError(_('Allocation reconciliation required: ')+hold.attention)
            limit = hold._authorization()+extra_authorization(hold.id)
            if hold.product_id.uom_id.compare(hold._reserved(), limit) > 0:
                raise ValidationError(_('UNAUTHORIZED_RESERVATION: additional approved and applied allocation is required.'))
            if hold.product_id.uom_id.compare(hold._reserved(), hold._outstanding()) > 0:
                raise ValidationError(_('Reservations cannot exceed current native demand.'))

    def _native_consistency(self):
        for scope in self.sudo().scope_id:
            quants = self.env['stock.quant'].sudo().search([('company_id', '=', scope.company_id.id),
                ('product_id', '=', scope.product_id.id), ('location_id', 'in', scope.location_ids.ids),
                ('owner_id', '=', False), ('package_id', '=', False), ('lot_id', '=', False)], limit=20001)
            lines = self.env['stock.move.line'].sudo().search([('company_id', '=', scope.company_id.id),
                ('product_id', '=', scope.product_id.id), ('location_id', 'in', scope.location_ids.ids),
                ('state', 'not in', ['done', 'cancel']), ('owner_id', '=', False), ('package_id', '=', False), ('lot_id', '=', False)], limit=20001)
            if len(quants) > 20000 or len(lines) > 20000:
                raise ValidationError(_('Managed reconciliation exceeds its 20,000-record bound.'))
            for location in scope.location_ids:
                physical = sum(quants.filtered(lambda q: q.location_id == location).mapped('quantity'))
                reserved = sum(quants.filtered(lambda q: q.location_id == location).mapped('reserved_quantity'))
                native = sum(lines.filtered(lambda l: l.location_id == location).mapped('quantity_product_uom'))
                if (scope.product_id.uom_id.compare(reserved, physical) > 0 or
                        scope.product_id.uom_id.compare(reserved, native) or reserved < 0):
                    raise ValidationError(_('RESERVATION_DRIFT: native physical stock, quants and reservation lines require manager reconciliation.'))

    def _consume(self, quantity, move):
        self.ensure_one()
        if not permitted({'done'}, self.id):
            raise AccessError(_('Entitlement consumption requires verified native delivery.'))
        if self.product_id.uom_id.compare(quantity, self._authorization()) > 0:
            raise ValidationError(_('UNAUTHORIZED_DELIVERY: additional applied allocation is required.'))
        old = self._authorization()
        protected = min(quantity, self._protected_remaining())
        self._set({'protected_consumed': self.protected_consumed+protected})
        quantity = max(0, quantity-protected)
        for grant in self.entitlement_ids.sorted('id'):
            used = min(quantity, grant.remaining_qty)
            if used:
                grant._set({'consumed_qty': grant.consumed_qty+used})
                quantity = max(0, quantity-used)
        if self.product_id.uom_id.compare(quantity, 0):
            raise ValidationError(_('ENTITLEMENT_INCONSISTENCY: delivery cannot be attributed.'))
        self.scope_id._audit('entitlement_consumption', 'Verified native delivery; protected coverage consumed first, then grants in execution order.',
            {'authorization': old}, {'authorization': self._authorization(), 'move_id': move.id})

    def _retire(self, quantity, reason, cancelled=False, grant=None):
        self.ensure_one()
        old = self._authorization()
        field = 'cancelled_qty' if cancelled else 'released_qty'
        grants = grant if grant else self.entitlement_ids.sorted('id', reverse=True)
        for item in grants:
            amount = min(quantity, item.remaining_qty)
            if amount:
                item._set({field: item[field]+amount})
                quantity = max(0, quantity-amount)
        if not grant and quantity:
            amount = min(quantity, self._protected_remaining())
            target = 'protected_cancelled' if cancelled else 'protected_released'
            self._set({target: self[target]+amount})
            quantity = max(0, quantity-amount)
        if self.product_id.uom_id.compare(quantity, 0):
            raise ValidationError(_('Release/cancellation exceeds remaining authorization.'))
        self.scope_id._audit('entitlement_cancellation' if cancelled else 'reservation_release', reason,
            {'authorization': old}, {'authorization': self._authorization()})

    def _reconcile(self, reason='Manager operational reconciliation'):
        """Never invent stock or repair an unexplained reservation deficit."""
        consistency = {}
        for scope in self.sudo().scope_id:
            try:
                self.sudo().filtered(lambda h: h.scope_id == scope)._native_consistency()
            except ValidationError as exc:
                consistency[scope.id] = str(exc)
        for hold in self.sudo():
            reserved, authorized = hold._reserved(), hold._authorization()
            native_done = sum(line.quantity_product_uom for line in hold.move_ids.filtered(lambda m: m.state == 'done').move_line_ids)
            consumed = hold.protected_consumed+sum(hold.entitlement_ids.mapped('consumed_qty'))
            difference = []
            if not hold.scope_id._configuration_ok():
                difference.append('Restore the supported managed stock configuration before resolving this hold.')
            if hold.product_id.uom_id.compare(native_done, consumed):
                difference.append('Native completed quantity differs from attributed delivery.')
            if hold.product_id.uom_id.compare(reserved, authorized) > 0:
                difference.append('Native reservation exceeds active authorization.')
            new_deficit = (hold.product_id.uom_id.compare(reserved, hold.last_native_reserved) < 0 and
                not permitted({'done', 'release', 'cancel', 'demand', 'prepare'}, hold.id))
            unresolved_deficit = ('Unexplained native reservation reduction' in (hold.attention or '') and
                hold.product_id.uom_id.compare(reserved, authorized) < 0)
            if new_deficit or unresolved_deficit:
                difference.append('Unexplained native reservation reduction; no stock was restored.')
            if len(hold.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))) > 1:
                difference.append('Multiple open moves in one lineage require attribution review.')
            if consistency.get(hold.scope_id.id):
                difference.append(consistency[hold.scope_id.id])
            hold._set(dict(attention=' '.join(difference), last_native_reserved=reserved, last_native_delivered=native_done))
            hold.scope_id._audit('operational_reconciliation', reason,
                new=dict(hold_id=hold.id, reserved=reserved, authorized=authorized, delivered=native_done, exception=hold.attention))
        return not any(self.mapped('attention'))


class Entitlement(models.Model):
    _name = 'gt.allocation.entitlement'
    _description = 'Verified Allocation Reservation Entitlement'
    _check_company_auto = True
    _order = 'id'

    batch_id = fields.Many2one('gt.allocation.batch', required=True, check_company=True, ondelete='restrict')
    line_id = fields.Many2one('gt.allocation.line', required=True, check_company=True, ondelete='restrict')
    hold_id = fields.Many2one('gt.allocation.hold', required=True, check_company=True, ondelete='restrict')
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    product_id = fields.Many2one(related='batch_id.product_id', store=True)
    applied_qty = fields.Float(required=True, readonly=True)
    consumed_qty = fields.Float(readonly=True)
    released_qty = fields.Float(readonly=True)
    cancelled_qty = fields.Float(readonly=True)
    remaining_qty = fields.Float(compute='_balances')
    current_reserved_qty = fields.Float(compute='_balances')
    execution_reference = fields.Char(required=True, readonly=True)
    applied_at = fields.Datetime(required=True, readonly=True)
    applied_by = fields.Many2one('res.users', required=True, readonly=True)
    evidence = fields.Json(required=True, readonly=True)
    _unique = models.Constraint('UNIQUE(batch_id,line_id)', 'An approved line may be executed only once.')
    _balance = models.Constraint('CHECK(applied_qty >= 0 AND consumed_qty >= 0 AND released_qty >= 0 AND cancelled_qty >= 0 '
        'AND consumed_qty+released_qty+cancelled_qty <= applied_qty+0.00000001)', 'Entitlement conservation failed.')

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        raise AccessError(_('Only verified native execution creates entitlements.'))

    def write(self, values):
        raise AccessError(_('Entitlements require trusted native lifecycle reconciliation.'))

    def unlink(self):
        raise AccessError(_('Execution history cannot be deleted.'))

    def _set(self, values):
        if set(values)-{'consumed_qty', 'released_qty', 'cancelled_qty'}:
            raise AccessError(_('Historical applied quantities and execution evidence are immutable.'))
        for record in self:
            for name, value in values.items():
                if not math.isfinite(value) or value < record[name]:
                    raise ValidationError(_('Entitlement consumption, release and cancellation are monotonic.'))
        result = super(Entitlement, self.sudo()).write(values)
        self.invalidate_recordset(['remaining_qty', 'current_reserved_qty'])
        return result

    @api.model
    def _grant(self, batch, line, quantity, evidence):
        batch._authorize_workflow(manager=True)
        hold = line.stock_move_id.sudo().gt_allocation_hold_id
        if (not hold or hold.company_id != batch.company_id or hold.product_id != batch.product_id or
                hold.scope_id != batch.managed_scope_id or line.batch_id != batch):
            raise ValidationError(_('Entitlement company, scope, product, batch and native demand must agree.'))
        return super(Entitlement, self.sudo()).create(dict(batch_id=batch.id, line_id=line.id, hold_id=hold.id,
            applied_qty=quantity, consumed_qty=0, released_qty=0, cancelled_qty=0,
            execution_reference=batch.execution_reference, applied_by=self.env.uid, applied_at=fields.Datetime.now(), evidence=evidence))

    @api.depends('applied_qty', 'consumed_qty', 'released_qty', 'cancelled_qty')
    def _balances(self):
        for grant in self:
            grant.remaining_qty = max(0, grant.applied_qty-grant.consumed_qty-grant.released_qty-grant.cancelled_qty)
            hold = grant.hold_id.sudo()
            available = max(0, hold._reserved()-hold._protected_remaining())
            for previous in hold.entitlement_ids.sorted('id'):
                remaining = max(0, previous.applied_qty-previous.consumed_qty-previous.released_qty-previous.cancelled_qty)
                own = min(remaining, available)
                if previous.id == grant.id:
                    grant.current_reserved_qty = own
                    break
                available -= own
            else:
                grant.current_reserved_qty = 0


# Imported last to keep the capability's implementation independent of models.
from .stock_fence import extra_authorization
