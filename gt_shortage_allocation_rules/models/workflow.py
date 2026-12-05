# Copyright 2026 Golok Technology
from decimal import Decimal
import logging
from psycopg2.errors import SerializationFailure, DeadlockDetected
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from ..services.calculation import fingerprint
from .planning import trusted_defaults

from odoo.tools.translate import LazyTranslate

_lt = LazyTranslate(__name__, default_lang='en_US')

PREFIX = 'gt_shortage_allocation_rules.'
REVIEW_ACTIVITY = PREFIX + 'activity_review'


def reason_text(value):
    value = (value or '').strip()
    if len(value) < 10 or len(set(value.lower())) < 4:
        raise ValidationError(_lt('Enter a meaningful reason of at least ten characters.'))
    if len(value) > 4000:
        raise ValidationError(_lt('Keep the reason within 4,000 characters.'))
    return value


class Company(models.Model):
    _inherit = 'res.company'

    allocation_reviewer_id = fields.Many2one('res.users', string='Allocation review manager', groups=PREFIX + 'group_manager')

    @api.constrains('allocation_reviewer_id')
    def _check_reviewer(self):
        for company in self:
            user = company.allocation_reviewer_id
            if user and (not user.active or user.share or company not in user.company_ids or not user.has_group(PREFIX + 'group_manager')):
                raise ValidationError(_('Choose an active internal Allocation Manager with access to this company.'))


