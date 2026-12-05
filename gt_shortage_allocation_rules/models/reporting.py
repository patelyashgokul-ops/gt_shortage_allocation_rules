# Copyright 2026 Golok Technology
"""Authorized, bounded, read-only presentation of the existing stock engine."""
import csv
import io
import logging
import re
from collections import Counter, defaultdict
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .planning import STATES

_logger = logging.getLogger(__name__)
PREFIX = 'gt_shortage_allocation_rules.'
LIMIT = 5000


class ReportingEngine(models.AbstractModel):
    _name = 'gt.allocation.reporting.engine'
    _inherit = 'gt.allocation.engine'
    _description = 'Read Only Reporting Source Adapter'

    def _authorize(self, company):
        # Separate adapter: auditors can READ sources, never simulate/save.
        self.env['gt.allocation.reporting']._authorize(company)


def ratio(numerator, denominator):
    return float(numerator / denominator * 100) if denominator else None


def csv_cell(value):
    # Keep numbers numeric, including negatives. Guard text after whitespace and
    # control characters too; CSV quoting alone does not stop spreadsheet formulas.
    if isinstance(value, str) and re.match(r'^[\s\x00-\x1f\ufeff]*[=+@-]', value):
        return "'" + value
    return value


class Reporting(models.AbstractModel):
    _name = 'gt.allocation.reporting'
    _description = 'Shortage Allocation Reporting Service'

    @api.model
    def search_customers(self, query, company_id=None):
        values = self._filters({'company_id': company_id})
        if not isinstance(query, str) or not 2 <= len(query.strip()) <= 80:
            raise ValidationError(_('Enter between 2 and 80 characters to find a commercial customer.'))
        records = self.env['res.partner'].search([('parent_id', '=', False), ('name', 'ilike', query.strip()),
            '|', ('company_id', '=', False), ('company_id', '=', values['company_id'].id)], limit=50)
        return [dict(id=record.id, name=record.display_name) for record in records]

    @api.model
    def filter_options(self, company_id=None):
        values = self._filters({'company_id': company_id})
        company = values['company_id']
        policies = self._complete('gt.allocation.policy', [('company_id', '=', company.id)])
        products = policies.product_id
        def options(records):
            records.check_access('read')
            return [dict(id=r.id, name=r.display_name) for r in records]
        partners = self.env['res.partner'].search([('parent_id', '=', False), '|', ('company_id', '=', False), ('company_id', '=', company.id)], limit=201)
        return dict(companies=options(self.env.companies & self.env.user.company_ids), policies=options(policies),
            warehouses=options(policies.warehouse_id), products=options(products), categories=options(products.categ_id),
            customers=options(partners[:200]), customer_limit=len(partners) > 200,
            priorities=options(self.env['gt.allocation.priority'].search([('company_id', '=', company.id)])),
            company_id=company.id)

    def _authorize(self, company=None):
        user = self.env.user
        if not user.active or user.share or not any(user.has_group(PREFIX + role) for role in ('group_user', 'group_manager', 'group_auditor')):
            raise AccessError(_('Allocation reporting requires an Allocation User, Manager or Auditor.'))
        if company and (company not in user.company_ids or company not in self.env.companies):
            raise AccessError(_('Select an authorized active company.'))

    def _filters(self, filters):
        self._authorize()
        allowed = {'company_id', 'warehouse_id', 'product_id', 'category_id', 'policy_id', 'customer_id', 'priority_id', 'strategy', 'state', 'date_from', 'date_to'}
        if not isinstance(filters, dict) or set(filters) - allowed:
            raise ValidationError(_('Unsupported reporting filters.'))
        values = dict(filters)
        for key, model in [('company_id', 'res.company'), ('warehouse_id', 'stock.warehouse'),
                           ('product_id', 'product.product'), ('category_id', 'product.category'),
                           ('customer_id', 'res.partner'), ('priority_id', 'gt.allocation.priority'), ('policy_id', 'gt.allocation.policy')]:
            value = values.get(key)
            if value is not None and value is not False:
                if type(value) is not int or value <= 0:
                    raise ValidationError(_('Reporting record filters require positive integer IDs.'))
                record = self.env[model].browse(value).exists()
                if not record or not record.has_access('read'):
                    raise AccessError(_('The selected reporting scope is unavailable.'))
                values[key] = record
            else:
                values[key] = self.env[model]
        company = values['company_id'] or self.env.company
        self._authorize(company)
        values['company_id'] = company
        for key in ('warehouse_id', 'product_id', 'customer_id', 'priority_id', 'policy_id'):
            record = values[key]
            if record and record.company_id and record.company_id != company:
                raise AccessError(_('The selected record belongs to another company.'))
        if values['customer_id']:
            values['customer_id'] = values['customer_id'].commercial_partner_id
            values['customer_id'].check_access('read')
            if values['customer_id'].company_id and values['customer_id'].company_id != company:
                raise AccessError(_('Select a commercial customer available to this company.'))
        for key, selections in [('strategy', ('priority', 'quota', 'proportional')), ('state', tuple(s[0] for s in STATES))]:
            value = values.get(key)
            if value is not None and value is not False and value != '' and (not isinstance(value, str) or value not in selections):
                raise ValidationError(_('Invalid strategy or workflow state.'))
        today = fields.Date.context_today(self)
        for key, default in [('date_from', today-timedelta(days=30)), ('date_to', today)]:
            try:
                raw = values.get(key)
                present = raw is not None and raw is not False and raw != ''
                if present and (not isinstance(raw, str) or len(raw) != 10):
                    raise ValueError()
                values[key] = fields.Date.to_date(raw) if present else default
            except (TypeError, ValueError):
                raise ValidationError(_('Enter reporting dates in YYYY-MM-DD format.')) from None
        if not values['date_from'] or not values['date_to'] or not 0 <= (values['date_to']-values['date_from']).days <= 366:
            raise ValidationError(_('Select a historical period of at most 366 days, with the start before the end.'))
        if values['date_from'].year < 1900 or values['date_to'].year > 9998:
            raise ValidationError(_('Reporting dates must fall between 1900 and 9998.'))
        return values

    def _complete(self, model, domain, limit=LIMIT):
        # Existing engine discovers identities only with elevation, then checks
        # ALL of them under caller access before any values are disclosed.
        rows = self.env['gt.allocation.reporting.engine']._complete(model, domain)
        if len(rows) > limit:
            raise ValidationError(_('Reporting exceeds its record limit. Select a product, warehouse or narrower date range.'))
        return rows

    def _domain(self, values):
        domain = [('company_id', '=', values['company_id'].id)]
        for key in ('warehouse_id', 'product_id', 'policy_id'):
            if values[key]:
                domain.append((key, '=', values[key].id))
        if values['category_id']:
            domain.append(('product_id.categ_id', 'child_of', values['category_id'].id))
        return domain

    def _report_dimensions(self, batches):
        for records in (batches.product_id, batches.product_uom_id, batches.warehouse_id, batches.policy_id):
            if not records.has_access('read'):
                raise AccessError(_('Full read access to the selected reporting dimensions is required.'))

    def _history(self, values):
        domain = self._domain(values)
        if values.get('state'):
            domain.append(('state', '=', values['state']))
        if values.get('strategy'):
            domain.append(('strategy_snapshot', '=', values['strategy']))
        # Calendar dates interpreted in requesting user's timezone by native helper.
        import pytz
        from datetime import datetime, time
        tz = pytz.timezone(self.env.user.tz or 'UTC')
        start = tz.localize(datetime.combine(values['date_from'], time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        end = tz.localize(datetime.combine(values['date_to']+timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        dated = ['|'] * 7
        for field in ('allocation_timestamp', 'approved_at', 'applied_at', 'submitted_at', 'stale_at', 'rejected_at', 'cancelled_at', 'closed_at'):
            dated += ['&', (field, '>=', start), (field, '<', end)]
        batches = self._complete('gt.allocation.batch', domain + dated)
        self._report_dimensions(batches)
        line_domain = [('batch_id', 'in', batches.ids)]
        if values['customer_id']:
            line_domain.append(('commercial_partner_id', '=', values['customer_id'].id))
        lines_by_batch = defaultdict(list)
        for line in self._complete('gt.allocation.line', line_domain):
            if not self._historical_priority(line, values):
                continue
            lines_by_batch[line.batch_id.id].append(line.id)
        result, trend = [], defaultdict(Counter)
        for batch in batches:
            lines = self.env['gt.allocation.line'].browse(lines_by_batch[batch.id])
            if not lines:
                continue
            activity = {key: bool(batch[key] and start <= batch[key] < end) for key in
                        ('allocation_timestamp', 'approved_at', 'applied_at', 'submitted_at', 'stale_at', 'rejected_at', 'cancelled_at', 'closed_at')}
            verified = batch.execution_status in ('applied', 'attention', 'closed') and bool(batch.execution_reference)
            for field, label in [('submitted_at', 'submitted'), ('approved_at', 'approved'), ('applied_at', 'applied'), ('stale_at', 'stale')]:
                if activity[field] and (field != 'applied_at' or verified):
                    date = fields.Datetime.context_timestamp(self, batch[field]).date().isoformat()
                    trend[date][label] += 1
            result.append(dict(id=batch.id, reference=batch.name, company=batch.company_id.display_name,
                warehouse=batch.warehouse_id.display_name, product=batch.product_id.display_name,
                product_id=batch.product_id.id, uom=batch.product_uom_id.display_name, uom_id=batch.product_uom_id.id,
                policy=batch.policy_id.display_name, revision=batch.policy_revision_snapshot, strategy=batch.strategy_snapshot,
                state=batch.state, requested_by=batch.requested_by.display_name, approved_by=batch.approved_by.display_name,
                applied_by=batch.applied_by.display_name, simulation_at=str(batch.allocation_timestamp or ''),
                approved_at=str(batch.approved_at or ''), applied_at=str(batch.applied_at or ''),
                proposed=sum(lines.mapped('proposed_qty')) if activity['allocation_timestamp'] else 0,
                reviewed=sum(lines.mapped('reviewed_qty')),
                approved=sum(lines.mapped('approved_qty')) if activity['approved_at'] else 0,
                applied=sum(lines.mapped('actual_reserved_qty')) if activity['applied_at'] and verified else 0,
                execution_approved=sum(lines.mapped('approved_qty')) if activity['applied_at'] and verified else 0,
                unapplied_approval=batch.state == 'approved',
                overridden_lines=len(lines.filtered(lambda line: line.override_reason)),
                override_difference=sum(line.reviewed_qty-line.proposed_qty for line in lines),
                approved_activity=activity['approved_at'],
                simulated_activity=activity['allocation_timestamp'],
                rejected_activity=activity['rejected_at'], closed_activity=activity['closed_at'], stale_activity=activity['stale_at'],
                proposal_coverage=ratio(sum(lines.mapped('proposed_qty')), sum(lines.mapped('eligible_unmet_demand_snapshot'))),
                approval_coverage=ratio(sum(lines.mapped('approved_qty')), sum(lines.mapped('eligible_unmet_demand_snapshot'))),
                approval_hours=(batch.approved_at-batch.submitted_at).total_seconds()/3600 if batch.approved_at and batch.submitted_at else None,
                execution_hours=(batch.applied_at-batch.approved_at).total_seconds()/3600 if verified and batch.applied_at and batch.approved_at else None))
        return result, [dict(date=day, **counts) for day, counts in sorted(trend.items())]

    def _historical_priority(self, line, values):
        """Use immutable original identities, including after a priority rename."""
        if not values['priority_id']:
            return True
        original = (line.batch_id.source_snapshot or {}).get('priorities', [])
        return any(partner == line.commercial_partner_id.id and priority == values['priority_id'].id
                   for partner, priority, sequence, active in original)

    def _live(self, values):
        scopes = self._complete('gt.allocation.scope', self._domain(values) + [('state', '=', 'active')], 100)
        summaries, customers, pending, diagnostics = [], [], [], []
        seen_moves, seen_locations = set(), set()
        for scope in scopes:
            warehouse, product = scope.warehouse_id, scope.product_id
            # Strategy applies to scope selection; customer/priority only to customer
            # analysis, never to the physical pool or full-scope shortage.
            if values.get('strategy') and scope.policy_id.strategy != values['strategy']:
                continue
            try:
                calculation = self.env['gt.allocation.reporting.engine'].with_company(values['company_id'])._collect(values['company_id'], warehouse, product)
                if len(calculation['rows']) + len(seen_moves) > LIMIT:
                    raise ValidationError(_('Live reporting exceeds 5,000 native moves. Select a product or warehouse.'))
                locations = {(product.id, location) for location in calculation['locations']}
                move_ids = {row['id'] if 'id' in row else row['move'] for row in calculation['rows']}
                if locations & seen_locations or move_ids & seen_moves:
                    raise ValidationError(_('Overlapping stock or demand scope requires review.'))
                seen_locations |= locations
                seen_moves |= move_ids
                native_moves = self.env['stock.move'].browse(list(move_ids))
                holds = native_moves.gt_allocation_hold_id
                holds.check_access('read')
                self._complete('stock.move', [('gt_allocation_hold_id', 'in', holds.ids)])
                grants = self._complete('gt.allocation.entitlement', [('hold_id', 'in', holds.ids)])
                grant_batches = defaultdict(set)
                for grant in grants:
                    grant_batches[grant.hold_id.id].add(grant.batch_id.name)
                if any(hold.product_id.uom_id.compare(hold._reserved(), hold._authorization()) > 0 for hold in holds):
                    raise ValidationError(_('Native reservation exceeds current authorization. Use controlled manager reconciliation before treating this scope as operational.'))
                protected = {hold.id: min(hold._reserved(), hold._protected_remaining()) for hold in holds}
                row = dict(id=scope.id, company=values['company_id'].display_name, warehouse=warehouse.display_name,
                    warehouse_id=warehouse.id, product=product.display_name, product_id=product.id,
                    reference=product.default_code or '', category=product.categ_id.display_name,
                    uom=product.uom_id.display_name, uom_id=product.uom_id.id, policy=calculation['policy'].display_name,
                    revision=calculation['policy'].revision, strategy=calculation['policy'].strategy,
                    physical=float(calculation['physical']), pool_reservations=float(calculation['protected']),
                    available=float(calculation['pool']), outstanding=float(calculation['outstanding']),
                    reserved=float(calculation['reserved']), pending=float(calculation['unmet']), shortage=float(calculation['shortage']),
                    coverage=ratio(calculation['reserved'], calculation['outstanding']),
                    customers=len(calculation['customers']), orders=len({r['order'] for r in calculation['rows']}),
                    customer_ids=[c['partner'] for c in calculation['customers']],
                    order_ids=list({r['order'] for r in calculation['rows']}),
                    earliest=min((r['scheduled'] for r in calculation['rows'] if r['scheduled']), default=''),
                    protected=sum(protected.values()), move_ids=sorted(move_ids))
                row.update(excluded_demand_count=len(calculation['exclusions']),
                    diagnostic_reason='; '.join(sorted({item['code'] for item in calculation['exclusions']})),
                    excluded_stock=float(calculation['excluded_physical']),
                    stock_exclusion_reasons='; '.join(sorted({code for item in calculation['stock_exclusions'] for code in item['codes']})))
                row['reserved_move_ids'] = [r['move'] for r in calculation['rows'] if r['reserved'] > 0]
                row['protected_move_ids'] = [r['move'] for r in calculation['rows'] if r['reserved'] > 0 and
                    (not self.env['stock.move'].browse(r['move']).gt_allocation_hold_id or
                     protected.get(self.env['stock.move'].browse(r['move']).gt_allocation_hold_id.id, 0) > 0)]
                row['pending_move_ids'] = [r['move'] for r in calculation['rows'] if r['unmet'] > 0]
                row['quant_ids'] = [q[0] for q in calculation['source']['quants'] if q[1] in calculation['locations'] and not any(q[4:7])]
                row['requires_review'] = any(hold.attention or hold.product_id.uom_id.compare(hold._reserved(), hold.last_native_reserved) < 0 for hold in holds)
                summaries.append(row)
                by_customer = {c['partner']: c for c in calculation['customers']}
                for partner_id, customer in by_customer.items():
                    partner = self.env['res.partner'].browse(partner_id)
                    if values['customer_id'] and partner != values['customer_id']:
                        continue
                    if values['priority_id'] and partner.with_company(values['company_id']).allocation_priority_id != values['priority_id']:
                        continue
                    moves = native_moves.filtered(lambda m: m.sale_line_id.order_id.partner_id.commercial_partner_id == partner)
                    own_holds = moves.gt_allocation_hold_id
                    own_grants = grants.filtered(lambda g: g.hold_id in own_holds)
                    protected_qty = sum(protected.get(h.id, 0) for h in own_holds)
                    # Before enrollment, native reservation is protected coverage.
                    protected_qty += sum(float(r['reserved']) for r in customer['rows'] if not self.env['stock.move'].browse(r['move']).gt_allocation_hold_id)
                    customers.append(dict(id=f'{scope.id}:{partner_id}', scope_id=scope.id, customer_id=partner_id,
                        customer=partner.display_name, company=row['company'], warehouse=row['warehouse'], product=row['product'],
                        product_id=product.id, uom=row['uom'], priority=customer['rows'][0]['priority_name'], quota=float(customer['quota']),
                        outstanding=float(customer['outstanding']), reserved=float(customer['reserved']),
                        protected=protected_qty, managed=max(0, float(customer['reserved'])-protected_qty),
                        pending=float(customer['unmet']), coverage=ratio(customer['reserved'], customer['outstanding']),
                        orders=customer['order_count'], earliest=customer['scheduled'] or '',
                        batches=', '.join(own_grants.batch_id.mapped('name')), delivered=sum(own_grants.mapped('consumed_qty')),
                        actions=[dict(label=_('Sales Orders'), action=self._action('sale.order', moves.sale_line_id.order_id.ids)),
                            dict(label=_('Sales Order Lines'), action=self._action('sale.order.line', moves.sale_line_id.ids)),
                            dict(label=_('Delivery Orders'), action=self._action('stock.picking', moves.picking_id.ids)),
                            dict(label=_('Applied Allocations'), action=self._action('gt.allocation.batch', own_grants.batch_id.ids)),
                            dict(label=_('Current Entitlements'), action=self._action('gt.allocation.entitlement', own_grants.ids))],
                        move_ids=moves.ids, order_ids=moves.sale_line_id.order_id.ids, picking_ids=moves.picking_id.ids))
                    for source in customer['rows']:
                        move = self.env['stock.move'].browse(source['move'])
                        scheduled = move.picking_id.scheduled_date
                        pending.append(dict(id=move.id, company=row['company'], warehouse=row['warehouse'], product=row['product'],
                            uom=row['uom'], customer=partner.display_name, priority=customer['rows'][0]['priority_name'],
                            order=move.sale_line_id.order_id.name, picking=move.picking_id.name,
                            scheduled=str(scheduled or ''), overdue=bool(scheduled and scheduled < fields.Datetime.now()),
                            outstanding=float(source['outstanding']), reserved=float(source['reserved']), pending=float(source['unmet']),
                            hold=bool(move.gt_allocation_hold_id), reason=move.gt_allocation_hold_id.attention or '',
                            priority_sequence=source['priority'],
                            batches=', '.join(sorted(grant_batches[move.gt_allocation_hold_id.id])),
                            allocation_status=_('Managed') if move.gt_allocation_hold_id else _('Awaiting Allocation'),
                            normal_candidate=float(calculation['pool']) >= float(calculation['unmet']) and not any(h.attention for h in holds)))
            except AccessError:
                diagnostics.append(dict(scope_id=scope.id, product=product.display_name,
                    reason=_('Unavailable: full native stock, sales and allocation source access is required.')))
            except ValidationError as exc:
                diagnostics.append(dict(scope_id=scope.id, product=product.display_name, reason=str(exc)))
        if len(pending) > LIMIT:
            raise ValidationError(_('Pending demand exceeds 5,000 rows; select a product or warehouse.'))
        return summaries, customers, pending, diagnostics

    def _reconciliation(self, batches, values):
        self._report_dimensions(batches)
        grants = self._complete('gt.allocation.entitlement', [('batch_id', 'in', batches.ids)])
        holds = grants.hold_id
        holds.check_access('read')
        # Verify entire lineage before calling native counters; no sudo compute.
        self._complete('stock.move', [('gt_allocation_hold_id', 'in', holds.ids)])
        self._complete('stock.move.line', [('move_id.gt_allocation_hold_id', 'in', holds.ids)])
        all_grants = self._complete('gt.allocation.entitlement', [('hold_id', 'in', holds.ids)])
        by_hold = defaultdict(list)
        for grant in all_grants.sorted('id'):
            by_hold[grant.hold_id.id].append(grant)
        current = {}
        for hold in holds:
            available = max(0, hold._reserved()-hold._protected_remaining())
            for grant in by_hold[hold.id]:
                balance = max(0, grant.applied_qty-grant.consumed_qty-grant.released_qty-grant.cancelled_qty)
                current[grant.id] = min(balance, available)
                available -= current[grant.id]
        rows = []
        for grant in grants:
            hold, batch, line = grant.hold_id, grant.batch_id, grant.line_id
            partner = hold.commercial_partner_id
            partner.check_access('read')
            if values['customer_id'] and partner != values['customer_id']:
                continue
            remaining = max(0, grant.applied_qty-grant.consumed_qty-grant.released_qty-grant.cancelled_qty)
            reserved = hold._reserved()
            excess = hold.product_id.uom_id.compare(reserved, hold._authorization()) > 0
            unexplained = (excess or hold.product_id.uom_id.compare(reserved, hold.last_native_reserved) < 0 or
                ('Unexplained native reservation reduction' in (hold.attention or '') and
                 hold.product_id.uom_id.compare(reserved, hold._authorization()) < 0))
            if batch.state == 'closed':
                status_code, status = 'closed', _('Closed')
            elif unexplained:
                status_code, status = 'drift', _('Reservation Drift')
            elif hold.attention:
                status_code, status = 'review', _('Requires Review')
            elif not remaining:
                status_code, status = 'exhausted', _('Authorization Exhausted')
            elif hold.product_id.uom_id.compare(current.get(grant.id, 0), remaining) < 0:
                status_code, status = 'pending', _('Pending Fulfillment')
            else:
                status_code, status = 'reconciled', _('Reconciled')
            rows.append(dict(id=grant.id, reference=batch.name, execution=grant.execution_reference,
                company=batch.company_id.display_name, warehouse=batch.warehouse_id.display_name,
                product=batch.product_id.display_name, uom=batch.product_uom_id.display_name,
                customer=partner.display_name, order=line.sale_order_id.name, picking=line.picking_id.name,
                original_move=hold.root_move_id.id, current_moves=', '.join(str(m.id) for m in hold.move_ids if m.state not in ('done', 'cancel')),
                approved=line.approved_qty, applied=grant.applied_qty, reserved=current.get(grant.id, 0),
                delivered=grant.consumed_qty, released=grant.released_qty, cancelled=grant.cancelled_qty,
                remaining=remaining, status=status, status_code=status_code,
                reason=hold.attention or (_('Native reservation exceeds current authorization; use controlled manager reconciliation.') if excess else ''), batch_id=batch.id,
                scope_id=hold.scope_id.id))
        return rows

    @api.model
    def dashboard(self, filters=None):
        values = self._filters({} if filters is None else filters)
        service = self.with_company(values['company_id'])
        live, customers, pending, diagnostics = service._live(values)
        history, trend = service._history(values)
        domain = service._domain(values)
        batches = service._complete('gt.allocation.batch', domain)
        all_batches = batches
        if values.get('strategy'):
            batches = batches.filtered(lambda b: b.strategy_snapshot == values['strategy'])
        if values.get('state'):
            batches = batches.filtered(lambda b: b.state == values['state'])
        exceptions = service._complete('gt.allocation.exception', [('batch_id', 'in', batches.ids)])
        exception_counts = Counter((e.batch_id.warehouse_id.id, e.batch_id.product_id.id) for e in exceptions if not e.resolved and e.severity == 'blocking')
        for row in live:
            row['blocking_exceptions'] = exception_counts[(row['warehouse_id'], row['product_id'])]
        queue_definitions = [
            ('submitted', _('Awaiting Manager Approval'), _('Review the proposal and approve or reject.')),
            ('approved', _('Approved but Not Applied'), _('Open the batch and confirm controlled Apply.')),
            ('stale', _('Stale Allocation Proposals'), _('Generate a replacement simulation.'))]
        queues = []
        for state, label, advice in queue_definitions:
            records = batches.filtered(lambda b: b.state == state)
            oldest = min((value for value in records.mapped({'submitted': 'submitted_at', 'approved': 'approved_at', 'stale': 'stale_at'}[state]) if value), default=False)
            queues.append(dict(key=state, label=label, count=len(records), advice=advice,
                oldest=str(oldest or ''), age_hours=(fields.Datetime.now()-oldest).total_seconds()/3600 if oldest else None,
                responsible=', '.join(records.requested_by.mapped('display_name')[:5]),
                action=service._action('gt.allocation.batch', records.ids)))
        unresolved = exceptions.filtered(lambda e: not e.resolved and e.severity == 'blocking')
        queues.append(dict(key='blocking', label=_('Blocking Exceptions'), count=len(unresolved),
            advice=_('Resolve the underlying condition through its controlled workflow.'), oldest='',
            action=service._action('gt.allocation.exception', unresolved.ids)))
        reconciliation = service._reconciliation(batches, values)
        unavailable_scopes = {row['scope_id']: row['reason'] for row in diagnostics}
        for row in reconciliation:
            if row['scope_id'] in unavailable_scopes and row['status_code'] != 'closed':
                row.update(status_code='review', status=_('Requires Review'), reason=unavailable_scopes[row['scope_id']])
        queues.append(dict(key='calculation', label=_('Stock or Configuration Review'), count=len(diagnostics),
            advice=_('Restore supported configuration or reconcile native stock through the existing manager workflow.'),
            oldest='', action=service._action('gt.allocation.scope', list(unavailable_scopes))))
        drift_ids = list({row['batch_id'] for row in reconciliation if row['status_code'] == 'drift'})
        queues.append(dict(key='drift', label=_('Reservation Drift Cases'), count=len(drift_ids),
            advice=_('Review native reservations and existing entitlement reconciliation.'), oldest='',
            action=service._action('gt.allocation.batch', drift_ids)))
        active_pools = {(batch.warehouse_id.id, batch.product_id.id) for batch in all_batches if batch.state in ('simulated', 'submitted', 'approved')}
        for key, label, records, advice in [
                ('new', _('Managed Demand Requiring Allocation Review'),
                    [row for row in live if row['shortage'] > 0 and (row['warehouse_id'], row['product_id']) not in active_pools],
                    _('Analyze the full scope and generate a new simulation.')),
                ('normal', _('Normal-stock Release Review Candidates'),
                    [row for row in live if row['pending'] > 0 and row['available'] >= row['pending'] and not row['requires_review'] and not row['blocking_exceptions'] and (row['warehouse_id'], row['product_id']) not in active_pools],
                    _('Open the managed scope and review the separate normal-stock confirmation.'))]:
            queues.append(dict(key=key, label=label, count=len(records) if not diagnostics else None, advice=advice,
                oldest='', action=service._action('gt.allocation.scope', [row['id'] for row in records])))
        for key, label, records, advice in [
                ('failed', _('Failed Execution Cases'), batches.filtered(lambda b: b.execution_status == 'blocked'), _('Review execution exceptions before retrying Apply.')),
                ('reconcile', _('Pending Reconciliation'), batches.filtered(lambda b: b.execution_status == 'attention'), _('Open the existing manager reconciliation workflow.')),
                ('closure', _('Closure Eligible Allocations'), batches.filtered(lambda b: b.state == 'applied' and
                    not any(g.remaining_qty for g in b.entitlement_ids) and not any(b.entitlement_ids.hold_id.mapped('attention')) and
                    not b.exception_ids.filtered(lambda e: not e.resolved and e.severity == 'blocking') and
                    all(row['status_code'] not in ('drift', 'review', 'pending') for row in reconciliation if row['batch_id'] == b.id)),
                    _('Confirm closure through the existing manager action; eligibility is revalidated.'))]:
            queues.append(dict(key=key, label=label, count=len(records), advice=advice, oldest='', action=service._action('gt.allocation.batch', records.ids)))
        product_ids = {r['product_id'] for r in live}
        # No mixed-product quantity card, even when UoM display labels match.
        quantity = None
        if len(product_ids) == 1 and not diagnostics:
            quantity = {key: sum(r[key] for r in live) for key in ('outstanding', 'reserved', 'pending', 'available', 'shortage', 'protected', 'pool_reservations')}
            quantity.update(uom=live[0]['uom'], coverage=ratio(quantity['reserved'], quantity['outstanding']))
        historic_groups = defaultdict(lambda: dict(proposed=0, approved=0, applied=0, execution_approved=0))
        for row in history:
            group = historic_groups[(row['product_id'], row['uom_id'])]
            group.update(product=row['product'], uom=row['uom'], product_id=row['product_id'], uom_id=row['uom_id'])
            for key in ('proposed', 'approved', 'applied', 'execution_approved'):
                group[key] += row[key]
        for group in historic_groups.values():
            group['accuracy'] = ratio(group['applied'], group['execution_approved'])
        workflow = Counter(batches.mapped('state'))
        approved_count = sum(row['approved_activity'] for row in history)
        override_count = sum(bool(row['overridden_lines']) and row['approved_activity'] for row in history)
        priority_groups = defaultdict(set)
        for row in customers:
            priority_groups[row['priority']].add(row['customer_id'])
        payload = dict(company_id=values['company_id'].id, company=values['company_id'].display_name,
            date_from=values['date_from'].isoformat(), date_to=values['date_to'].isoformat(),
            refreshed_at=fields.Datetime.to_string(fields.Datetime.now()), live=live, customers=customers, pending=pending,
            historical_counts=dict(approved_batches=approved_count, overridden_batches=override_count,
                released_authorization=None,
                override_rate=ratio(override_count, approved_count), rejected_batches=sum(row['rejected_activity'] for row in history),
                closed_batches=sum(row['closed_activity'] for row in history), stale_batches=sum(row['stale_activity'] for row in history)),
            diagnostics=diagnostics, history=history, trend=trend, historical_groups=list(historic_groups.values()),
            reconciliation=reconciliation,
            workflow=[dict(state=state, label=_(label), count=workflow[state], action=service._action('gt.allocation.batch', batches.filtered(lambda b: b.state == state).ids)) for state, label in STATES], queues=queues,
            counts=dict(managed_products=len(product_ids) if not diagnostics else None,
                shortage_products=len({r['product_id'] for r in live if r['shortage'] > 0}) if not diagnostics else None,
                shortage_cases=sum(r['shortage'] > 0 for r in live) if not diagnostics else None,
                customers=len({partner for r in live for partner in r['customer_ids']}) if not diagnostics else None,
                orders=len({order for r in live for order in r['order_ids']}) if not diagnostics else None),
            priority_groups=[dict(priority=key, customers=len(ids)) for key, ids in sorted(priority_groups.items())],
            actions=dict(products=service._action('product.product', sorted(product_ids)),
                shortages=service._action('gt.allocation.scope', [r['id'] for r in live if r['shortage'] > 0]),
                customers=service._action('res.partner', list({partner for r in live for partner in r['customer_ids']})),
                orders=service._action('sale.order', list({order for r in live for order in r['order_ids']})),
                demand=service._action('stock.move', sorted(seen for r in live for seen in r['move_ids'])),
                reserved=service._action('stock.move', [move for r in live for move in r['reserved_move_ids']]),
                protected=service._action('stock.move', [move for r in live for move in r['protected_move_ids']]),
                pending=service._action('stock.move', [move for r in live for move in r['pending_move_ids']]),
                stock=service._action('stock.quant', [quant for r in live for quant in r['quant_ids']])),
            quantities=quantity, exceptions=[dict(id=e.id, code=e.code, severity=e.severity, description=e.description,
                company=e.company_id.display_name, warehouse=e.batch_id.warehouse_id.display_name,
                product=e.batch_id.product_id.display_name, uom=e.batch_id.product_uom_id.display_name,
                reference=e.batch_id.name, detected=str(e.detected_at), resolved=e.resolved, advice=e.corrective_action or '') for e in exceptions],
            can_simulate=self.env.user.has_group(PREFIX+'group_user') or self.env.user.has_group(PREFIX+'group_manager'))
        return service._details(payload, values, batches, exceptions)

    def _details(self, data, values, batches, exceptions):
        """Presentation metadata only; never run a correction from a read."""
        now = fields.Datetime.now()
        manager = self.env.user.has_group(PREFIX+'group_manager')
        for queue in data['queues']:
            ids = queue['action']['domain'][0][2]
            model = queue['action']['res_model']
            records = self.env[model].browse(ids)
            if model == 'gt.allocation.batch':
                event_type = {'failed': 'execution_blocked', 'drift': 'reservation_discrepancy', 'reconcile': 'reservation_discrepancy'}.get(queue['key'])
                dates = records.event_ids.filtered(lambda event: event.event_type == event_type).mapped('event_timestamp') if event_type else []
                owners = (records.company_id.allocation_reviewer_id if manager else self.env['res.users']) if queue['key'] != 'stale' else records.requested_by
                warehouses, products = records.warehouse_id, records.product_id
            elif model == 'gt.allocation.exception':
                dates, owners = records.mapped('detected_at'), records.company_id.allocation_reviewer_id if manager else self.env['res.users']
                warehouses, products = records.batch_id.warehouse_id, records.batch_id.product_id
            else:
                # Current eligibility has no recorded onset. Scope creation time
                # is not the age of a shortage or normal-stock condition.
                dates, owners = [], records.company_id.allocation_reviewer_id if manager else self.env['res.users']
                warehouses, products = records.warehouse_id, records.product_id
            oldest = min((date for date in dates if date), default=None)
            queue.setdefault('oldest', '')
            if not queue['oldest'] and oldest:
                queue['oldest'] = fields.Datetime.to_string(oldest)
            queue['age_hours'] = (now-fields.Datetime.to_datetime(queue['oldest'])).total_seconds()/3600 if queue['oldest'] else None
            queue['responsible'] = (_('No pending records') if not records else ', '.join(owners.mapped('display_name')) or (_('Unassigned — configure the company allocation reviewer') if manager else _('Allocation Manager — assignment visible to managers')))
            queue['scope'] = ', '.join(warehouses.mapped('display_name')[:3]+products.mapped('display_name')[:3])
        by_scope = {row['id']: row for row in data['live']}
        for row in data['live']:
            row['calculated_at'] = data['refreshed_at']
        for row in data['customers']:
            scope = by_scope[row['scope_id']]
            row['exceptions'] = scope['blocking_exceptions']
        for group in data['priority_groups']:
            members = [row for row in data['customers'] if row['priority'] == group['priority']]
            group['pending_cases'] = sum(row['pending'] > 0 for row in members)
            group['coverage'] = ratio(sum(row['reserved'] for row in members), sum(row['outstanding'] for row in members)) if len({row['product_id'] for row in members}) == 1 else None
        scope_pairs = {(row['warehouse'], row['product']): row for row in data['live']}
        normal_ids = next(queue['action']['domain'][0][2] for queue in data['queues'] if queue['key'] == 'normal')
        for row in data['pending']:
            scope = scope_pairs[(row['warehouse'], row['product'])]
            row['normal_candidate'] = scope['id'] in normal_ids and not data['diagnostics']
        for group in data['historical_groups']:
            group['action'] = self._action('gt.allocation.batch', [row['id'] for row in data['history']
                if row['product_id'] == group['product_id'] and row['uom_id'] == group['uom_id']])
        for row, exception in zip(data['exceptions'], exceptions):
            row.update(age_hours=(now-exception.detected_at).total_seconds()/3600,
                       expected=exception.expected_quantity, actual=exception.actual_quantity,
                       native_move=exception.stock_move_id.display_name or '',
                       responsible=(exception.company_id.allocation_reviewer_id.display_name or _('Unassigned')) if manager else _('Allocation Manager'))
        data['historical_counts']['simulated_batches'] = sum(row['simulated_activity'] for row in data['history'])
        data['workflow_counts'] = {row['state']: row['count'] for row in data['workflow']}
        data['historical_actions'] = {key: self._action('gt.allocation.batch', [row['id'] for row in data['history'] if condition(row)])
            for key, condition in {
                'approved_batches': lambda r: r['approved_activity'],
                'overridden_batches': lambda r: r['approved_activity'] and r['overridden_lines'],
                'override_rate': lambda r: r['approved_activity'],
                'rejected_batches': lambda r: r['rejected_activity'],
                'closed_batches': lambda r: r['closed_activity'],
                'simulated_batches': lambda r: r['simulated_activity'],
            }.items()}
        data['released_groups'] = self._release_activity(values)
        # Scope._audit stores its event on the earliest batch when one exists.
        # Its explicit scope_id payload distinguishes it from duplicate batch
        # confirmation evidence. Do not sum both event streams.
        return data

    def _release_activity(self, values):
        import pytz
        from datetime import datetime, time
        tz = pytz.timezone(self.env.user.tz or 'UTC')
        start = tz.localize(datetime.combine(values['date_from'], time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        end = tz.localize(datetime.combine(values['date_to']+timedelta(days=1), time.min)).astimezone(pytz.UTC).replace(tzinfo=None)
        scopes = self._complete('gt.allocation.scope', self._domain(values))
        if values.get('strategy'):
            scopes = scopes.filtered(lambda s: s.policy_id.strategy == values['strategy'])
        events = self._complete('gt.allocation.event', [('scope_id', 'in', scopes.ids),
            ('event_type', '=', 'reservation_release'), ('event_timestamp', '>=', start), ('event_timestamp', '<', end)])
        groups = {}
        for event in events:
            scope = event.scope_id
            scope.product_id.check_access('read')
            old, new = event.old_values or {}, event.new_values or {}
            if event.batch_id and new.get('scope_id') != scope.id:
                continue
            quantity = new.get('actual_native_release')
            if quantity is None and 'authorization' in old and 'authorization' in new:
                quantity = max(0, old['authorization']-new['authorization'])
            if quantity is None:
                continue
            key = (scope.product_id.id, scope.product_id.uom_id.id)
            group = groups.setdefault(key, dict(product=scope.product_id.display_name, uom=scope.product_id.uom_id.display_name,
                product_id=scope.product_id.id, uom_id=scope.product_id.uom_id.id,
                released=0, event_ids=[]))
            group['released'] += quantity
            group['event_ids'].append(event.id)
        for group in groups.values():
            group['action'] = self._action('gt.allocation.event', group.pop('event_ids'))
        return list(groups.values())

    def _action(self, model, ids):
        return dict(type='ir.actions.act_window', name=_('Allocation Analysis'), res_model=model,
                    view_mode='list,form', views=[(False, 'list'), (False, 'form')], domain=[('id', 'in', ids)],
                    context={'allowed_company_ids': [self.env.company.id]})

    @api.model
    def export_csv(self, dataset, filters=None):
        columns = {
            'live': [('company', _('Company')), ('warehouse', _('Warehouse')), ('product', _('Product')), ('uom', _('UoM')), ('outstanding', _('Live Outstanding Demand')), ('reserved', _('Live Native Reservation')), ('available', _('Live Unreserved Stock')), ('shortage', _('Live Shortage'))],
            'customers': [('company', _('Company')), ('warehouse', _('Warehouse')), ('customer', _('Customer')), ('product', _('Product')), ('uom', _('UoM')), ('outstanding', _('Live Outstanding Demand')), ('reserved', _('Live Reservation')), ('pending', _('Live Pending Demand')), ('coverage', _('Reservation Coverage %'))],
            'history': [('company', _('Company')), ('warehouse', _('Warehouse')), ('reference', _('Allocation')), ('product', _('Product')), ('uom', _('Snapshot UoM')), ('state', _('State')), ('proposed', _('Simulation Activity Quantity')), ('approved', _('Approval Activity Quantity')), ('applied', _('Successful Execution Activity Quantity'))],
            'exceptions': [('company', _('Company')), ('warehouse', _('Warehouse')), ('reference', _('Allocation')), ('product', _('Product')), ('uom', _('UoM')), ('code', _('Code')), ('severity', _('Severity')), ('description', _('Description')), ('resolved', _('Resolved'))],
            'reconciliation': [('company', _('Company')), ('warehouse', _('Warehouse')), ('reference', _('Allocation')), ('execution', _('Execution')), ('customer', _('Customer')), ('product', _('Product')), ('uom', _('Snapshot UoM')), ('applied', _('Historical Applied')), ('reserved', _('Current Managed Reservation')), ('delivered', _('Attributed Delivered')), ('released', _('Released Authorization')), ('cancelled', _('Cancelled Authorization')), ('remaining', _('Remaining Authorization')), ('status', _('Status'))],
            'lines': [('company', _('Company')), ('warehouse', _('Warehouse')), ('reference', _('Allocation')), ('customer', _('Customer')), ('product', _('Product')), ('uom', _('Snapshot UoM')), ('order', _('Sales Order')), ('priority', _('Historical Priority')), ('quota', _('Historical Quota %')), ('proposed', _('Original Proposed Snapshot')), ('approved', _('Approved Snapshot')), ('applied', _('Verified Historical Applied Snapshot'))],
        }
        if not isinstance(dataset, str) or dataset not in columns:
            raise ValidationError(_('Unsupported export dataset.'))
        data = self.dashboard(filters)
        if data['diagnostics'] and dataset in ('live', 'customers'):
            raise ValidationError(_('Resolve unavailable reporting scopes before exporting live data.'))
        if dataset == 'lines':
            values = self._filters(filters or {})
            lines = self._complete('gt.allocation.line', [('batch_id', 'in', [row['id'] for row in data['history']])])
            if values['customer_id']:
                lines = lines.filtered(lambda line: line.commercial_partner_id == values['customer_id'])
            if values['priority_id']:
                lines = lines.filtered(lambda line: self._historical_priority(line, values))
            rows = [dict(company=line.company_id.display_name, warehouse=line.batch_id.warehouse_id.display_name,
                reference=line.batch_id.name, customer=line.commercial_partner_id.display_name, product=line.product_id.display_name,
                uom=line.product_uom_id.display_name, order=line.sale_order_id.name, priority=line.customer_priority_snapshot,
                quota=line.quota_percentage_snapshot, proposed=line.proposed_qty, approved=line.approved_qty,
                applied=line.actual_reserved_qty) for line in lines]
        else:
            rows = data[dataset]
        if len(rows) > LIMIT:
            raise ValidationError(_('Export is limited to 5,000 rows. Narrow the filters.'))
        output = io.StringIO(newline='')
        writer = csv.writer(output)
        writer.writerow([label for key, label in columns[dataset]])
        for row in rows:
            writer.writerow([csv_cell(row.get(key, '')) for key, label in columns[dataset]])
        return dict(filename='shortage_%s.csv' % dataset, content='\ufeff'+output.getvalue(), rows=len(rows))

    @api.model
    def customer_report_action(self, filters):
        values = self._filters(filters)
        if not values['customer_id']:
            raise ValidationError(_('Select one commercial customer for the internal statement.'))
        return self.env.ref(PREFIX+'action_customer_pdf').with_company(values['company_id']).report_action([], data={'filters': filters})
