# Copyright 2026 Golok Technology
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

PREFIX = 'gt_shortage_allocation_rules.'


class AllocationSummary(models.AbstractModel):
    _name = 'report.gt_shortage_allocation_rules.allocation_summary'
    _description = 'Authorized Allocation Summary PDF'

    @api.model
    def _get_report_values(self, docids, data=None):
        service = self.env['gt.allocation.reporting']
        service._authorize()
        if not docids or len(docids) > 50 or any(type(record_id) is not int for record_id in docids):
            raise ValidationError(_('Print between one and 50 authorized allocation batches.'))
        batches = self.env['gt.allocation.batch'].browse(docids).exists()
        if len(batches) != len(set(docids)):
            raise AccessError(_('An allocation report is unavailable.'))
        if not batches.has_access('read') or not batches.line_ids.has_access('read'):
            raise AccessError(_('The allocation report is unavailable for this user and company.'))
        for records in (batches.product_id, batches.product_uom_id, batches.warehouse_id, batches.policy_id,
                        batches.line_ids.commercial_partner_id):
            if not records.has_access('read'):
                raise AccessError(_('Full read access to the report dimensions is required.'))
        for batch in batches:
            service._authorize(batch.company_id)
            batch.company_id.check_access('read')
            batch.policy_id.check_access('read')
            batch.line_ids.commercial_partner_id.check_access('read')
        if sum(len(batch.line_ids) for batch in batches) > 5000:
            raise ValidationError(_('PDF is limited to 5,000 allocation lines. Print fewer batches.'))
        return dict(doc_ids=batches.ids, doc_model='gt.allocation.batch', docs=batches,
                    generated_at=fields.Datetime.now())


class CustomerStatement(models.AbstractModel):
    _name = 'report.gt_shortage_allocation_rules.customer_statement'
    _description = 'Internal Customer Allocation Statement PDF'

    @api.model
    def _get_report_values(self, docids, data=None):
        service = self.env['gt.allocation.reporting']
        filters = (data or {}).get('filters', {})
        values = service._filters(filters)
        customer = values['customer_id']
        if not customer:
            raise ValidationError(_('Select one commercial customer for the internal statement.'))
        result = service.dashboard(filters)
        if result['diagnostics']:
            raise ValidationError(_('Resolve unavailable reporting scopes before printing a customer statement.'))
        return dict(doc_ids=[], doc_model='res.partner', docs=customer, customer=customer,
            company=values['company_id'], report_data=result, generated_at=fields.Datetime.now())