class Workflow(models.Model):
    _name = 'gt.allocation.batch'
    _inherit = ['gt.allocation.batch', 'mail.thread', 'mail.activity.mixin']

    submitted_by = fields.Many2one('res.users', readonly=True)
    submitted_at = fields.Datetime(readonly=True)
    rejected_by = fields.Many2one('res.users', readonly=True)
    rejected_at = fields.Datetime(readonly=True)
    cancelled_by = fields.Many2one('res.users', readonly=True)
    cancelled_at = fields.Datetime(readonly=True)
    cancelled_from = fields.Char(readonly=True)
    stale_at = fields.Datetime(readonly=True)
    stale_by = fields.Many2one('res.users', readonly=True)
    stale_reason = fields.Text(readonly=True)
    freshness = fields.Selection([('unchecked', 'Not Checked'), ('valid', 'Valid at Last Check'), ('stale', 'Stale'), ('error', 'Revalidation Error')], default='unchecked', readonly=True)
    last_revalidation_attempt = fields.Datetime(readonly=True)
    last_revalidation_success = fields.Datetime(readonly=True)
    review_revision = fields.Integer(default=0, readonly=True)
    approval_review_revision = fields.Integer(readonly=True)
    approval_fingerprint = fields.Char(readonly=True)
    previous_batch_id = fields.Many2one('gt.allocation.batch', check_company=True, readonly=True, ondelete='restrict')
    replacement_batch_ids = fields.One2many('gt.allocation.batch', 'previous_batch_id', readonly=True)
    exception_ids = fields.One2many('gt.allocation.exception', 'batch_id', readonly=True)
    reviewed_allocation_quantity = fields.Float(compute='_review_summary')
    reviewed_remaining = fields.Float(compute='_review_summary')
    unused_capacity = fields.Float(compute='_review_summary')
    overridden_line_count = fields.Integer(compute='_review_summary')
    overridden_customer_count = fields.Integer(compute='_review_summary')
    exception_count = fields.Integer(compute='_review_summary')
    proposed_coverage = fields.Float(compute='_review_summary')
    reviewed_coverage = fields.Float(compute='_review_summary')
    approved_coverage = fields.Float(compute='_review_summary')
    customer_summary = fields.Json(compute='_review_summary')
    customer_ids = fields.One2many('gt.allocation.customer', 'batch_id', readonly=True)
    excluded_demand_count = fields.Integer(compute='_review_summary')

    @api.model
    def _save_simulation(self, company, warehouse, product, _normal=False):
        batch = super()._save_simulation(company, warehouse, product, _normal=_normal)
        self.env['gt.allocation.line'].flush_model()
        batch.invalidate_recordset(['customer_ids'])
        self.env['gt.allocation.customer'].invalidate_model()
        return batch

    @api.depends('line_ids.reviewed_qty', 'line_ids.approved_qty', 'exception_ids')
    def _review_summary(self):
        for batch in self:
            batch.check_access('read')
            lines = batch.line_ids
            batch.reviewed_allocation_quantity = sum(lines.mapped('reviewed_qty'))
            batch.reviewed_remaining = batch.eligible_unmet_demand_snapshot - batch.reviewed_allocation_quantity
            batch.unused_capacity = max(0, batch.eligible_available_quantity_snapshot - batch.reviewed_allocation_quantity)
            changed = lines.filtered(lambda l: abs(l.reviewed_qty - l.proposed_qty) > 1e-8)
            batch.overridden_line_count = len(changed)
            batch.overridden_customer_count = len(changed.commercial_partner_id)
            batch.exception_count = len(batch.exception_ids.filtered(lambda e: not e.resolved))
            batch.excluded_demand_count = len((batch.diagnostics_snapshot or {}).get('demand', []))
            for field, qty in [('proposed_coverage', batch.proposed_allocation_quantity), ('reviewed_coverage', batch.reviewed_allocation_quantity), ('approved_coverage', batch.approved_allocation_quantity)]:
                batch[field] = 100 * (sum(lines.mapped('existing_reservation_snapshot')) + qty) / batch.outstanding_demand_snapshot if batch.outstanding_demand_snapshot else 0
            customers = []
            for partner in lines.commercial_partner_id.sorted('id'):
                subset = lines.filtered(lambda l: l.commercial_partner_id == partner)
                item = dict(customer=partner.display_name, customer_id=partner.id, orders=len(subset.sale_order_id),
                    priority=subset[0].customer_priority_snapshot, quota=subset[0].quota_percentage_snapshot,
                    reasons=list(dict.fromkeys(subset.mapped('allocation_reason'))))
                for name in ('outstanding_demand_snapshot', 'existing_reservation_snapshot', 'eligible_unmet_demand_snapshot', 'proposed_qty', 'reviewed_qty', 'approved_qty'):
                    item[name] = sum(subset.mapped(name))
                item.update(difference=item['reviewed_qty'] - item['proposed_qty'], remaining=item['eligible_unmet_demand_snapshot'] - item['reviewed_qty'], overridden=bool(subset & changed))
                customers.append(item)
            batch.customer_summary = customers

    def _authorize_workflow(self, manager=False, own=False):
        self.ensure_one()
        self.check_access('read')
        self.check_access('write')
        user = self.env.user
        if not user.active or user.share:
            raise AccessError(_('An active internal allocation user is required.'))
        is_manager = user.has_group(PREFIX + 'group_manager')
        if not is_manager and (manager or not user.has_group(PREFIX + 'group_user')):
            raise AccessError('An authorized Allocation Manager is required.' if manager else 'Allocation User or Manager required.')
        if self.company_id not in self.env.companies or self.company_id not in user.company_ids:
            raise AccessError(_('The allocation company is not authorized.'))
        if own and not is_manager and self.requested_by != user:
            raise AccessError(_('Only the requester or an Allocation Manager may perform this action.'))

    def _lock_workflow(self):
        # Shared with policy lifecycle: a custom company version UPDATE gives
        # repeatable-read transactions a serialization failure after a waiter.
        # Odoo retries RPC transactions; no stock table is locked or written.
        self.policy_id._lock_scope()
        self.env.flush_all()
        self.env.cr.execute('SELECT id FROM gt_allocation_batch WHERE id=%s FOR UPDATE', [self.id])
        self.invalidate_recordset()

    def _require_state(self, *states):
        if self.state not in states:
            raise ValidationError(_('This action requires state: %s. Current state: %s.') % (', '.join(states), self.state))

    def _notification(self, message, warning=False):
        return dict(type='ir.actions.client', tag='display_notification', params=dict(title='Shortage Allocation', message=message, type='warning' if warning else 'success', sticky=warning, next={'type': 'ir.actions.client', 'tag': 'soft_reload'}))

    def _eligible_recipient(self, user):
        return bool(user and user.active and not user.share and self.company_id in user.company_ids and
                    self.with_user(user).with_context(allowed_company_ids=[self.company_id.id]).has_access('read'))

    def _notice(self, message):
        partners = self.requested_by.partner_id if self._eligible_recipient(self.requested_by) else self.env['res.partner']
        self.with_context(mail_post_autofollow=False, mail_create_nosubscribe=True, mail_notify_force_send=False).message_post(
            body=message, subtype_xmlid='mail.mt_note', partner_ids=partners.ids,
            notify_skip_followers=True)

    def message_post(self, *, body='', partner_ids=None, **kwargs):
        self.ensure_one()
        self.check_access('write')
        if any(kwargs.get(key) for key in ('outgoing_email_to', 'outgoing_email_cc', 'email_to', 'email_cc')):
            raise AccessError(_('Allocation chatter is limited to authorized internal recipients.'))
        partner_ids = self._allowed_partners(partner_ids)
        if 'partner_cc_ids' in kwargs:
            kwargs['partner_cc_ids'] = self._allowed_partners(kwargs['partner_cc_ids'])
        return super().message_post(body=body, partner_ids=partner_ids, **kwargs)

    def _allowed_partners(self, partners):
        users = self.env['res.users'].sudo().search([('partner_id', 'in', partners or []), ('active', '=', True), ('share', '=', False)])
        return [u.partner_id.id for u in users if self._eligible_recipient(u)]

    def message_notify(self, *, partner_ids=None, **kwargs):
        self.ensure_one()
        self.check_access('write')
        if kwargs.get('model', self._name) != self._name or kwargs.get('res_id', self.id) != self.id:
            raise AccessError(_('An allocation notification must reference its authorized batch.'))
        if any(kwargs.get(key) for key in ('outgoing_email_to', 'outgoing_email_cc', 'email_to', 'email_cc')):
            raise AccessError(_('Allocation notifications require authorized internal recipients.'))
        kwargs.update(model=self._name, res_id=self.id)
        if 'partner_cc_ids' in kwargs:
            kwargs['partner_cc_ids'] = self._allowed_partners(kwargs['partner_cc_ids'])
        return super().message_notify(partner_ids=self._allowed_partners(partner_ids), **kwargs)

    def message_subscribe(self, partner_ids=None, subtype_ids=None):
        for batch in self:
            batch.check_access('write')
            if set(partner_ids or []) - set(batch._allowed_partners(partner_ids)):
                raise AccessError(_('Only authorized internal users may follow an allocation batch.'))
        return super().message_subscribe(partner_ids=partner_ids, subtype_ids=subtype_ids)

    def _notify_get_recipients(self, message, **kwargs):
        recipients = super()._notify_get_recipients(message, **kwargs)
        # Defense in depth for public chatter mentions, pre-existing followers,
        # and recipients whose source access changed since submission.
        users = self.env['res.users'].sudo().search([('partner_id', 'in', [r['id'] for r in recipients]), ('active', '=', True), ('share', '=', False)])
        allowed = {u.partner_id.id for u in users if self._eligible_recipient(u)}
        return [r for r in recipients if r['id'] in allowed]

    def _close_review(self):
        # Bounded elevation only for this batch's dedicated review activity.
        self.sudo().with_context(mail_activity_automation_skip=False).activity_feedback([REVIEW_ACTIVITY], feedback='Allocation review ended.', only_automated=False)

    def _event(self, kind, previous, reason=None, old=None, new=None):
        return self.env['gt.allocation.event']._record_event(self, kind, previous, self.state, reason, old, new)

    def _transition(self, state, kind, reason=None, **values):
        matrix = {'simulated': {'submitted', 'stale', 'cancelled'}, 'submitted': {'approved', 'rejected', 'stale', 'cancelled'}, 'approved': {'stale', 'cancelled'}, 'draft': {'cancelled'}}
        if state not in matrix.get(self.state, set()):
            raise ValidationError(_('The requested workflow transition is forbidden.'))
        previous = self.state
        self._workflow_write(dict(values, state=state))
        evidence = {'state': state, 'review_revision': self.review_revision}
        if state == 'approved':
            evidence.update(fingerprint=self.approval_fingerprint,
                            lines=[{'id': l.id, 'approved_qty': l.approved_qty} for l in self.line_ids.sorted('id')])
        self._event(kind, previous, reason, {'state': previous}, evidence)
        if state != 'submitted':
            self._close_review()
        self._notice(_('Allocation %s. %s') % (state, reason or 'Approval does not reserve stock.'))

    def _exception(self, code, description, severity='blocking', expected=None, actual=None, move=None):
        model = self.env['gt.allocation.exception']
        existing = model.search([('batch_id', '=', self.id), ('code', '=', code), ('resolved', '=', False)], limit=1)
        if not existing:
            model._detect(self, code, description, severity, expected=expected, actual=actual, move=move)
            self._event('exception_detection', self.state, description, new={'code': code, 'severity': severity})

    def _mark_stale(self, reason, code='SOURCE_CHANGED'):
        self._exception(code, reason)
        self._workflow_write({'freshness': 'stale', 'stale_reason': reason})
        if self.state in ('simulated', 'submitted', 'approved'):
            self._transition('stale', 'stale_detection', reason, stale_at=fields.Datetime.now(), stale_by=self.env.uid)

    def _revalidate(self):
        """Structured result. Expected invalidation returns, never rolls back stale."""
        self._workflow_write({'last_revalidation_attempt': fields.Datetime.now()})
        try:
            with self.env.cr.savepoint():
                result = self.env['gt.allocation.engine']._calculate(self.company_id, self.warehouse_id, self.product_id)
        except AccessError:
            self._workflow_write({'freshness': 'error'})
            self._exception('ACCESS_RESTRICTED', _('Required source access is incomplete. Restore access and check again.'))
            return {'status': 'insufficient_access', 'message': _('Full source read access is required.')}
        except ValidationError as exc:
            message = str(exc)
            unsupported = any(word in message.lower() for word in ('unsupported', 'untracked', 'full-packaging'))
            code = 'UNSUPPORTED_CONDITION' if unsupported else 'INVALID_CONFIGURATION'
            self._mark_stale(message, code)
            return {'status': 'unsupported_condition' if unsupported else 'invalid_configuration', 'code': code, 'message': message}
        except (SerializationFailure, DeadlockDetected):
            raise
        except Exception:
            logging.getLogger(__name__).exception('Allocation source revalidation failed for batch %s', self.id)
            self._workflow_write({'freshness': 'error'})
            self._exception('TECHNICAL_ERROR', _('Source revalidation failed temporarily. Ask the administrator to inspect the server log and retry.'))
            return {'status': 'technical_error', 'message': _('Revalidation failed. No approval is permitted until a complete successful check.')}
        if result['fingerprint'] != self.source_fingerprint:
            changed = [k for k in result['source'] if result['source'][k] != (self.source_snapshot or {}).get(k)]
            message = 'Material source inputs changed (%s). Create a new simulation.' % ', '.join(changed)
            codes = {'quants': 'STOCK_CHANGED', 'reservation_lines': 'STOCK_CHANGED', 'moves': 'DEMAND_CHANGED',
                'priorities': 'CUSTOMER_PRIORITY_CHANGED', 'quotas': 'CUSTOMER_QUOTA_CHANGED', 'policy': 'POLICY_REVISION_CHANGED',
                'product_configuration': 'PRODUCT_CONFIGURATION_CHANGED', 'operation': 'INVALID_WAREHOUSE_CONFIGURATION', 'locations': 'STOCK_SCOPE_CHANGED'}
            code = next((codes[k] for k in changed if k in codes), 'SOURCE_CHANGED')
            self._mark_stale(message, code)
            return {'status': 'material_change', 'code': code, 'changed_inputs': changed, 'message': message}
        if fingerprint(self.source_snapshot) != self.source_fingerprint:
            raise ValidationError(_('Original source snapshot integrity failed.'))
        # Recoverable access/technical exceptions may resolve after successful
        # collection; material exceptions remain attached to a stale record.
        for exception in self.exception_ids.filtered(lambda e: not e.resolved and e.code in ('ACCESS_RESTRICTED', 'TECHNICAL_ERROR')):
            exception._resolve('Source collection completed successfully.')
        if not self._overlapping_approvals():
            for exception in self.exception_ids.filtered(lambda e: not e.resolved and e.code == 'OVERLAPPING_APPROVED_BATCH'):
                exception._resolve('The conflicting outstanding approval no longer exists.')
        self._workflow_write({'freshness': 'valid', 'last_revalidation_success': fields.Datetime.now()})
        return {'status': 'valid', 'result': result, 'message': _('Valid at this check only. Physical stock remains unlocked.')}

    def _validate_quantities(self, result, changes=None, execution_retry=False):
        # The batch domain verifies the complete immutable source scope. This
        # private integrity check returns only a total, never hidden line data.
        # Avoid rebuilding that same domain for every snapshot field below.
        self.check_access('read')
        self = self.sudo()
        rows = {r['move']: r for r in result['rows']}
        changes = changes or {}
        if set(changes) - set(self.line_ids.ids) or len(rows) != len(self.line_ids):
            raise ValidationError(_('The proposal contains unauthorized or inconsistent demand.'))
        total = Decimal(0)
        proposed = Decimal(0)
        for line in self.line_ids:
            row = rows.get(line.stock_move_id.id)
            if not row or line.company_id != self.company_id or line.commercial_partner_id.id != row['partner']:
                raise ValidationError(_('Unsupported or inconsistent allocation demand.'))
            qty = Decimal(str(changes.get(line.id, line.reviewed_qty)))
            if not qty.is_finite() or qty < 0 or qty > row['unmet'] or qty % row['step']:
                raise ValidationError(_('Reviewed quantity must be finite, nonnegative, representable in both UoMs and within eligible unmet demand.'))
            if abs(Decimal(str(line.proposed_qty)) - row['allocation']) > Decimal('0.00000001'):
                raise ValidationError(_('Original proposal integrity failed.'))
            if abs(line.reviewed_qty - line.proposed_qty) > 1e-8 and not line.override_reason:
                raise ValidationError(_('Every overridden line requires immutable override evidence.'))
            total += qty
            proposed += Decimal(str(line.proposed_qty))
        if total > result['pool']:
            raise ValidationError(_('Total reviewed allocation exceeds the eligible unreserved stock pool.'))
        if abs(proposed - Decimal(str(self.proposed_allocation_quantity))) > Decimal('0.00000001'):
            raise ValidationError(_('Original proposal total integrity failed.'))
        retryable = {'RESERVATION_SHORTFALL', 'RESERVATION_EXCEEDED', 'NATIVE_RESERVATION_FAILED',
                     'PROTECTED_RESERVATION_CHANGED', 'ENTITLEMENT_INCONSISTENCY', 'UNAUTHORIZED_RESERVATION'} if execution_retry else set()
        if self.exception_ids.filtered(lambda e: not e.resolved and e.severity == 'blocking' and e.code not in retryable):
            raise ValidationError(_('Resolve the underlying blocking condition before continuing; changed sources require a replacement simulation.'))
        return total

    def action_check_freshness(self):
        self._authorize_workflow()
        self._lock_workflow()
        self._require_state('simulated', 'submitted', 'approved', 'stale')
        if self.state == 'stale':
            return self._notification(_('This historical proposal is stale. Create a new simulation.'), True)
        check = self._revalidate()
        return self._notification(check['message'], check['status'] != 'valid')

    def action_submit(self):
        self._authorize_workflow(own=True)
        self._lock_workflow()
        if self.state == 'submitted':
            return self._notification(_('Already submitted for review.'))
        self._require_state('simulated')
        check = self._revalidate()
        if check['status'] != 'valid':
            return self._notification(check['message'], True)
        total = self._validate_quantities(check['result'])
        if total <= 0 or self.shortage_quantity <= 0 or not self.line_ids:
            raise ValidationError(_('Submit a positive, nonempty shortage proposal.'))
        self._transition('submitted', 'submission', submitted_by=self.env.uid, submitted_at=fields.Datetime.now())
        # Company setting is read under narrow elevation, never source data.
        reviewer = self.company_id.sudo().allocation_reviewer_id
        eligible = reviewer and reviewer.has_group(PREFIX + 'group_manager') and self._eligible_recipient(reviewer)
        if eligible:
            activity_type = self.env.ref(REVIEW_ACTIVITY)
            if not self.activity_ids.filtered(lambda a: a.activity_type_id == activity_type and a.user_id == reviewer):
                self.with_context(mail_activity_automation_skip=False).activity_schedule(REVIEW_ACTIVITY, user_id=reviewer.id, summary='Review shortage allocation')
        else:
            self._exception('REVIEWER_NOT_CONFIGURED', _('Configure an eligible company review manager. Managers can use the Awaiting Approval queue.'), 'warning')
        return self._notification('Submitted for manager review.' if eligible else 'Submitted. Configure an eligible company review manager or use the Awaiting Approval queue.', not eligible)

    def _open_wizard(self, model):
        self._authorize_workflow(manager=model != 'gt.allocation.cancel.wizard', own=model == 'gt.allocation.cancel.wizard')
        if model == 'gt.allocation.cancel.wizard':
            self._check_cancel()
        else:
            self._require_state('submitted')
        if model == 'gt.allocation.override.wizard':
            self._lock_workflow()
            check = self._revalidate()
            if check['status'] != 'valid':
                return self._notification(check['message'], True)
        wizard = self.env[model].create({'batch_id': self.id})
        return dict(type='ir.actions.act_window', res_model=model, res_id=wizard.id, view_mode='form', target='new')

    def action_review(self):
        return self.action_override()

    def action_override(self):
        return self._open_wizard('gt.allocation.override.wizard')

    def action_approve(self):
        return self._open_wizard('gt.allocation.approve.wizard')

    def action_reject(self):
        return self._open_wizard('gt.allocation.reject.wizard')

    def action_cancel(self):
        return self._open_wizard('gt.allocation.cancel.wizard')

    def _check_cancel(self):
        self._require_state('draft', 'simulated', 'submitted', 'approved')
        if not self.env.user.has_group(PREFIX + 'group_manager') and self.state not in ('draft', 'simulated'):
            raise AccessError(_('Only an Allocation Manager may cancel a submitted or approved batch.'))

    def _apply_override(self, revision, changes, reason):
        self._authorize_workflow(manager=True)
        self._lock_workflow()
        self._require_state('submitted')
        if revision != self.review_revision:
            raise ValidationError(_('Another manager changed this review. Close and reopen the wizard.'))
        reason = reason_text(reason)
        check = self._revalidate()
        if check['status'] != 'valid':
            return self._notification(check['message'], True)
        self._validate_quantities(check['result'], changes)
        old, new = {}, {}
        with self.env.cr.savepoint():
            for line in self.line_ids.filtered(lambda l: l.id in changes):
                if abs(changes[line.id] - line.reviewed_qty) <= 1e-8:
                    continue
                old[str(line.id)] = {'reviewed': line.reviewed_qty, 'proposed': line.proposed_qty}
                new[str(line.id)] = {'reviewed': changes[line.id], 'proposed': line.proposed_qty, 'difference': changes[line.id] - line.proposed_qty}
                line.sudo()._review_write({'reviewed_qty': changes[line.id], 'override_reason': reason})
            if new:
                self._workflow_write({'review_revision': self.review_revision + 1, 'override_reason': reason})
                self._event('manual_override', self.state, reason, old, new)
                self._notice(_('Manager allocation override recorded. The original proposal is preserved.'))
        return self._notification(_('Reviewed quantities updated.'))

    def _approval_digest(self):
        # Authorize the complete batch/source access domain once. The remaining
        # operation hashes immutable server evidence and performs no mutation or
        # disclosure; bounded elevation avoids repeating that entire domain for
        # every protected field of every line.
        self.check_access('read')
        self = self.sudo()
        # Json fields return a defensive deep copy. Read the potentially large
        # snapshot once, rather than copying it for every allocation line.
        move_uoms = {move['id']: move['uom'] for move in self.source_snapshot['moves']}
        return fingerprint(dict(batch=self.id, company=self.company_id.id, warehouse=self.warehouse_id.id, product=self.product_id.id,
            source=self.source_fingerprint, policy=[self.policy_id.id, self.policy_revision_snapshot], revision=self.review_revision,
            lines=[dict(id=l.id, move=l.stock_move_id.id, qty=l.approved_qty, uom=l.product_uom_id.id,
                        move_uom=move_uoms[l.stock_move_id.id], reason=l.override_reason or '') for l in self.line_ids.sorted('id')],
            evidence=self.event_ids.filtered(lambda e: e.event_type == 'manual_override').ids))

    def _approve(self, revision, acknowledge_unused=False):
        self._authorize_workflow(manager=True)
        self._lock_workflow()
        self._require_state('submitted')
        if revision != self.review_revision:
            raise ValidationError(_('The review changed. Reopen the approval confirmation.'))
        check = self._revalidate()
        if check['status'] != 'valid':
            return self._notification(check['message'], True)
        result = check['result']
        total = self._validate_quantities(result)
        if total <= 0:
            raise ValidationError(_('A completely zero allocation cannot be approved.'))
        if total < Decimal(str(self.proposed_allocation_quantity)) and (not acknowledge_unused or not self.override_reason):
            raise ValidationError(_('Explain the unused allocation capacity and explicitly acknowledge it before approval.'))
        # Company version lock serializes all overlapping approvals and policy
        # revisions, including scopes whose warehouse IDs differ. RR waiters
        # fail/retry before querying approval state in a new transaction.
        if self._overlapping_approvals():
            self._exception('OVERLAPPING_APPROVED_BATCH', _('An active approved batch overlaps this stock pool or demand. Cancel or replace that approval first.'))
            return self._notification(_('An active approval already covers this stock pool or demand.'), True)
        if result['committed_guard'] != self.env['gt.allocation.engine']._committed_versions(self.company_id, self.warehouse_id, self.product_id):
            self._mark_stale(_('Source inputs changed during approval. Create a replacement simulation.'))
            return self._notification(_('Source inputs changed during approval.'), True)
        with self.env.cr.savepoint():
            # Keep every constraint; group identical values to avoid repeating
            # batch-wide constraints/access checks once per demand line.
            groups = {}
            for line in self.line_ids:
                groups.setdefault(line.reviewed_qty, []).append(line.id)
            for quantity, ids in groups.items():
                self.env['gt.allocation.line'].browse(ids).sudo()._review_write({'approved_qty': quantity})
            self._workflow_write({'approval_fingerprint': self._approval_digest()})
            self._transition('approved', 'approval', 'Reviewed allocation authorized; no physical stock reserved.', approved_by=self.env.uid,
                approved_at=fields.Datetime.now(), approval_review_revision=self.review_revision, approved_allocation_quantity=float(total))
        return self._notification(_('Approved as a business authorization. Stock remains unreserved.'))

    def _overlapping_approvals(self):
        self.check_access('read')
        candidates = self.sudo().search([('company_id', '=', self.company_id.id), ('product_id', '=', self.product_id.id), ('state', '=', 'approved'), ('id', '!=', self.id)])
        if not candidates:
            return False
        # Conflict detection is a private boolean operation. Caller/source
        # authorization is retained above; candidate identities are not exposed.
        self = self.sudo()
        locations = set(self.location_scope_snapshot or [])
        moves = set(self.line_ids.stock_move_id.ids)
        return any(locations.intersection(b.location_scope_snapshot or []) or moves.intersection(b.line_ids.stock_move_id.ids) for b in candidates)

    def _verify_approval(self):
        self._authorize_workflow(manager=True)
        self._require_state('approved')
        if self.approval_fingerprint != self._approval_digest() or self.approval_review_revision != self.review_revision or any(l.approved_qty != l.reviewed_qty for l in self.line_ids):
            raise ValidationError(_('APPROVAL_INTEGRITY_FAILED: Approval evidence integrity failed.'))
        return True

    def action_new_simulation(self):
        self._authorize_workflow(own=True)
        self._lock_workflow()
        self._require_state('stale', 'rejected', 'cancelled')
        engine = self.env['gt.allocation.engine']
        result = engine._calculate(self.company_id, self.warehouse_id, self.product_id)
        if result['shortage'] <= 0 or not result['rows']:
            return self._notification(_('Current sources have no actionable shortage. No replacement was created.'))
        batch = self._save_simulation(self.company_id, self.warehouse_id, self.product_id)
        batch._workflow_write({'previous_batch_id': self.id})
        self._event('replacement', self.state, _('New simulation generated from current native sources.'), new={'replacement_batch_id': batch.id})
        batch._event('replacement', 'draft', _('Replacement simulation; prior approvals and overrides are not carried forward.'), new={'previous_batch_id': self.id})
        self._notice(_('Replacement simulation generated; a new approval is required.'))
        return dict(type='ir.actions.act_window', res_model=self._name, res_id=batch.id, view_mode='form')


