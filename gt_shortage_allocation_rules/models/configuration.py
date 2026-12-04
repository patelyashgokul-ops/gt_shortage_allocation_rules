# Copyright 2026 Golok Technology
import math
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError


class Priority(models.Model):
    _name = 'gt.allocation.priority'
    _description = 'Customer Allocation Priority'
    _order = 'sequence, code, id'
    _check_company_auto = True

    name = fields.Char(required=True)
    code = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    sequence = fields.Integer(default=10, required=True)
    active = fields.Boolean(default=True)
    description = fields.Text()
    _code_unique = models.Constraint('UNIQUE(company_id, code)', 'Priority code must be unique per company.')

    @api.constrains('sequence', 'code', 'name')
    def _validate_values(self):
        for rec in self:
            if rec.sequence < 0 or not rec.code.strip() or rec.code != rec.code.strip().upper() or not rec.name.strip():
                raise ValidationError(_('Use a nonnegative sequence, a name and an uppercase code without surrounding spaces.'))

    def unlink(self):
        raise AccessError(_('Archive priorities to preserve customer and allocation history.'))

    def write(self, vals):
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise ValidationError(_('A priority cannot be moved to another company.'))
        return super().write(vals)


class Company(models.Model):
    _inherit = 'res.company'
    allocation_lock_version = fields.Integer(default=0, groups='base.group_system')

    @api.model_create_multi
    def create(self, vals_list):
        companies = super().create(vals_list)
        from ..hooks import seed_companies
        # Company creation is already authorized by the native ORM. Elevation
        # is limited to initial records for these exact newly created companies.
        seed_companies(self.env(su=True), companies)
        return companies


class Partner(models.Model):
    _inherit = 'res.partner'

    allocation_priority_id = fields.Many2one(
        'gt.allocation.priority', company_dependent=True, check_company=True,
        groups='gt_shortage_allocation_rules.group_user,gt_shortage_allocation_rules.group_manager,gt_shortage_allocation_rules.group_auditor', ondelete='restrict')

    @api.model_create_multi
    def create(self, vals_list):
        default_priority = self.default_get(['allocation_priority_id']).get('allocation_priority_id')
        if (default_priority or any('allocation_priority_id' in v for v in vals_list)) and not self.env.user.has_group('gt_shortage_allocation_rules.group_manager'):
            raise AccessError(_('Allocation manager required for customer priority assignment.'))
        return super().create(vals_list)

    def write(self, vals):
        if 'allocation_priority_id' in vals and not self.env.user.has_group('gt_shortage_allocation_rules.group_manager'):
            raise AccessError(_('Allocation manager required for customer priority assignment.'))
        return super().write(vals)

    @api.constrains('allocation_priority_id', 'parent_id')
    def _validate_allocation_priority(self):
        for rec in self:
            if rec.allocation_priority_id and (rec != rec.commercial_partner_id or rec.allocation_priority_id.company_id != self.env.company):
                raise ValidationError(_('Assign priorities on the commercial customer in the active company.'))

    def _allocation_priority(self):
        self.ensure_one()
        return self.commercial_partner_id.allocation_priority_id


