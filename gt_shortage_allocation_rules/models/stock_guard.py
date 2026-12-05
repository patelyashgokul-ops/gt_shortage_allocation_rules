# Copyright 2026 Golok Technology
import math

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .stock_fence import capability, permitted, reservation_scope, extra_authorization


def fence_moves(moves):
    moves.env['gt.allocation.stock.fence']._moves(moves)


def managed_actor(env, holds):
    if holds and env.user.has_group('gt_shortage_allocation_rules.group_auditor') and not env.user.has_group('gt_shortage_allocation_rules.group_manager'):
        raise AccessError(env._('Allocation Auditors have read-only access to managed stock operations.'))


def stale_approvals(moves):
    """Native mutation already owns its pool fences; retain historical approval."""
    if not moves:
        return
    batches = moves.env['gt.allocation.batch'].sudo().search([
        ('state', '=', 'approved'), ('source_move_ids', 'in', moves.ids)], order='id', limit=20001)
    if len(batches) > 20000:
        raise ValidationError(moves.env._('Too many affected approvals; resolve historical planning scope first.'))
    for batch in batches:
        batch._mark_stale(moves.env._('Native demand changed after approval. Create and approve a new simulation.'), 'EXECUTION_SOURCE_CHANGED')


class Move(models.Model):
    _inherit = 'stock.move'

    gt_allocation_hold_id = fields.Many2one('gt.allocation.hold', readonly=True, copy=False, ondelete='restrict', check_company=True, index=True,
        groups='gt_shortage_allocation_rules.group_user,gt_shortage_allocation_rules.group_manager,gt_shortage_allocation_rules.group_auditor')
    gt_allocation_protected = fields.Float(compute='_gt_info', string='Protected reservation coverage')
    gt_allocation_authorized = fields.Float(compute='_gt_info', string='Authorized coverage')
    gt_allocation_pending = fields.Float(compute='_gt_info', string='Unallocated demand')
    gt_allocation_reason = fields.Char(compute='_gt_info', string='Allocation control')

    @api.depends('state', 'product_uom_qty', 'quantity', 'move_line_ids.quantity_product_uom',
        'gt_allocation_hold_id.protected_qty', 'gt_allocation_hold_id.protected_consumed',
        'gt_allocation_hold_id.protected_released', 'gt_allocation_hold_id.protected_cancelled',
        'gt_allocation_hold_id.entitlement_ids.applied_qty', 'gt_allocation_hold_id.entitlement_ids.consumed_qty',
        'gt_allocation_hold_id.entitlement_ids.released_qty', 'gt_allocation_hold_id.entitlement_ids.cancelled_qty')
    def _gt_info(self):
        for move in self:
            hold = move.sudo().gt_allocation_hold_id
            if move.state in ('done', 'cancel'):
                # A readable completed parent must not disclose current balances
                # belonging to a separately restricted native backorder.
                move.gt_allocation_protected = move.gt_allocation_authorized = move.gt_allocation_pending = 0
                move.gt_allocation_reason = 'Completed or cancelled managed native move.' if hold else False
                continue
            move.gt_allocation_protected = hold._protected_remaining() if hold else 0
            move.gt_allocation_authorized = hold._authorization() if hold else 0
            move.gt_allocation_pending = max(0, hold._outstanding()-hold._reserved()) if hold else 0
            move.gt_allocation_reason = (hold.attention or (
                'Restore the supported warehouse and product configuration before reserving or delivering.'
                if not hold.scope_id._configuration_ok() else 'Additional reservation and delivery require active allocation coverage.')) if hold else False

    @api.model
    def default_get(self, names):
        return super().default_get([name for name in names if not name.startswith('gt_allocation_')])

    def _gt_enroll_new(self):
        candidates = self.filtered(lambda m: not m.sudo().gt_allocation_hold_id and m.sale_line_id and m.location_dest_id.usage == 'customer')
        prior = self.env['gt.allocation.hold'].sudo().search([
            ('sale_line_id', 'in', candidates.sale_line_id.ids), ('scope_id.state', '=', 'active')], order='id', limit=20001) if candidates else self.env['gt.allocation.hold'].sudo()
        if len(prior) > 20000:
            raise ValidationError(_('Managed sales lineage exceeds the supported bounded operation size.'))
        scopes_by_sale = {hold.sale_line_id.id: hold.scope_id for hold in prior}
        for move in self:
            if move.sudo().gt_allocation_hold_id or not move.sale_line_id or move.location_dest_id.usage != 'customer':
                continue
            previous_scope = scopes_by_sale.get(move.sale_line_id.id)
            if previous_scope and (move.company_id != previous_scope.company_id or move.product_id != previous_scope.product_id or
                    move.location_id != previous_scope.warehouse_id.lot_stock_id or move.picking_type_id != previous_scope.warehouse_id.out_type_id or
                    move.origin_returned_move_id or move.procure_method != 'make_to_stock' or move.move_orig_ids or move.move_dest_ids or
                    move.is_scrap or move.restrict_partner_id or move.picking_id.owner_id):
                raise ValidationError(_('Managed sales demand cannot escape its authorization through another operation, return flag or unsupported procurement route. Use a supported allocation or controlled native resolution.'))
            if (move.procure_method != 'make_to_stock' or
                    move.move_orig_ids or move.move_dest_ids or move.is_scrap or move.restrict_partner_id or move.picking_id.owner_id):
                continue
            scopes = self.env['gt.allocation.scope'].sudo().search([
                ('state', '=', 'active'), ('company_id', '=', move.company_id.id), ('product_id', '=', move.product_id.id),
                ('warehouse_id.out_type_id', '=', move.picking_type_id.id)], limit=1)
            if scopes:
                if move.origin_returned_move_id:
                    raise ValidationError(_('An outgoing customer return flag does not authorize additional managed sales delivery. Genuine customer returns into stock remain supported.'))
                # A new move never acquires a later reservation as baseline.
                self.env['gt.allocation.hold']._enroll(scopes, move, baseline=0)

    def _gt_holds(self):
        return self.sudo().gt_allocation_hold_id

    def _gt_unattributed(self, picking, product, destination):
        return (picking and destination.usage == 'customer' and
                picking.move_ids.sudo().filtered(lambda m: m.product_id == product and m.gt_allocation_hold_id))

    @api.model_create_multi
    def create(self, values):
        values = [dict(value) for value in values]
        lineage = []
        for value in values:
            if any(name.startswith('gt_allocation_') for name in value) and not permitted({'done', 'enroll'}):
                raise AccessError(_('Managed lineage cannot be supplied by an RPC client or import.'))
            lineage.append(value.pop('gt_allocation_hold_id', False))
            if not value.get('sale_line_id') and self._gt_unattributed(
                    self.env['stock.picking'].browse(value.get('picking_id')),
                    self.env['product.product'].browse(value.get('product_id')),
                    self.env['stock.location'].browse(value.get('location_dest_id'))):
                raise ValidationError(_('Managed customer deliveries cannot include unattributed extra product moves. Use confirmed sales demand.'))
        self.env['gt.allocation.stock.fence']._keys([(v.get('company_id') or self.env.company.id, v.get('product_id'), v.get('location_id')) for v in values])
        with self.env.cr.savepoint():
            records = super().create(values)
            for move, hold_id in zip(records, lineage):
                if not move.sale_line_id and self._gt_unattributed(move.picking_id, move.product_id, move.location_dest_id):
                    raise ValidationError(_('Managed customer delivery requires attributable confirmed sales demand.'))
                if hold_id:
                    hold = self.env['gt.allocation.hold'].sudo().browse(hold_id)
                    if (not permitted({'done', 'enroll'}, hold_id) or move.company_id != hold.company_id or
                            move.product_id != hold.product_id or move.sale_line_id != hold.sale_line_id):
                        raise AccessError(_('Backorder lineage must retain its original company, product and sales demand.'))
                    with capability('enroll', holds=[hold_id]):
                        move.sudo().write({'gt_allocation_hold_id': hold_id})
            records._gt_enroll_new()
            return records

    def write(self, values):
        fence_moves(self)
        if values.get('picking_id'):
            picking = self.env['stock.picking'].browse(values['picking_id'])
            for move in self:
                if not move.sale_line_id and self._gt_unattributed(picking, move.product_id, move.location_dest_id):
                    raise ValidationError(_('An unmanaged product move cannot be inserted into its managed customer delivery.'))
        if any(name.startswith('gt_allocation_') for name in values) and not permitted({'enroll', 'done'}):
            raise AccessError(_('Managed stock lineage is server controlled.'))
        holds = self._gt_holds()
        managed_actor(self.env, holds)
        if holds:
            if values.keys() & {'quantity', 'product_uom_qty', 'uom_id', 'state', 'picked'}:
                holds._assert_native_precision()
            if 'state' in values and values['state'] in ('done', 'cancel', 'draft') and not all(
                    permitted({'done', 'cancel'}, hold.id) for hold in holds):
                raise AccessError(_('Use native delivery validation or cancellation; managed stock state cannot be imported.'))
            identities = {'product_id', 'company_id', 'sale_line_id', 'location_id', 'location_dest_id',
                          'uom_id', 'procure_method', 'move_orig_ids', 'move_dest_ids', 'route_ids', 'restrict_partner_id', 'picking_id'}
            if identities.intersection(values) and not all(permitted({'done', 'cancel'}, h.id) for h in holds):
                if any(h._authorization() or h.entitlement_ids or h.protected_qty for h in holds) or any(m.state == 'done' for m in self):
                    raise ValidationError(_('Managed demand identity cannot transfer existing stock authorization. Cancel/reconcile it first.'))
            if 'quantity' in values:
                quantity = values['quantity']
                if not isinstance(quantity, (int, float)) or not math.isfinite(quantity) or quantity < 0:
                    raise ValidationError(_('Enter a finite nonnegative native quantity.'))
                for move in self.filtered(lambda m: m.sudo().gt_allocation_hold_id):
                    hold = move.sudo().gt_allocation_hold_id
                    base = move.uom_id._compute_quantity(quantity, move.product_id.uom_id, round=False)
                    other = hold._reserved()-sum(move.move_line_ids.mapped('quantity_product_uom'))
                    if move.product_id.uom_id.compare(base+other, hold._authorization()+extra_authorization(hold.id)) > 0:
                        raise ValidationError(_('UNAUTHORIZED_DELIVERY: additional applied allocation is required.'))
        if holds and 'product_qty' in values:
            raise AccessError(_('Native computed demand quantities cannot be imported on managed moves.'))
        native_quantity = 'product_uom_qty' in values and not any(permitted({'done', 'cancel'}, h.id) for h in holds)
        reducing = self.filtered(lambda m: m.sudo().gt_allocation_hold_id and native_quantity
                                 and values['product_uom_qty'] < m.product_uom_qty)._gt_holds()
        before_reserved = {h.id: h._reserved() for h in reducing}
        if values.keys() & {'quantity', 'product_uom_qty', 'move_line_ids'} and any(
                h.attention and not permitted({'done', 'cancel', 'release'}, h.id) for h in holds):
            raise ValidationError(_('Resolve allocation reservation drift before changing managed quantities.'))
        if native_quantity and any(m.state == 'done' for m in self if m.sudo().gt_allocation_hold_id):
            raise ValidationError(_('Completed managed delivery evidence is immutable. Use a native return.'))
        kind = 'demand' if reducing else ('prepare' if 'quantity' in values else 'mutation')
        capability_holds = reducing if reducing else holds
        with self.env.cr.savepoint(), capability(kind, holds=capability_holds.ids, scopes=holds.scope_id):
            result = super().write(values)
            self._gt_enroll_new()
            if holds and native_quantity:
                for hold in reducing:
                    excess = max(0, hold._authorization()-hold._outstanding())
                    if excess:
                        hold._retire(excess, 'Native sales/delivery demand quantity reduction.', cancelled=True)
                    missing = min(max(0, hold._authorization()-hold._reserved()),
                                  max(0, before_reserved[hold.id]-hold._reserved()))
                    if missing:
                        hold._retire(missing, 'Authorization retired after native quantity-reduction unreservation.', cancelled=True)
                stale_approvals(self)
                holds._reconcile('Native demand quantity change reconciled.')
            if holds and values.keys() & {'quantity', 'product_uom_qty', 'move_line_ids'} and not all(
                    permitted({'done', 'cancel'}, h.id) for h in holds):
                holds._assert_limit()
                holds._native_consistency()
                for hold in holds:
                    hold._set({'last_native_reserved': hold._reserved()})
            if holds and identities.intersection(values):
                stale_approvals(self)
            return result

    def _action_confirm(self, merge=True, merge_into=False, create_proc=True):
        fence_moves(self)
        self._gt_enroll_new()
        managed = self.filtered(lambda m: m.sudo().gt_allocation_hold_id)
        other = self-managed
        result = self.env['stock.move']
        if managed:
            result |= super(Move, managed)._action_confirm(merge=False, merge_into=False, create_proc=create_proc)
        if other:
            result |= super(Move, other)._action_confirm(merge=merge, merge_into=merge_into, create_proc=create_proc)
        return result

    def _merge_moves(self, merge_into=False):
        if self._gt_holds() or (merge_into and merge_into._gt_holds()):
            raise ValidationError(_('UNSUPPORTED_MOVE_SPLIT: managed move merging requires controlled attribution.'))
        return super()._merge_moves(merge_into=merge_into)

    def _split(self, qty, restrict_partner_id=False):
        hold = self.sudo().gt_allocation_hold_id
        if hold and not permitted({'done'}, hold.id):
            raise ValidationError(_('UNSUPPORTED_MOVE_SPLIT: use native partial delivery and its controlled backorder.'))
        result = super()._split(qty, restrict_partner_id=restrict_partner_id)
        if hold:
            for values in result:
                values['gt_allocation_hold_id'] = hold.id
        return result

    def _update_reserved_quantity(self, need, location_id, lot_id=None, package_id=None, owner_id=None, strict=True):
        fence_moves(self)
        self._gt_enroll_new()
        hold = self.sudo().gt_allocation_hold_id
        if hold:
            hold._assert_identity()
            if hold.attention:
                raise ValidationError(_('Resolve allocation reservation drift before assigning stock.'))
            remaining = max(0, hold._authorization()+extra_authorization(hold.id)-hold._reserved())
            need = min(need, remaining)
            if need <= 0:
                return 0
            with self.env.cr.savepoint(), capability('assignment', holds=[hold.id], scopes=[hold.scope_id]):
                result = super()._update_reserved_quantity(need, location_id, lot_id, package_id, owner_id, strict)
                hold._assert_limit()
                if not permitted({'execute', 'probe'}):
                    hold._native_consistency()
                hold._set({'last_native_reserved': hold._reserved()})
                return result
        return super()._update_reserved_quantity(need, location_id, lot_id, package_id, owner_id, strict)

    def _action_assign(self, force_qty=False):
        fence_moves(self)
        self._gt_enroll_new()
        managed_actor(self.env, self._gt_holds())
        suspended = self.filtered(lambda m: m.sudo().gt_allocation_hold_id and (
            m.sudo().gt_allocation_hold_id.attention or not m.sudo().gt_allocation_hold_id.scope_id._configuration_ok()))
        for hold in suspended._gt_holds().filtered(lambda h: not h.attention):
            hold._set({'attention': 'Managed stock configuration is unsupported. Restore it and ask an Allocation Manager to reconcile.'})
            hold.scope_id._audit('reservation_discrepancy', hold.attention)
        if suspended:
            return super(Move, self-suspended)._action_assign(force_qty=force_qty)
        # The native selector/removal strategy remains responsible for physical
        # stock. The lower quantity API caps managed requests per authorization.
        return super()._action_assign(force_qty=force_qty)

    def _do_unreserve(self):
        holds = self._gt_holds()
        holds._assert_native_precision()
        if any(not permitted({'cancel', 'done', 'demand', 'release'}, h.id) for h in holds):
            raise ValidationError(_('Use Allocation Manager controlled release for elective managed unreservation.'))
        return super()._do_unreserve()

    def _action_cancel(self):
        self.check_access('write')
        fence_moves(self)
        holds = self._gt_holds()
        holds._assert_native_precision()
        with self.env.cr.savepoint(), capability('cancel', holds=holds.ids, scopes=holds.scope_id):
            result = super()._action_cancel()
            for hold in holds:
                unused = max(0, hold._authorization()-hold._outstanding())
                if unused:
                    hold._retire(unused, 'Native sale or delivery cancellation.', cancelled=True)
            stale_approvals(self)
            holds._reconcile('Native cancellation reconciled.')
            return result

    def _action_done(self, cancel_backorder=False):
        self.check_access('write')
        fence_moves(self)
        holds = self._gt_holds()
        managed_actor(self.env, holds)
        holds._assert_limit()
        holds._native_consistency()
        pending = {}
        for move in self.filtered(lambda m: m.sudo().gt_allocation_hold_id):
            if move.state in ('done', 'cancel'):
                continue
            quantity = move.uom_id._compute_quantity(move._get_picked_quantity(), move.product_id.uom_id, round=False) if move.picked else 0
            if quantity > sum(move.move_line_ids.mapped('quantity_product_uom'))+1e-8:
                raise ValidationError(_('UNAUTHORIZED_DELIVERY: actual native reserved quantity is required.'))
            pending[move.id] = quantity
        with self.env.cr.savepoint(), capability('done', holds=holds.ids, scopes=holds.scope_id):
            result = super()._action_done(cancel_backorder=cancel_backorder)
            for move in result.filtered(lambda m: m.sudo().gt_allocation_hold_id):
                actual = sum(move.move_line_ids.mapped('quantity_product_uom'))
                if move.id not in pending or move.product_id.uom_id.compare(actual, pending[move.id]):
                    raise ValidationError(_('Native delivery result differs from the validated authorized quantity.'))
                move.sudo().gt_allocation_hold_id._consume(actual, move)
            for hold in holds:
                excess = max(0, hold._authorization()-hold._outstanding())
                if excess:
                    hold._retire(excess, 'Native backorder remainder cancelled.', cancelled=True)
                hold.scope_id._audit('backorder_transfer', 'Native delivery completed; only unconsumed authorization follows the same move lineage.',
                    new={'hold_id': hold.id, 'moves': hold.move_ids.ids, 'remaining': hold._authorization()})
            stale_approvals(self)
            holds._reconcile('Native partial/full delivery and backorder reconciled.')
            return result

    def unlink(self):
        if self._gt_holds():
            raise ValidationError(_('Managed native move history must be retained. Use native cancellation.'))
        return super().unlink()


