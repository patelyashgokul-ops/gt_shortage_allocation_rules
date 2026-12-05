# Copyright 2026 Golok Technology
import logging
import uuid

from psycopg2.errors import SerializationFailure, DeadlockDetected
from odoo import _, api, fields, models
from odoo.fields import Domain
from odoo.exceptions import AccessError, ValidationError

from ..services.calculation import canonical, fingerprint
from .stock_fence import capability
from .workflow import reason_text

_logger = logging.getLogger(__name__)


class Batch(models.Model):
    _inherit = 'gt.allocation.batch'

    managed_scope_id = fields.Many2one('gt.allocation.scope', check_company=True, readonly=True, ondelete='restrict')
    operation_kind = fields.Selection([('shortage', 'Shortage Allocation'), ('normal', 'Normal-stock Release')], default='shortage', readonly=True)
    execution_status = fields.Selection([('unavailable', 'Not applied'), ('blocked', 'Execution blocked'),
        ('applied', 'Verified native reservations'), ('attention', 'Reconciliation required'), ('closed', 'Closed')],
        default='unavailable', required=True, readonly=True, copy=False)
    execution_reference = fields.Char(readonly=True, copy=False)
    execution_fingerprint = fields.Char(readonly=True, copy=False)
    execution_evidence = fields.Json(readonly=True, copy=False)
    entitlement_ids = fields.One2many('gt.allocation.entitlement', 'batch_id', readonly=True)
    current_managed_reserved = fields.Float(compute='_operational_quantities')
    delivered_quantity = fields.Float(compute='_operational_quantities')
    released_quantity = fields.Float(compute='_operational_quantities')
    cancelled_entitlement_quantity = fields.Float(compute='_operational_quantities')
    remaining_authorized_quantity = fields.Float(compute='_operational_quantities')
    current_pending_demand = fields.Float(compute='_operational_quantities')
    closure_reason = fields.Text(readonly=True)
    closed_by = fields.Many2one('res.users', readonly=True)
    closed_at = fields.Datetime(readonly=True)
    final_reconciliation = fields.Json(readonly=True)
    _execution_unique = models.Constraint('UNIQUE(execution_reference)', 'Execution identity must be unique.')

    @api.model
    def _access_domain(self, operation):
        domain = super()._access_domain(operation)
        if operation == 'read':
            domain &= Domain('entitlement_ids', 'not any!', ~Domain('hold_id', 'access', 'read'))
        return domain

    def _execution_blocker(self):
        for batch in self:
            batch.execution_blocker = _('Availability and existing reservations will be checked again. The complete batch is applied together; if any reservation fails, none of its new reservations are kept.')

    def _operational_quantities(self):
        for batch in self:
            grants = batch.entitlement_ids
            grants.invalidate_recordset(['current_reserved_qty', 'remaining_qty'])
            batch.current_managed_reserved = sum(grants.mapped('current_reserved_qty'))
            batch.delivered_quantity = sum(grants.mapped('consumed_qty'))
            batch.released_quantity = sum(grants.mapped('released_qty'))
            batch.cancelled_entitlement_quantity = sum(grants.mapped('cancelled_qty'))
            batch.remaining_authorized_quantity = sum(grants.mapped('remaining_qty'))
            batch.current_pending_demand = sum(max(0, h._outstanding()-h._reserved()) for h in grants.sudo().hold_id)

    def _execution_lock(self):
        self.ensure_one()
        fence = self.env['gt.allocation.stock.fence']
        fence._configuration([self.company_id.id])
        # The configuration SHARE lock makes this catalog stable. Updating all
        # product/location keys forces RR retry after any competing stock writer.
        locations = self.env['stock.location'].sudo().search([('id', 'child_of', self.warehouse_id.lot_stock_id.id)])
        fence._keys([(self.company_id.id, self.product_id.id, location.id) for location in locations])
        self.env.flush_all()
        self.env.cr.execute('SELECT id FROM gt_allocation_batch WHERE id=%s FOR UPDATE', [self.id])
        self.env.invalidate_all()

    def _lock_workflow(self):
        result = super()._lock_workflow()
        locations = self.env['stock.location'].sudo().search([('id', 'child_of', self.warehouse_id.lot_stock_id.id)])
        self.env['gt.allocation.stock.fence']._keys([
            (self.company_id.id, self.product_id.id, location.id) for location in locations])
        self.env.invalidate_all()
        return result

    def action_apply(self):
        self._authorize_workflow(manager=True)
        if self.state in ('applied', 'closed'):
            return self._existing_execution()
        self._require_state('approved')
        wizard = self.env['gt.allocation.apply.wizard'].create({'batch_id': self.id})
        return dict(type='ir.actions.act_window', res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')

    def _existing_execution(self):
        if not self.execution_evidence or fingerprint(self.execution_evidence) != self.execution_fingerprint:
            raise ValidationError(_('Execution evidence integrity failed. Manager reconciliation is required.'))
        return self._notification(_('Already applied: %s. Historical verified additional reservation: %s. No additional stock was reserved.') %
                                  (self.execution_reference, self.actual_reserved_quantity))

    def _request_execution(self, expected_revision, expected_fingerprint):
        self._authorize_workflow(manager=True)
        if not self.managed_scope_id:
            self.env['gt.allocation.stock.fence']._configuration([self.company_id.id], exclusive=True)
        self._execution_lock()
        if expected_revision != self.approval_review_revision or expected_fingerprint != self.approval_fingerprint:
            raise ValidationError(_('Approval changed. Reopen the execution confirmation.'))
        if self.state in ('applied', 'closed'):
            return self._existing_execution()
        self._verify_approval()
        try:
            result = self.env['gt.allocation.engine']._collect(self.company_id, self.warehouse_id, self.product_id)
            if result['fingerprint'] != self.source_fingerprint:
                self._mark_stale(_('Stock, demand or policy changed after approval. Create a new simulation.'), 'EXECUTION_SOURCE_CHANGED')
                return self._notification(_('Allocation is stale. No stock was reserved; create and approve a new simulation.'), True)
            # These exceptions describe a completely rolled-back attempt, not
            # active stock rights. Keep them unresolved until a verified retry
            # succeeds; source integrity and all native postconditions still run.
            self._validate_quantities(result, execution_retry=True)
            if self._overlapping_approvals():
                raise ValidationError(_('CONCURRENT_EXECUTION: an outstanding approved batch overlaps this stock scope.'))
        except (SerializationFailure, DeadlockDetected, AccessError):
            raise
        except ValidationError as exc:
            self._mark_stale(str(exc), 'EXECUTION_SOURCE_CHANGED')
            return self._notification(str(exc), True)
        try:
            with self.env.cr.savepoint():
                if not self.managed_scope_id:
                    self.env['gt.allocation.scope']._enroll(self)
                self._execute_native()
        except (SerializationFailure, DeadlockDetected, AccessError):
            raise
        except Exception as exc:
            _logger.exception('Atomic native allocation execution rolled back for batch %s', self.id)
            code = next((code for code in ('RESERVATION_SHORTFALL', 'RESERVATION_EXCEEDED', 'PROTECTED_RESERVATION_CHANGED',
                'ENTITLEMENT_INCONSISTENCY', 'UNAUTHORIZED_RESERVATION') if code in str(exc)), 'NATIVE_RESERVATION_FAILED')
            message = str(exc) if isinstance(exc, ValidationError) else 'Native execution failed. Ask the administrator to inspect the server log.'
            try:
                with self.env.cr.savepoint():
                    self._workflow_write({'execution_status': 'blocked'})
                    self._exception(code, message)
                    self._event('execution_blocked', self.state, message)
            except (SerializationFailure, DeadlockDetected):
                raise
            except Exception:
                _logger.exception('Failed to persist allocation failure evidence for batch %s', self.id)
                message += ' Failure history could not be saved; administrator review is required.'
            return self._notification(_('The complete reservation operation was rolled back. ')+message, True)
        return self._notification(_('Native stock reservations independently verified and applied: ')+self.execution_reference)

    def _execute_native(self):
        """Caller owns the savepoint, product/location fences and batch row."""
        self._verify_approval()
        scope = self.managed_scope_id.sudo()
        holds = self.line_ids.stock_move_id.sudo().gt_allocation_hold_id
        if holds.filtered('attention'):
            raise ValidationError(_('RESERVATION_DRIFT: resolve open managed stock exceptions before execution.'))
        holds._assert_limit()
        holds._native_consistency()
        if any(self.line_ids.mapped('approved_qty')):
            active = self.env['gt.allocation.hold'].sudo().search([
                ('scope_id', '=', scope.id), ('move_ids', 'any', [('state', 'not in', ['done', 'cancel'])])], order='id', limit=20001)
            if len(active) > 20000:
                raise ValidationError(_('ENTITLEMENT_INCONSISTENCY: narrow the active managed scope before execution.'))
            if any(self.product_id.uom_id.compare(h._authorization(), h._reserved()) > 0 for h in active):
                raise ValidationError(_('ENTITLEMENT_INCONSISTENCY: existing unconsumed authorization is not currently reserved. Complete the native operation and Check Availability within its existing coverage, or explicitly retire the unused authorization through manager controlled release before granting additional allocation.'))
        self.line_ids.stock_move_id.check_access('write')
        self.env['stock.move.line'].check_access('create')
        diagnostic = self.env['gt.allocation.native.diagnostic']
        before = diagnostic._snapshot(self)
        extras = {line.stock_move_id.gt_allocation_hold_id.id: line.approved_qty for line in self.line_ids}
        reference = ('NORMAL/' if self.operation_kind == 'normal' else 'ALLOC/')+uuid.uuid4().hex
        self._event('execution_requested', 'approved', _('Manager confirmed exact additional native reservation.'))
        with capability('execute', holds=holds.ids, extra=extras, scopes=[scope]):
            for line in self.line_ids.sorted(lambda l: l.stock_move_id.id):
                if not line.approved_qty:
                    continue
                move = line.stock_move_id.with_company(self.company_id)
                taken = move._update_reserved_quantity(line.approved_qty, move.location_id, strict=False)
                compare = self.product_id.uom_id.compare(taken, line.approved_qty)
                if compare:
                    raise ValidationError(('RESERVATION_SHORTFALL' if compare < 0 else 'RESERVATION_EXCEEDED')+
                                          ': native reservation differs from the approved additional quantity.')
            self.env.flush_all()
            self.env.invalidate_all()
            after = diagnostic._snapshot(self)
            verified = diagnostic._verify_postconditions(self, before, after)
            evidence = canonical(dict(reference=reference, approval=self.approval_fingerprint,
                revision=self.approval_review_revision, before=before, after=after, actual=verified,
                company=self.company_id.id, product=self.product_id.id, scope=scope.id))
            self._workflow_write(dict(execution_reference=reference, execution_evidence=evidence,
                execution_fingerprint=fingerprint(evidence), actual_reserved_quantity=verified['actual_total'],
                applied_by=self.env.uid, applied_at=fields.Datetime.now()))
            actual_groups = {}
            for line in self.line_ids:
                quantity = verified['actual_by_move'][line.stock_move_id.id]
                actual_groups.setdefault(quantity, []).append(line.id)
            for quantity, ids in actual_groups.items():
                self.env['gt.allocation.line'].browse(ids).sudo()._review_write({'actual_reserved_qty': quantity})
            for line in self.line_ids:
                quantity = verified['actual_by_move'][line.stock_move_id.id]
                if quantity:
                    self.env['gt.allocation.entitlement']._grant(self, line, quantity,
                        canonical(dict(move_id=line.stock_move_id.id, before=diagnostic._reserved(before, line.stock_move_id.id),
                            after=diagnostic._reserved(after, line.stock_move_id.id), native_line_ids=line.stock_move_id.move_line_ids.ids)))
        holds._assert_limit()
        holds._native_consistency()
        self._workflow_write({'state': 'applied', 'execution_status': 'applied'})
        for exception in self.exception_ids.filtered(lambda e: not e.resolved and e.code in (
                'NATIVE_RESERVATION_FAILED', 'RESERVATION_SHORTFALL', 'RESERVATION_EXCEEDED',
                'PROTECTED_RESERVATION_CHANGED', 'ENTITLEMENT_INCONSISTENCY', 'UNAUTHORIZED_RESERVATION', 'PHASE4_RELEASE_BLOCKED')):
            exception._resolve('The complete native reservation retry was independently verified successfully.')
        self._event('allocation_execution', 'approved', _('All additional native reservations independently verified.'),
                    new=dict(execution_reference=reference, actual=verified, evidence_fingerprint=self.execution_fingerprint))
        self._notice(_('Native additional reservations verified: %s units. Execution %s.') % (verified['actual_total'], reference))
        self.entitlement_ids.sudo().hold_id._reconcile('Successful native allocation execution baseline.')

    def action_reconcile(self):
        self._authorize_workflow(manager=True)
        self._require_state('applied', 'closed')
        self._execution_lock()
        holds = self.entitlement_ids.sudo().hold_id
        valid = holds._reconcile()
        if valid:
            for exception in self.exception_ids.filtered(lambda e: not e.resolved and e.code in ('RESERVATION_DRIFT', 'ENTITLEMENT_INCONSISTENCY')):
                exception._resolve('Native stock and authorization balances reconcile.')
        else:
            self._exception('RESERVATION_DRIFT', _('Native reservation or delivery attribution differs. Review affected managed demand and retire missing authorization or correct inventory through a native operation.'),
                expected=sum(h._authorization() for h in holds), actual=sum(h._reserved() for h in holds),
                move=holds[:1].root_move_id if len(holds) == 1 else None)
        if self.state == 'applied':
            self._workflow_write({'execution_status': 'applied' if valid else 'attention'})
        return self._notification('Allocation reconciled.' if valid else 'Reconciliation requires manager attention.', not valid)

    def action_view_reservations(self):
        self.check_access('read')
        moves = self.entitlement_ids.hold_id.move_ids if self.entitlement_ids else self.source_move_ids
        moves.check_access('read')
        return dict(type='ir.actions.act_window', res_model='stock.move.line', view_mode='list,form', domain=[('move_id', 'in', moves.ids)])

    def action_view_deliveries(self):
        self.check_access('read')
        moves = self.entitlement_ids.hold_id.move_ids if self.entitlement_ids else self.source_move_ids
        moves.picking_id.check_access('read')
        return dict(type='ir.actions.act_window', res_model='stock.picking', view_mode='list,form', domain=[('id', 'in', moves.picking_id.ids)])

    def action_controlled_release(self):
        self._authorize_workflow(manager=True)
        self._require_state('applied')
        wizard = self.env['gt.allocation.release.wizard'].create({'batch_id': self.id})
        return dict(type='ir.actions.act_window', res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')

    def action_close(self):
        self._authorize_workflow(manager=True)
        self._require_state('applied')
        wizard = self.env['gt.allocation.close.wizard'].create({'batch_id': self.id})
        return dict(type='ir.actions.act_window', res_model=wizard._name, res_id=wizard.id, view_mode='form', target='new')

    def _close_allocation(self, reason):
        self._authorize_workflow(manager=True)
        self._execution_lock()
        self._require_state('applied')
        reason = reason_text(reason)
        holds = self.entitlement_ids.sudo().hold_id
        if not holds._reconcile() or any(self.entitlement_ids.mapped('remaining_qty')):
            self._exception('CLOSURE_RECONCILIATION_FAILED', _('Consume, release or cancel all remaining batch authorization and resolve native discrepancies before closure.'))
            return self._notification(_('Closure blocked: reconcile remaining authorization and stock discrepancies.'), True)
        for exception in self.exception_ids.filtered(lambda e: not e.resolved and e.code in (
                'RESERVATION_DRIFT', 'ENTITLEMENT_INCONSISTENCY', 'CLOSURE_RECONCILIATION_FAILED')):
            exception._resolve('Fresh native reconciliation and zero remaining batch authorization verified before closure.')
        if self.exception_ids.filtered(lambda e: not e.resolved and e.severity == 'blocking'):
            return self._notification(_('Closure blocked: resolve outstanding blocking execution exceptions first.'), True)
        snapshot = canonical([dict(grant=g.id, applied=g.applied_qty, delivered=g.consumed_qty,
            released=g.released_qty, cancelled=g.cancelled_qty, remaining=g.remaining_qty,
            native_reserved=g.current_reserved_qty) for g in self.entitlement_ids])
        self._workflow_write(dict(state='closed', execution_status='closed', closure_reason=reason,
            closed_by=self.env.uid, closed_at=fields.Datetime.now(), final_reconciliation=snapshot))
        self._event('closure', 'applied', reason, new=dict(reconciliation=snapshot))
        return self._notification(_('Allocation closed. Managed demand controls remain active.'))


class WorkflowEnrollment(models.Model):
    _inherit = 'gt.allocation.batch'

    def _approve(self, revision, acknowledge_unused=False):
        result = super()._approve(revision, acknowledge_unused=acknowledge_unused)
        if self.state == 'approved':
            self.env['gt.allocation.scope']._enroll(self)
        return result


class Line(models.Model):
    _inherit = 'gt.allocation.line'

    entitlement_ids = fields.One2many('gt.allocation.entitlement', 'line_id', readonly=True)
    current_managed_reserved = fields.Float(compute='_operational')
    delivered_qty = fields.Float(compute='_operational')
    released_qty = fields.Float(compute='_operational')
    cancelled_qty = fields.Float(compute='_operational')
    outstanding_authorization = fields.Float(compute='_operational')
    pending_demand = fields.Float(compute='_operational')

    def _operational(self):
        for line in self:
            grants = line.entitlement_ids
            grants.invalidate_recordset(['current_reserved_qty', 'remaining_qty'])
            line.current_managed_reserved = sum(grants.mapped('current_reserved_qty'))
            line.delivered_qty = sum(grants.mapped('consumed_qty'))
            line.released_qty = sum(grants.mapped('released_qty'))
            line.cancelled_qty = sum(grants.mapped('cancelled_qty'))
            line.outstanding_authorization = sum(grants.mapped('remaining_qty'))
            hold = line.stock_move_id.sudo().gt_allocation_hold_id
            line.pending_demand = max(0, hold._outstanding()-hold._reserved()) if hold else line.eligible_unmet_demand_snapshot
