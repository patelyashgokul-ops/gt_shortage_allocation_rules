# Copyright 2026 Golok Technology
from odoo import api, fields, models


class GenerateWizard(models.TransientModel):
    _inherit = []
    _name = 'gt.allocation.generate.wizard'
    _description = 'Analyze and Simulate Shortage'
    _check_company_auto = True

    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company)
    warehouse_id = fields.Many2one('stock.warehouse', required=True, check_company=True)
    product_id = fields.Many2one('product.product', required=True, check_company=True)
    policy_id = fields.Many2one('gt.allocation.policy', compute='_resolve_policy')
    strategy = fields.Selection(related='policy_id.strategy')
    revision = fields.Integer(related='policy_id.revision')
    product_uom_id = fields.Many2one(related='product_id.uom_id')
    physical = fields.Float(readonly=True)
    protected = fields.Float(readonly=True)
    eligible_pool = fields.Float(readonly=True)
    outstanding = fields.Float(readonly=True)
    unmet = fields.Float(readonly=True)
    shortage = fields.Float(readonly=True)
    allocated = fields.Float(readonly=True)
    remaining = fields.Float(readonly=True)
    unused = fields.Float(readonly=True)
    fill_rate = fields.Float(readonly=True)
    coverage = fields.Float(readonly=True)
    excluded_count = fields.Integer(readonly=True)
    diagnostics = fields.Json(readonly=True)
    configuration_exceptions = fields.Integer(readonly=True)
    line_ids = fields.One2many('gt.allocation.preview.line', 'wizard_id', readonly=True)

    @api.depends('company_id', 'warehouse_id', 'product_id')
    def _resolve_policy(self):
        for rec in self:
            rec.policy_id = self.env['gt.allocation.engine']._policy(rec.company_id, rec.warehouse_id, rec.product_id) if rec.company_id and rec.warehouse_id and rec.product_id else False

    def _result_action(self):
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id, 'view_mode': 'form', 'target': 'new'}

    def action_analyze(self):
        self.ensure_one()
        self.check_access('write')
        result = self.env['gt.allocation.engine']._calculate(self.company_id, self.warehouse_id, self.product_id)
        values = {k: float(result[k]) for k in ('physical', 'protected', 'pool', 'outstanding', 'unmet', 'shortage', 'allocated', 'remaining', 'unused', 'fill_rate', 'coverage')}
        values['eligible_pool'] = values.pop('pool')
        values.update(excluded_count=len(result['exclusions']), diagnostics={'demand':result['exclusions'], 'stock':result['stock_exclusions']}, configuration_exceptions=0)
        values['line_ids'] = [fields.Command.clear()]
        for row in result['rows']:
            line = self.env['gt.allocation.line']._snapshot_values(row, result)
            for key in ('batch_id', 'state', 'product_id', 'product_uom_id', 'reviewed_qty', 'reason_codes', 'initial_quota_qty', 'redistributed_qty', 'rounding_adjustment_qty'):
                line.pop(key)
            values['line_ids'].append(fields.Command.create(line))
        self.write(values)
        return self._result_action()

    def action_calculate(self):
        return self.action_analyze()

    def action_save(self):
        self.ensure_one()
        self.check_access('write')
        batch = self.env['gt.allocation.batch']._save_simulation(self.company_id, self.warehouse_id, self.product_id)
        return {'type': 'ir.actions.act_window', 'res_model': batch._name, 'res_id': batch.id, 'view_mode': 'form'}


class PreviewLine(models.TransientModel):
    _inherit = []
    _name = 'gt.allocation.preview.line'
    _description = 'Transient Allocation Preview'
    wizard_id = fields.Many2one('gt.allocation.generate.wizard', required=True, ondelete='cascade')
    stock_move_id = fields.Many2one('stock.move')
    sale_order_id = fields.Many2one('sale.order')
    sale_order_line_id = fields.Many2one('sale.order.line')
    picking_id = fields.Many2one('stock.picking')
    commercial_partner_id = fields.Many2one('res.partner')
    customer_priority_snapshot = fields.Char()
    quota_percentage_snapshot = fields.Float()
    scheduled_date_snapshot = fields.Datetime()
    outstanding_demand_snapshot = fields.Float()
    existing_reservation_snapshot = fields.Float()
    eligible_unmet_demand_snapshot = fields.Float()
    proposed_qty = fields.Float()
    remaining_qty = fields.Float()
    allocation_reason = fields.Text()
