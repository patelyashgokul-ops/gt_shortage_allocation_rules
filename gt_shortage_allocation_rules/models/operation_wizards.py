# Copyright 2026 Golok Technology
import math
from decimal import Decimal

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from psycopg2.errors import SerializationFailure, DeadlockDetected

from .planning import trusted_defaults
from .stock_fence import capability
from .workflow import reason_text


def exact_native_quantity(unit, value):
    """compare(value, round(value)) cannot validate representation: both round."""
    digits = unit.env['decimal.precision'].precision_get('Product Unit')
    tolerance = Decimal(1).scaleb(-digits)*Decimal('0.000001')
    return abs(Decimal(str(value))-Decimal(str(unit.round(value)))) <= tolerance


class CloseWizard(models.TransientModel):
    _name = 'gt.allocation.close.wizard'
    _description = 'Close Reconciled Allocation'

    batch_id = fields.Many2one('gt.allocation.batch', required=True, readonly=True)
    reason = fields.Text()

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        for value in values:
            batch = self.env['gt.allocation.batch'].browse(value.get('batch_id'))
            batch._authorize_workflow(manager=True)
            batch._require_state('applied')
        return super().create(values)

    def write(self, values):
        if 'batch_id' in values:
            raise AccessError(_('The confirmed batch cannot be changed.'))
        return super().write(values)

    def action_confirm(self):
        self.ensure_one()
        self.check_access('write')
        return self.batch_id._close_allocation(self.reason)