class ExceptionRecord(models.Model):
    _name = 'gt.allocation.exception'
    _description = 'Allocation Exception Evidence'
    _check_company_auto = True

    batch_id = fields.Many2one('gt.allocation.batch', required=True, check_company=True, ondelete='restrict')
    company_id = fields.Many2one(related='batch_id.company_id', store=True)
    line_id = fields.Many2one('gt.allocation.line', check_company=True, ondelete='restrict')
    code = fields.Char(required=True)
    severity = fields.Selection([('information', 'Information'), ('warning', 'Warning'), ('blocking', 'Blocking')], required=True)
    description = fields.Text(required=True)
    detected_at = fields.Datetime(required=True)
    expected_quantity = fields.Float(readonly=True)
    actual_quantity = fields.Float(readonly=True)
    stock_move_id = fields.Many2one('stock.move', check_company=True, readonly=True, ondelete='restrict')
    corrective_action = fields.Text()
    resolved = fields.Boolean()
    resolution_notes = fields.Text()
    resolved_by = fields.Many2one('res.users')
    resolved_at = fields.Datetime()

    @api.model
    def default_get(self, field_names):
        return trusted_defaults(self, field_names)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Exceptions are generated only by trusted validation.'))

    def write(self, vals):
        raise AccessError(_('Resolve the underlying source condition; blocking exceptions cannot be dismissed.'))

    def unlink(self):
        raise AccessError(_('Exception history cannot be deleted.'))

    def _detect(self, batch, code, description, severity, expected=None, actual=None, move=None):
        return super(ExceptionRecord, self.sudo()).create(dict(batch_id=batch.id, code=code, description=description,
            severity=severity, detected_at=fields.Datetime.now(),
            expected_quantity=batch.approved_allocation_quantity if expected is None else expected,
            actual_quantity=(batch.actual_reserved_quantity if batch.state in ('applied', 'closed') else 0) if actual is None else actual,
            stock_move_id=move.id if move else False,
            corrective_action='Review the affected native demand and reservation evidence. Reconcile drift or correct the source; material changes require a new simulation and manager approval.'))

    def _resolve(self, notes):
        super(ExceptionRecord, self.sudo()).write(dict(resolved=True, resolution_notes=notes, resolved_by=self.env.uid, resolved_at=fields.Datetime.now()))
        self.batch_id._event('exception_resolution', self.batch_id.state, notes, new={'exception': self.id, 'code': self.code})