class Policy(models.Model):
    _name = 'gt.allocation.policy'
    _description = 'Allocation Policy Revision'
    _order = 'code, revision desc, id'
    _check_company_auto = True

    name = fields.Char(required=True)
    code = fields.Char(required=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True, ondelete='restrict')
    product_id = fields.Many2one('product.product', required=True, check_company=True, ondelete='restrict')
    strategy = fields.Selection([('priority', 'Priority'), ('quota', 'Quota'), ('proportional', 'Proportional')], required=True, default='priority')
    active = fields.Boolean(default=True)
    effective_start = fields.Date(required=True, default=fields.Date.context_today)
    effective_end = fields.Date()
    quota_ids = fields.One2many('gt.allocation.quota', 'policy_id', copy=True)
    description = fields.Text()
    quota_lock_version = fields.Integer(default=0, copy=False, groups='base.group_system')
    revision = fields.Integer(default=1, required=True, copy=False, readonly=True)
    status = fields.Selection([('draft', 'Draft'), ('enabled', 'Enabled'), ('retired', 'Retired')], default='draft', required=True, copy=False, readonly=True)
    _revision_unique = models.Constraint('UNIQUE(company_id, code, revision)', 'Policy revision already exists.')

    @api.model
    def default_get(self, field_names):
        protected = {'status', 'revision', 'quota_lock_version'}
        result = super().default_get([name for name in field_names if name not in protected])
        for name in protected.intersection(field_names):
            result[name] = self._fields[name].default(self)
        return result

    def _lock_scope(self):
        # Configuration-only serialization; never updates stock tables.
        for company in self.company_id.sorted('id'):
            self.env.cr.execute('UPDATE res_company SET allocation_lock_version = COALESCE(allocation_lock_version, 0) + 1 WHERE id = %s', [company.id])

    @api.constrains('warehouse_id', 'company_id', 'product_id', 'effective_start', 'effective_end', 'status', 'active', 'revision')
    def _validate_policy(self):
        self._lock_scope()
        for rec in self:
            if rec.revision < 1 or (rec.effective_end and rec.effective_end < rec.effective_start):
                raise ValidationError(_('Invalid revision or effective date range.'))
            if rec.warehouse_id.company_id != rec.company_id:
                raise ValidationError(_('Warehouse must belong to the policy company.'))
            if not rec.product_id.is_storable or rec.product_id.tracking:
                raise ValidationError(_('Only untracked inventory products are supported.'))
            if rec.status == 'enabled':
                wh = rec.warehouse_id
                operation = wh.out_type_id
                if not operation.active or operation.code != 'outgoing' or operation.company_id != rec.company_id or operation.warehouse_id != wh or operation.default_location_dest_id.usage != 'customer':
                    raise ValidationError(_('The managed warehouse must have an active outgoing customer delivery operation owned by the same company.'))
                if wh.delivery_steps != 'ship_only' or wh.out_type_id.reservation_method != 'manual' or wh.out_type_id.default_location_src_id != wh.lot_stock_id:
                    raise ValidationError(_('Configure one-step outgoing deliveries with manual reservation and the warehouse stock source before enabling.'))
                if rec.active:
                    domain = [('id', '!=', rec.id), ('active', '=', True), ('status', '=', 'enabled'), ('company_id', '=', rec.company_id.id), ('warehouse_id', '=', wh.id), ('product_id', '=', rec.product_id.id), '|', ('effective_end', '=', False), ('effective_end', '>=', rec.effective_start)]
                    if rec.effective_end:
                        domain.append(('effective_start', '<=', rec.effective_end))
                    if self.with_context(active_test=False).search_count(domain):
                        raise ValidationError(_('Enabled policy dates overlap in this scope.'))

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('status', 'draft') != 'draft' or v.get('revision', 1) != 1 for v in vals_list):
            raise AccessError(_('Create a draft revision first.'))
        return super().create(vals_list)

    def write(self, vals):
        if 'revision' in vals or 'status' in vals:
            raise AccessError(_('Use the policy lifecycle actions.'))
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise ValidationError(_('A policy cannot be moved to another company.'))
        if any(r.status != 'draft' for r in self):
            raise AccessError(_('Enabled and retired revisions are immutable.'))
        return super().write(vals)

    def action_enable(self):
        if not self.env.user.has_group('gt_shortage_allocation_rules.group_manager'):
            raise AccessError(_('Allocation manager required.'))
        if any(r.status != 'draft' for r in self):
            raise ValidationError(_('Only draft policies can be enabled.'))
        super(Policy, self).write({'status': 'enabled'})

    def action_retire(self):
        if not self.env.user.has_group('gt_shortage_allocation_rules.group_manager'):
            raise AccessError(_('Allocation manager required.'))
        if any(r.status != 'enabled' for r in self):
            raise ValidationError(_('Only enabled policies can be retired.'))
        super(Policy, self).write({'status': 'retired'})

    def action_new_revision(self):
        self.ensure_one()
        self.check_access('write')
        if self.status != 'retired':
            raise ValidationError(_('Retire the old policy before creating its successor.'))
        self._lock_scope()
        latest = self.with_context(active_test=False).search([('company_id', '=', self.company_id.id), ('code', '=', self.code)], order='revision desc', limit=1)
        draft = self.copy({'code': self.code + '-DRAFT', 'revision': 1})
        super(Policy, draft).write({'code': self.code, 'revision': latest.revision + 1})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': draft.id, 'view_mode': 'form'}

    def unlink(self):
        if any(r.status != 'draft' for r in self):
            raise AccessError(_('Historical policies cannot be deleted.'))
        return super().unlink()


class Quota(models.Model):
    _name = 'gt.allocation.quota'
    _description = 'Customer Share of Allocation Pool'
    _order = 'sequence, id'
    _check_company_auto = True

    policy_id = fields.Many2one('gt.allocation.policy', required=True, check_company=True, ondelete='cascade')
    company_id = fields.Many2one(related='policy_id.company_id', store=True)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict')
    percentage = fields.Float(required=True, digits=(5, 2))
    active = fields.Boolean(default=True)
    sequence = fields.Integer(default=10)
    notes = fields.Text()
    _customer_unique = models.Constraint('UNIQUE(policy_id, partner_id)', 'One quota per commercial customer and policy.')

    def _lock_policies(self):
        for policy in self.policy_id.sorted('id'):
            self.env.cr.execute('UPDATE gt_allocation_policy SET quota_lock_version = COALESCE(quota_lock_version, 0) + 1 WHERE id = %s', [policy.id])
            if policy.status != 'draft':
                raise AccessError(_('Quota history is immutable; create a new policy revision.'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            self._validate_raw_percentage(vals)
            self.env['gt.allocation.policy'].browse(vals['policy_id']).check_access('write')
        records = super().create(vals_list)
        records._lock_policies()
        return records

    def write(self, vals):
        self._validate_raw_percentage(vals)
        self._lock_policies()
        result = super().write(vals)
        self._lock_policies()
        return result

    def _validate_raw_percentage(self, vals):
        if 'percentage' in vals:
            value = vals['percentage']
            if not isinstance(value, (int, float)) or not math.isfinite(value) or not 0 < value <= 100 or abs(value * 100 - round(value * 100)) > 1e-7:
                raise ValidationError(_('Percentage must be finite, greater than zero, at most 100 and have two decimal places.'))

    def unlink(self):
        self._lock_policies()
        return super().unlink()

    @api.constrains('percentage', 'partner_id', 'policy_id', 'active')
    def _validate_quota(self):
        self._lock_policies()
        for rec in self:
            if not math.isfinite(rec.percentage) or not 0 < rec.percentage <= 100 or abs(rec.percentage * 100 - round(rec.percentage * 100)) > 1e-7:
                raise ValidationError(_('Quota must be greater than zero and at most 100, with two decimal places.'))
            if rec.partner_id != rec.partner_id.commercial_partner_id:
                raise ValidationError(_('Select the commercial customer.'))
        for policy in self.policy_id:
            quotas = self.with_context(active_test=False).search([('policy_id', '=', policy.id), ('active', '=', True)])
            if sum(round(q.percentage * 100) for q in quotas) > 10000:
                raise ValidationError(_('Total active quotas cannot exceed 100%.'))