class ReleaseWizard(models.TransientModel):
    _name = 'gt.allocation.release.wizard'
    _description = 'Controlled Native Allocation Release'

    batch_id = fields.Many2one('gt.allocation.batch', readonly=True)
    hold_id = fields.Many2one('gt.allocation.hold', readonly=True)
    entitlement_id = fields.Many2one('gt.allocation.entitlement', domain="[('batch_id','=',batch_id)]")
    quantity = fields.Float(default=0)
    retire_missing = fields.Boolean(string='Retire missing authorization without changing native stock')
    reason = fields.Text()

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        for value in values:
            if value.get('hold_id'):
                if value.get('batch_id') or value.get('entitlement_id'):
                    raise ValidationError(_('Choose either a protected demand hold or a batch entitlement.'))
                hold = self.env['gt.allocation.hold'].browse(value['hold_id'])
                hold.check_access('read')
                hold.scope_id._manager()
                continue
            batch = self.env['gt.allocation.batch'].browse(value.get('batch_id'))
            batch._authorize_workflow(manager=True)
            batch._require_state('applied')
        return super().create(values)

    def write(self, values):
        if values.keys() & {'batch_id', 'hold_id'}:
            raise AccessError(_('The release batch cannot be changed.'))
        return super().write(values)

    def action_confirm(self):
        self.ensure_one()
        self.check_access('write')
        if self.hold_id:
            return self._release_protected()
        batch = self.batch_id
        batch._authorize_workflow(manager=True)
        batch._execution_lock()
        batch._require_state('applied')
        grant = self.entitlement_id
        if not grant:
            raise ValidationError(_('Select a verified allocation entitlement to release.'))
        grant.check_access('read')
        if grant.batch_id != batch or grant.company_id != batch.company_id:
            raise AccessError(_('Select an entitlement belonging to this authorized batch.'))
        quantity, reason = self.quantity, reason_text(self.reason)
        if not math.isfinite(quantity) or batch.product_id.uom_id.compare(quantity, 0) <= 0 or batch.product_id.uom_id.compare(quantity, grant.remaining_qty) > 0:
            raise ValidationError(_('Release a finite positive quantity within remaining entitlement.'))
        if not exact_native_quantity(batch.product_id.uom_id, quantity):
            raise ValidationError(_('Release quantity must respect native base UoM precision.'))
        hold = grant.hold_id.sudo()
        hold._assert_identity()
        reserved, authorized = hold._reserved(), hold._authorization()
        with self.env.cr.savepoint(), capability('release', holds=[hold.id], scopes=[hold.scope_id]):
            if self.retire_missing:
                missing = max(0, authorized-reserved)
                if batch.product_id.uom_id.compare(quantity, missing) > 0:
                    raise ValidationError(_('Retire no more than the measured missing authorization after manager reconciliation.'))
                hold._retire(quantity, reason+' Missing authorization retired; no native stock quantity changed.', grant=grant)
                actual = 0
            else:
                if hold.attention and authorized > reserved+1e-8:
                    raise ValidationError(_('Retire the missing authorization before attempting a physical reservation release.'))
                grant.invalidate_recordset(['current_reserved_qty'])
                if batch.product_id.uom_id.compare(quantity, grant.current_reserved_qty) > 0:
                    raise ValidationError(_('Release cannot exceed this entitlement\'s currently attributable native reservation.'))
                moves = hold.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
                moves.with_env(batch.env).check_access('write')
                lines = moves.move_line_ids.sorted('id', reverse=True)
                lines.with_env(batch.env).check_access('write')
                if any(lines.mapped('picked')) or any(moves.mapped('picked')):
                    raise ValidationError(_('Use the native workflow to unpick quantities before elective reservation release.'))
                remaining = quantity
                for line in lines:
                    take = min(remaining, line.quantity_product_uom)
                    if not take:
                        continue
                    amount = batch.product_id.uom_id._compute_quantity(take, line.uom_id, round=False)
                    if not exact_native_quantity(line.uom_id, amount):
                        raise ValidationError(_('This exact release is not representable in the native reservation UoM.'))
                    line.write({'quantity': line.quantity-amount})
                    remaining -= take
                    if batch.product_id.uom_id.is_zero(remaining):
                        break
                actual = reserved-hold._reserved()
                if batch.product_id.uom_id.compare(actual, quantity):
                    raise ValidationError(_('Exact native release verification failed; the complete operation was rolled back.'))
                hold._retire(actual, reason, grant=grant)
            hold._native_consistency()
            hold._reconcile(reason)
            if hold.attention and not self.retire_missing:
                raise ValidationError(_('Release did not resolve native attribution; no change was committed.'))
            batch._event('reservation_release', batch.state, reason,
                old={'authorization': authorized, 'native_reserved': reserved},
                new={'authorization': hold._authorization(), 'native_reserved': hold._reserved(),
                     'actual_native_release': actual, 'retired_authorization': quantity, 'entitlement_id': grant.id})
        if hold.attention:
            return batch._notification(_('Selected missing authorization retired. Native stock was unchanged. Remaining discrepancy still requires manager reconciliation: ')+hold.attention, True)
        return batch._notification('Verified native release completed.' if actual else 'Missing authorization retired. Native stock was unchanged.')

    def _release_protected(self):
        hold = self.hold_id
        hold.check_access('read')
        scope = hold.scope_id
        scope._manager()
        self.env['gt.allocation.stock.fence']._scope(scope)
        self.env.invalidate_all()
        hold = hold.sudo()
        quantity, reason = self.quantity, reason_text(self.reason)
        unit = scope.product_id.uom_id
        if (self.retire_missing or not math.isfinite(quantity) or unit.compare(quantity, 0) <= 0 or
                unit.compare(quantity, hold._protected_remaining()) > 0 or not exact_native_quantity(unit, quantity)):
            raise ValidationError(_('Choose a positive native-precision quantity within protected coverage; resolve drift through reconciliation first.'))
        hold._assert_identity()
        hold._native_consistency()
        if hold.attention or unit.compare(hold._reserved(), hold._authorization()):
            raise ValidationError(_('Reconcile current reservation coverage before releasing its protected portion.'))
        moves = hold.move_ids.filtered(lambda m: m.state not in ('done', 'cancel'))
        moves.with_env(self.env).check_access('write')
        lines = moves.move_line_ids.sorted('id', reverse=True)
        lines.with_env(self.env).check_access('write')
        if any(lines.mapped('picked')) or any(moves.mapped('picked')):
            raise ValidationError(_('Unpick through the native workflow before elective release.'))
        before = hold._reserved()
        with self.env.cr.savepoint(), capability('release', holds=hold.ids, scopes=[scope.sudo()]):
            remaining = quantity
            for line in lines:
                take = min(remaining, line.quantity_product_uom)
                converted = unit._compute_quantity(take, line.uom_id, round=False)
                if not exact_native_quantity(line.uom_id, converted):
                    raise ValidationError(_('Exact release is not representable in reservation UoM.'))
                if take:
                    line.write({'quantity': line.quantity-converted})
                    remaining -= take
                if unit.is_zero(remaining):
                    break
            actual = before-hold._reserved()
            if unit.compare(actual, quantity):
                raise ValidationError(_('Native protected release verification failed; no changes retained.'))
            hold._set({'protected_released': hold.protected_released+actual})
            hold._native_consistency()
            hold._reconcile(reason)
            if hold.attention:
                raise ValidationError(_('Protected release failed reconciliation; no changes retained.'))
            scope._audit('reservation_release', reason, {'native_reserved': before},
                {'native_reserved': hold._reserved(), 'actual_native_release': actual, 'move_id': hold.root_move_id.id})
        return dict(type='ir.actions.client', tag='display_notification', params=dict(
            type='success', title='Protected reservation released', message='Exact native release verified. Released coverage cannot be reused.'))