class CustomerSummary(models.Model):
    _name = 'gt.allocation.customer'
    _description = 'Allocation Commercial Customer Summary'
    _auto = False
    _log_access = False

    batch_id = fields.Many2one('gt.allocation.batch', readonly=True)
    company_id = fields.Many2one('res.company', readonly=True)
    customer_id = fields.Many2one('res.partner', readonly=True)
    priority = fields.Char(readonly=True)
    quota = fields.Float(readonly=True)
    order_count = fields.Integer(readonly=True)
    outstanding = fields.Float(readonly=True)
    protected = fields.Float(readonly=True)
    unmet = fields.Float(readonly=True)
    proposed = fields.Float(readonly=True)
    reviewed = fields.Float(readonly=True)
    approved = fields.Float(readonly=True)
    difference = fields.Float(readonly=True)
    remaining = fields.Float(readonly=True)
    overridden = fields.Boolean(readonly=True)
    reason = fields.Text(readonly=True)

    def init(self):
        self.env.cr.execute('''CREATE OR REPLACE VIEW gt_allocation_customer AS
            SELECT min(id) AS id, batch_id, company_id, commercial_partner_id AS customer_id,
            max(customer_priority_snapshot) AS priority, max(quota_percentage_snapshot) AS quota,
            count(DISTINCT sale_order_id)::integer AS order_count,
            sum(outstanding_demand_snapshot) AS outstanding, sum(existing_reservation_snapshot) AS protected,
            sum(eligible_unmet_demand_snapshot) AS unmet, sum(proposed_qty) AS proposed,
            sum(reviewed_qty) AS reviewed, sum(approved_qty) AS approved,
            sum(reviewed_qty-proposed_qty) AS difference, sum(eligible_unmet_demand_snapshot-reviewed_qty) AS remaining,
            bool_or(abs(reviewed_qty-proposed_qty)>0.00000001) AS overridden,
            string_agg(DISTINCT allocation_reason, E'\\n') AS reason
            FROM gt_allocation_line GROUP BY batch_id, company_id, commercial_partner_id''')

    def action_orders(self):
        self.ensure_one()
        self.check_access('read')
        orders = self.batch_id.line_ids.filtered(lambda l: l.commercial_partner_id == self.customer_id).sale_order_id
        orders.check_access('read')
        return dict(type='ir.actions.act_window', name='Customer Sales Orders', res_model='sale.order', view_mode='list,form', domain=[('id', 'in', orders.ids)])

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(_('Customer summaries are read-only views of protected allocation lines.'))

    def write(self, vals):
        raise AccessError(_('Customer summaries are read-only.'))

    def unlink(self):
        raise AccessError(_('Customer summaries are read-only.'))


class ReviewActivity(models.Model):
    _inherit = 'mail.activity'

    @api.constrains('res_model_id', 'res_id', 'user_id', 'activity_type_id')
    def _check_allocation_reviewer(self):
        activity_type = self.env.ref(REVIEW_ACTIVITY, raise_if_not_found=False)
        for activity in self:
            if activity.activity_type_id != activity_type or activity.res_model != 'gt.allocation.batch':
                continue
            batch = self.env['gt.allocation.batch'].browse(activity.res_id)
            if not activity.user_id.has_group(PREFIX + 'group_manager') or not batch._eligible_recipient(activity.user_id):
                raise ValidationError(_('Allocation review activities require an active, authorized company Allocation Manager with full batch access.'))