class MoveLine(models.Model):
    _inherit = 'stock.move.line'

    def _gt_holds(self):
        return self.move_id.sudo().gt_allocation_hold_id

    @api.model_create_multi
    def create(self, values):
        self.check_access('create')
        for value in values:
            if not value.get('move_id') and value.get('picking_id'):
                picking = self.env['stock.picking'].browse(value['picking_id'])
                if picking.move_ids.sudo().filtered(lambda m: m.gt_allocation_hold_id and m.product_id.id == value.get('product_id')):
                    raise ValidationError(_('Select the existing managed sales move when entering delivery quantities.'))
        moves = self.env['stock.move'].browse([v['move_id'] for v in values if v.get('move_id')])
        fence_moves(moves)
        moves._gt_enroll_new()
        managed_actor(self.env, moves._gt_holds())
        with self.env.cr.savepoint(), capability('quant', holds=moves._gt_holds().ids, scopes=moves._gt_holds().scope_id):
            records = super().create(values)
            records.move_id._gt_enroll_new()
            holds = records._gt_holds()
            managed_actor(self.env, holds)
            if any(line.state in ('done', 'cancel') and not permitted({'done'}, line.move_id.sudo().gt_allocation_hold_id.id)
                   for line in records if line.move_id.sudo().gt_allocation_hold_id):
                raise ValidationError(_('Completed managed deliveries cannot acquire additional move lines.'))
            holds._assert_limit()
            if not permitted({'execute', 'probe', 'assignment'}):
                holds._native_consistency()
            for hold in holds:
                hold._set({'last_native_reserved': hold._reserved()})
            return records

    def write(self, values):
        fence_moves(self.move_id)
        holds = self._gt_holds()
        managed_actor(self.env, holds)
        holds._assert_native_precision()
        if values.get('move_id'):
            destination = self.env['stock.move'].browse(values['move_id']).sudo().gt_allocation_hold_id
            if destination and not permitted({'done', 'enroll'}, destination.id):
                raise AccessError(_('Existing move lines cannot be reassigned into a managed allocation.'))
        if holds:
            if any(line.state == 'done' for line in self if line.move_id.sudo().gt_allocation_hold_id) and values.keys() & {
                    'quantity', 'uom_id', 'product_id', 'location_id', 'location_dest_id', 'owner_id', 'lot_id', 'lot_name',
                    'package_id', 'result_package_id', 'state', 'move_id', 'picking_id', 'quant_id', 'company_id'}:
                raise ValidationError(_('Completed managed move-line evidence is immutable. Use a native return.'))
            if values.keys() & {'move_id', 'product_id', 'company_id', 'state'} and not permitted({'done', 'enroll'}):
                raise AccessError(_('Managed reservation identity cannot be imported or reassigned.'))
            if 'quantity' in values and any(values['quantity'] < line.quantity for line in self) and not all(
                    permitted({'prepare', 'release', 'cancel', 'demand', 'done', 'assignment', 'execute', 'probe'}, h.id) for h in holds):
                raise ValidationError(_('Prepare a native partial quantity on the move, or request manager controlled release.'))
        if holds and 'quantity_product_uom' in values:
            raise AccessError(_('Native computed reservation quantities cannot be imported.'))
        with self.env.cr.savepoint(), capability('quant', holds=holds.ids, scopes=holds.scope_id):
            result = super().write(values)
            self.move_id._gt_enroll_new()
            holds |= self._gt_holds()
            managed_actor(self.env, holds)
            if holds and not all(permitted({'done', 'cancel', 'demand'}, h.id) for h in holds):
                holds._assert_limit()
                if not all(permitted({'release', 'execute', 'probe', 'assignment'}, h.id) for h in holds):
                    holds._native_consistency()
                for hold in holds:
                    hold._set({'last_native_reserved': hold._reserved()})
            return result

    def unlink(self):
        fence_moves(self.move_id)
        holds = self._gt_holds()
        holds._assert_native_precision()
        if any(not permitted({'done', 'cancel', 'release', 'demand', 'prepare'}, h.id) for h in holds):
            raise ValidationError(_('Managed reservation removal requires native cancellation/delivery or manager controlled release.'))
        with capability('quant', holds=holds.ids, scopes=holds.scope_id):
            return super().unlink()

    def _action_done(self):
        holds = self._gt_holds()
        if any(not permitted({'done'}, h.id) for h in holds):
            raise AccessError(_('Use native picking/move validation for managed delivery.'))
        with capability('quant', holds=holds.ids, scopes=holds.scope_id):
            return super()._action_done()


