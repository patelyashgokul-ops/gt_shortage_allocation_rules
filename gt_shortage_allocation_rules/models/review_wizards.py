# Copyright 2026 Golok Technology
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .workflow import reason_text


class Confirmation(models.AbstractModel):
    _name = 'gt.allocation.confirmation'
    _description = 'Controlled Allocation Confirmation'

    batch_id = fields.Many2one('gt.allocation.batch', required=True, readonly=True)
    review_revision = fields.Integer(readonly=True)
    reason = fields.Text()

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            batch = self.env['gt.allocation.batch'].browse(vals.get('batch_id'))
            batch._authorize_workflow(manager=self._name != 'gt.allocation.cancel.wizard', own=self._name == 'gt.allocation.cancel.wizard')
            if self._name == 'gt.allocation.cancel.wizard':
                batch._check_cancel()
            else:
                batch._require_state('submitted')
            vals['review_revision'] = batch.review_revision
        return super().create(vals_list)

    def write(self, vals):
        if {'batch_id', 'review_revision'} & vals.keys():
            raise AccessError(_('The confirmation scope and review revision are server generated.'))
        return super().write(vals)

    def _authorize(self):
        self.ensure_one()
        self.check_access('write')
        self.batch_id._authorize_workflow(manager=self._name != 'gt.allocation.cancel.wizard', own=self._name == 'gt.allocation.cancel.wizard')


class Override(models.TransientModel):
    _name = 'gt.allocation.override.wizard'
    _inherit = 'gt.allocation.confirmation'
    _description = 'Manager Allocation Override'

    line_ids = fields.One2many('gt.allocation.override.line', 'wizard_id')

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if 'line_ids' in vals:
                raise AccessError(_('Open an override using the batch action; then adjust its eligible lines.'))
            batch = self.env['gt.allocation.batch'].browse(vals.get('batch_id'))
            batch._authorize_workflow(manager=True)
            vals['line_ids'] = [fields.Command.create({'line_id': l.id, 'new_qty': l.reviewed_qty}) for l in batch.line_ids]
        return super().create(vals_list)

    def action_confirm(self):
        self._authorize()
        lines = self.line_ids
        if not lines or len(lines.line_id) != len(lines) or any(l.line_id.batch_id != self.batch_id for l in lines):
            raise ValidationError(_('Override lines must be unique eligible lines of this batch.'))
        return self.batch_id._apply_override(self.review_revision, {l.line_id.id: l.new_qty for l in lines}, self.reason)


class OverrideLine(models.TransientModel):
    _name = 'gt.allocation.override.line'
    _description = 'Allocation Override Quantity'

    wizard_id = fields.Many2one('gt.allocation.override.wizard', required=True, ondelete='cascade')
    line_id = fields.Many2one('gt.allocation.line', required=True, readonly=True)
    customer_id = fields.Many2one(related='line_id.commercial_partner_id', compute_sudo=False)
    sale_order_id = fields.Many2one(related='line_id.sale_order_id', compute_sudo=False)
    picking_id = fields.Many2one(related='line_id.picking_id', compute_sudo=False)
    proposed_qty = fields.Float(related='line_id.proposed_qty', compute_sudo=False)
    reviewed_qty = fields.Float(related='line_id.reviewed_qty', compute_sudo=False)
    unmet_qty = fields.Float(related='line_id.eligible_unmet_demand_snapshot', compute_sudo=False)
    uom_id = fields.Many2one(related='line_id.product_uom_id', compute_sudo=False)
    new_qty = fields.Float(required=True)
    difference = fields.Float(compute='_difference')

    @api.depends('new_qty', 'proposed_qty')
    def _difference(self):
        for line in self:
            line.difference = line.new_qty - line.proposed_qty

    @api.constrains('line_id', 'wizard_id')
    def _check_line(self):
        for line in self:
            line.wizard_id._authorize()
            line.line_id.check_access('read')
            if line.line_id.batch_id != line.wizard_id.batch_id:
                raise ValidationError(_('The allocation line must belong to this review batch.'))

    def write(self, vals):
        if {'wizard_id', 'line_id'} & vals.keys():
            raise AccessError(_('Override line identities cannot be reassigned.'))
        return super().write(vals)


class Approve(models.TransientModel):
    _name = 'gt.allocation.approve.wizard'
    _inherit = 'gt.allocation.confirmation'
    _description = 'Confirm Allocation Approval'

    acknowledge_unused = fields.Boolean(string='I acknowledge the intentionally unused allocation capacity')
    eligible_pool = fields.Float(related='batch_id.eligible_available_quantity_snapshot', compute_sudo=False)
    proposed = fields.Float(related='batch_id.proposed_allocation_quantity', compute_sudo=False)
    reviewed = fields.Float(related='batch_id.reviewed_allocation_quantity', compute_sudo=False)
    remaining = fields.Float(related='batch_id.reviewed_remaining', compute_sudo=False)
    unused = fields.Float(related='batch_id.unused_capacity', compute_sudo=False)
    overridden_customers = fields.Integer(related='batch_id.overridden_customer_count', compute_sudo=False)
    overridden_lines = fields.Integer(related='batch_id.overridden_line_count', compute_sudo=False)
    variance = fields.Float(compute='_variance')

    @api.depends('reviewed', 'proposed')
    def _variance(self):
        for wizard in self:
            wizard.variance = wizard.reviewed - wizard.proposed

    def action_confirm(self):
        self._authorize()
        return self.batch_id._approve(self.review_revision, self.acknowledge_unused)


class Reject(models.TransientModel):
    _name = 'gt.allocation.reject.wizard'
    _inherit = 'gt.allocation.confirmation'
    _description = 'Reject Allocation'

    def action_confirm(self):
        self._authorize()
        batch = self.batch_id
        batch._lock_workflow()
        batch._require_state('submitted')
        reason = reason_text(self.reason)
        batch._transition('rejected', 'rejection', reason, rejection_reason=reason, rejected_by=self.env.uid, rejected_at=fields.Datetime.now())
        return batch._notification(_('Allocation rejected. A replacement requires a new simulation.'))


class Cancel(models.TransientModel):
    _name = 'gt.allocation.cancel.wizard'
    _inherit = 'gt.allocation.confirmation'
    _description = 'Cancel Allocation Planning'

    def action_confirm(self):
        self._authorize()
        batch = self.batch_id
        batch._lock_workflow()
        if batch.state == 'cancelled':
            return batch._notification(_('Already cancelled.'))
        batch._check_cancel()
        reason = reason_text(self.reason)
        batch._transition('cancelled', 'cancellation', reason, cancellation_reason=reason,
            cancelled_by=self.env.uid, cancelled_at=fields.Datetime.now(), cancelled_from=batch.state)
        return batch._notification(_('Allocation planning cancelled. Stock reservations are unchanged.'))