class NormalWizard(models.TransientModel):
    _name = 'gt.allocation.normal.wizard'
    _description = 'Authorize Normal-stock Reservation'

    scope_id = fields.Many2one('gt.allocation.scope', required=True, readonly=True)
    expected_fingerprint = fields.Char(required=True, readonly=True)
    expected_revision = fields.Integer(readonly=True)
    available = fields.Float(readonly=True)
    unmet = fields.Float(readonly=True)
    protected = fields.Float(readonly=True)
    customer_summary = fields.Text(readonly=True)

    @api.model
    def default_get(self, names):
        return trusted_defaults(self, names)

    @api.model_create_multi
    def create(self, values):
        for value in values:
            if set(value)-{'scope_id'}:
                raise AccessError(_('Normal-stock release quantities and fingerprints are server generated.'))
            scope = self.env['gt.allocation.scope'].browse(value.get('scope_id'))
            scope._manager()
            result = self.env['gt.allocation.engine']._calculate(scope.company_id, scope.warehouse_id, scope.product_id)
            value.update(expected_fingerprint=result['fingerprint'], expected_revision=result['policy'].revision,
                available=float(result['pool']), unmet=float(result['unmet']), protected=float(result['protected']),
                customer_summary='\n'.join(_('%s: additional %s; existing reservation %s') %
                    (self.env['res.partner'].browse(row['partner']).display_name, row['unmet'], row['reserved']) for row in result['rows']))
        return super().create(values)

    def write(self, values):
        raise AccessError(_('Reopen the normal-stock release confirmation to refresh its authoritative quantities.'))

    def action_confirm(self):
        self.ensure_one()
        self.check_access('write')
        scope = self.scope_id
        scope._manager()
        self.env['gt.allocation.stock.fence']._scope(scope)
        self.env.invalidate_all()
        result = self.env['gt.allocation.engine']._collect(scope.company_id, scope.warehouse_id, scope.product_id)
        if (result['fingerprint'] != self.expected_fingerprint or result['policy'].revision != self.expected_revision or
            result['shortage'] > 0 or result['unmet'] <= 0 or result['unmet'] != result['allocated'] or result['exclusions']):
            scope._audit('execution_blocked', 'NORMAL_STOCK_RELEASE_INVALID: scope changed or all eligible unmet demand is not fully coverable.')
            return dict(type='ir.actions.client', tag='display_notification', params=dict(type='warning', sticky=True,
                title='Normal-stock release blocked', message='Revalidate the complete supported demand scope. A shortage requires a new shortage allocation.'))
        approvals = self.env['gt.allocation.batch'].sudo().search([('state', '=', 'approved'),
            ('company_id', '=', scope.company_id.id), ('product_id', '=', scope.product_id.id)])
        if any(set(b.location_scope_snapshot or []).intersection(result['locations']) for b in approvals):
            raise ValidationError(_('NORMAL_STOCK_RELEASE_INVALID: resolve conflicting approved allocations first.'))
        if scope.sudo().hold_ids.filtered('attention'):
            raise ValidationError(_('Resolve blocking managed stock reconciliation exceptions first.'))
        operational = scope.sudo().batch_ids.filtered(lambda b: b.state in ('applied', 'closed'))
        if operational.exception_ids.filtered(lambda e: not e.resolved and e.severity == 'blocking'):
            raise ValidationError(_('Reconcile outstanding blocking batch exceptions before normal-stock release.'))
        try:
            with self.env.cr.savepoint():
                batch = self.env['gt.allocation.batch']._save_simulation(scope.company_id, scope.warehouse_id, scope.product_id, _normal=True)
                for line in batch.line_ids:
                    line.sudo()._review_write({'approved_qty': line.proposed_qty})
                batch._workflow_write(dict(operation_kind='normal', state='approved', managed_scope_id=scope.id,
                    approved_by=self.env.uid, approved_at=fields.Datetime.now(), approval_review_revision=batch.review_revision,
                    approved_allocation_quantity=float(result['allocated'])))
                batch._workflow_write({'approval_fingerprint': batch._approval_digest()})
                batch._event('normal_stock_authorization', 'simulated', _('Manager explicitly authorized full unmet demand after shortage ended.'))
                self.env['gt.allocation.scope']._enroll(batch)
                batch._execute_native()
                batch._event('normal_stock_release', 'approved', _('All eligible unmet demand reserved through verified native stock APIs.'))
        except (SerializationFailure, DeadlockDetected, AccessError):
            raise
        except Exception as exc:
            scope._audit('execution_blocked', 'Normal-stock native reservation failed and rolled back: '+str(exc))
            return dict(type='ir.actions.client', tag='display_notification', params=dict(type='warning', sticky=True,
                title='Normal-stock release rolled back', message='No new reservations were committed. Review native stock and try a fresh confirmation.'))
        return dict(type='ir.actions.act_window', res_model=batch._name, res_id=batch.id, view_mode='form')


class ScopeActions(models.Model):
    _inherit = 'gt.allocation.scope'

    def action_normal_release(self):
        self._manager()
        wizard = self.env['gt.allocation.normal.wizard'].create({'scope_id': self.id})
        return dict(type='ir.actions.act_window', res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')


class BatchActions(models.Model):
    _inherit = 'gt.allocation.batch'

    def action_normal_release(self):
        self._authorize_workflow(manager=True)
        if not self.managed_scope_id:
            raise ValidationError(_('A persistent managed scope is required for normal-stock release.'))
        return self.managed_scope_id.action_normal_release()