class Quant(models.Model):
    _inherit = 'stock.quant'

    def _gather(self, product_id, location_id, lot_id=None, package_id=None, owner_id=None, strict=False, qty=0):
        records = super()._gather(product_id, location_id, lot_id, package_id, owner_id, strict, qty)
        scope = reservation_scope(product_id.id, location_id.id)
        if scope:
            records = records.filtered(lambda q: q.company_id == scope.company_id and q.location_id in scope.location_ids and
                                       not q.owner_id and not q.package_id and not q.lot_id)
        return records

    def _gt_scopes(self):
        owned = self.filtered(lambda q: not q.owner_id and not q.package_id and not q.lot_id)
        keys = {(q.company_id.id, q.product_id.id, q.location_id.id) for q in owned}
        scopes = self.env['gt.allocation.scope'].sudo().search([('state', '=', 'active'),
            ('company_id', 'in', owned.company_id.ids), ('product_id', 'in', owned.product_id.ids),
            ('location_ids', 'in', owned.location_id.ids)])
        return scopes.filtered(lambda s: any((s.company_id.id, s.product_id.id, loc.id) in keys for loc in s.location_ids))

    def _update_available_quantity(self, product_id, location_id, quantity=False, reserved_quantity=False,
                                   lot_id=None, package_id=None, owner_id=None, in_date=None):
        self.env['gt.allocation.stock.fence']._keys([(location_id.company_id.id, product_id.id, location_id.id)])
        return super()._update_available_quantity(product_id, location_id, quantity, reserved_quantity,
            lot_id, package_id, owner_id, in_date)

    @api.model_create_multi
    def create(self, values):
        keys = []
        for value in values:
            location = self.env['stock.location'].browse(value.get('location_id'))
            keys.append((location.company_id.id, value.get('product_id'), location.id))
            if (value.get('reserved_quantity') and not any(value.get(k) for k in ('owner_id', 'package_id', 'lot_id'))
                    and not permitted({'quant'})):
                scopes = self.env['gt.allocation.scope'].sudo().search([('state', '=', 'active'),
                    ('company_id', '=', location.company_id.id), ('product_id', '=', value.get('product_id')),
                    ('location_ids', 'in', location.ids)], limit=1)
                if scopes:
                    raise AccessError(_('Native move-line reservation is required; managed quant reservations cannot be imported.'))
        self.env['gt.allocation.stock.fence']._keys(keys)
        return super().create(values)

    def write(self, values):
        self.env['gt.allocation.stock.fence']._keys([(q.company_id.id, q.product_id.id, q.location_id.id) for q in self])
        scopes = self._gt_scopes()
        if scopes and 'reserved_quantity' in values and not permitted({'quant'}):
            raise AccessError(_('Managed quant reservations can change only through verified native move-line operations.'))
        if scopes and any(q.reserved_quantity for q in self) and values.keys() & {'product_id', 'location_id', 'company_id', 'owner_id', 'package_id', 'lot_id'}:
            raise ValidationError(_('Resolve managed reservations before changing quant identity.'))
        result = super().write(values)
        if scopes and 'quantity' in values and not permitted({'quant'}):
            for scope in scopes:
                holds = self.env['gt.allocation.hold'].sudo().search([
                    ('scope_id', '=', scope.id), ('move_ids', 'any', [('state', 'not in', ['done', 'cancel'])])], limit=20001)
                if len(holds) > 20000:
                    raise ValidationError(_('Native adjustment requires a narrower managed reconciliation scope.'))
                try:
                    holds._native_consistency()
                except ValidationError as exc:
                    for hold in holds.filtered(lambda h: h.attention != str(exc)):
                        hold._set({'attention': str(exc)})
                    for batch in holds.entitlement_ids.batch_id.filtered(lambda b: b.state == 'applied'):
                        batch._workflow_write({'execution_status': 'attention'})
                        batch_holds = batch.entitlement_ids.hold_id
                        batch._exception('RESERVATION_DRIFT', str(exc),
                            expected=sum(h._authorization() for h in batch_holds), actual=sum(h._reserved() for h in batch_holds),
                            move=batch_holds[:1].root_move_id if len(batch_holds) == 1 else None)
                    scope._audit('reservation_discrepancy', str(exc), new={'native_quant_ids': self.ids})
        return result

    def unlink(self):
        if self._gt_scopes() and any(self.mapped('reserved_quantity')):
            raise ValidationError(_('Reserved managed stock cannot be deleted.'))
        return super().unlink()


class SaleLine(models.Model):
    _inherit = 'sale.order.line'

    def write(self, values):
        fence_moves(self.move_ids)
        held = self.move_ids._gt_holds()
        if held and values.keys() & {'product_id', 'order_id', 'product_uom_id', 'route_ids'} and any(
                h._authorization() or h.entitlement_ids or h.move_ids.filtered(lambda m: m.state == 'done') for h in held):
            raise ValidationError(_('Resolve managed authorization before changing sales demand identity.'))
        with self.env.cr.savepoint():
            if held and 'product_uom_qty' in values:
                for sale in self:
                    if not sale.move_ids._gt_holds() or values['product_uom_qty'] >= sale.product_uom_qty:
                        continue
                    if values['product_uom_qty'] < sale.qty_delivered:
                        raise ValidationError(_('Use a native return before reducing ordered quantity below completed delivery.'))
                    decrease = sale.product_uom_id._compute_quantity(
                        sale.product_uom_qty-values['product_uom_qty'], sale.product_id.uom_id, round=False)
                    for move in sale.move_ids.filtered(lambda m: m.state not in ('done', 'cancel')).sorted('id', reverse=True):
                        base = move.uom_id._compute_quantity(move.product_uom_qty, sale.product_id.uom_id, round=False)
                        amount = min(base, decrease)
                        if not amount:
                            continue
                        move.write({'product_uom_qty': move.product_uom_qty-sale.product_id.uom_id._compute_quantity(amount, move.uom_id, round=False)})
                        if move.uom_id.is_zero(move.product_uom_qty):
                            move._action_cancel()
                        decrease -= amount
                        if sale.product_id.uom_id.is_zero(decrease):
                            break
                    if not sale.product_id.uom_id.is_zero(decrease):
                        raise ValidationError(_('Native remaining demand cannot absorb this reduction safely.'))
            # Native procurement now sees the already reduced open demand; no
            # negative-move merge can destroy managed lineage or grant history.
            result = super().write(values)
            if held and values.keys() & {'product_uom_qty', 'product_id', 'product_uom_id', 'route_ids'}:
                stale_approvals(self.move_ids)
            return result


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    def write(self, values):
        moves = self.order_line.move_ids
        fence_moves(moves)
        holds = moves._gt_holds()
        if holds and values.keys() & {'company_id', 'warehouse_id', 'partner_id', 'partner_shipping_id'} and any(
                h._authorization() or h.entitlement_ids or h.move_ids.filtered(lambda m: m.state == 'done') for h in holds):
            raise ValidationError(_('Resolve managed reservations before changing customer, company or warehouse.'))
        result = super().write(values)
        if holds and values.keys() & {'company_id', 'warehouse_id', 'partner_id', 'partner_shipping_id', 'state'}:
            stale_approvals(moves)
        return result


class Picking(models.Model):
    _inherit = 'stock.picking'

    def action_assign(self):
        result = super().action_assign()
        holds = self.move_ids._gt_holds()
        if holds.filtered('attention'):
            return dict(type='ir.actions.client', tag='display_notification', params=dict(
                title='Allocation reconciliation required', type='warning', sticky=True,
                message='Managed stock was not additionally reserved. Ask an Allocation Manager to resolve reservation drift or restore the supported stock configuration.'))
        if any(h._outstanding() > h._authorization()+1e-8 for h in holds):
            return dict(type='ir.actions.client', tag='display_notification', params=dict(
                title='Allocation authorization limit', type='warning', sticky=True,
                message='Available stock was reserved only within active allocation coverage. Additional demand requires a new approved allocation or manager normal-stock release.'))
        return result

    def write(self, values):
        fence_moves(self.move_ids)
        holds = self.move_ids._gt_holds()
        if holds and values.keys() & {'company_id', 'partner_id', 'picking_type_id', 'location_id', 'location_dest_id', 'owner_id'}:
            if any(h._authorization() or h.entitlement_ids or h.protected_qty for h in holds):
                raise ValidationError(_('Resolve managed reservations before changing delivery identity.'))
        return super().write(values)
