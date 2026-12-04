# Copyright 2026 Golok Technology
from decimal import Decimal, DecimalException
from math import lcm
from fractions import Fraction

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import SQL
from odoo.tools.translate import _lt
from ..services.calculation import VERSION, calculate, canonical, fingerprint, number as _number


def number(value):
    """Translate pure numeric validation at the native-source boundary."""
    try:
        return _number(value)
    except ValueError as exc:
        raise ValidationError(_lt('Invalid stock or demand quantity: %s. Reconcile the source record before calculating.', str(exc))) from exc


class AllocationEngine(models.AbstractModel):
    _name = 'gt.allocation.engine'
    _description = 'Read Only Shortage Calculation Service'

    def _authorize(self, company):
        user = self.env.user
        if not (user.has_group('gt_shortage_allocation_rules.group_user') or user.has_group('gt_shortage_allocation_rules.group_manager')):
            raise AccessError(_('Allocation calculation requires an Allocation User or Manager.'))
        if company not in self.env.companies or company not in user.company_ids:
            raise AccessError(_('Select an authorized company.'))

    def _complete(self, model, domain):
        """Elevation retrieves bounded identities only; caller ACL/rules must cover all.

        Never calculate or disclose hidden records. Deliberately generic error.
        """
        records = self.env[model].sudo().with_context(active_test=False).search(domain, order='id', limit=20001)
        if len(records) > 20000:
            raise ValidationError(_('Allocation scope exceeds 20,000 records; narrow the scope.'))
        result = self.env[model].browse(records.ids)
        if not result.has_access('read'):
            raise AccessError(_('Full read access to the required allocation scope is required. Ask an administrator to review source permissions.'))
        return result

    def _policy(self, company, warehouse, product):
        # Policy dates use the company partner timezone, independent of operator timezone.
        today = fields.Date.context_today(self.with_context(tz=company.partner_id.tz or 'UTC'))
        policies = self._complete('gt.allocation.policy', [('company_id', '=', company.id), ('warehouse_id', '=', warehouse.id),
            ('product_id', '=', product.id), ('active', '=', True), ('status', '=', 'enabled'),
            ('effective_start', '<=', today), '|', ('effective_end', '=', False), ('effective_end', '>=', today)])
        if len(policies) != 1:
            raise ValidationError(_('Exactly one enabled, effective allocation policy is required for this company, warehouse and product.'))
        return policies

    def _scope(self, company, warehouse):
        warehouse.check_access('read')
        op, root = warehouse.out_type_id, warehouse.lot_stock_id
        op.check_access('read')
        if (warehouse.company_id != company or warehouse.delivery_steps != 'ship_only' or not op.active or
                op.company_id != company or op.warehouse_id != warehouse or op.code != 'outgoing' or
                op.reservation_method != 'manual' or op.default_location_src_id != root or op.default_location_dest_id.usage != 'customer'):
            raise ValidationError(_('Use an owned one-step outgoing customer operation with manual reservation and the warehouse stock source.'))
        locations = self._complete('stock.location', [('id', 'child_of', root.id)])
        eligible = locations.filtered(lambda loc: loc.active and loc.usage == 'internal' and
                                     loc.company_id == company and loc.warehouse_id == warehouse)
        if root not in eligible:
            raise ValidationError(_('Warehouse stock source is not an eligible internal location.'))
        return eligible, locations

    def _routes(self, routes, warehouse):
        # Explicitly selected routes must consist solely of the native stock->customer pull.
        rules = routes.rule_ids.filtered(lambda r: not r.company_id or r.company_id == warehouse.company_id)
        if routes and (not rules or any(r.action != 'pull' or r.procure_method != 'make_to_stock' or
                r.picking_type_id != warehouse.out_type_id or r.location_src_id != warehouse.lot_stock_id or
                r.location_dest_id.usage != 'customer' for r in rules)):
            raise ValidationError(_('Remove unsupported product/customer routes; only one-step make-to-stock delivery is supported.'))

    def _collect(self, company, warehouse, product):
        self._authorize(company)
        service = self.with_company(company)
        if self.env.company != company:
            return service._collect(company, warehouse, product)
        product.check_access('read')
        if not product.active or not product.is_storable or product.tracking or (product.company_id and product.company_id != company):
            raise ValidationError(_('Select an active, untracked inventory product available to this company.'))
        if product.categ_id.packaging_reserve_method == 'full':
            raise ValidationError(_('Full-packaging reservation restrictions are unsupported. Use a product category permitting partial packaging reservations.'))
        policy = self._policy(company, warehouse, product)
        locations, all_locations = self._scope(company, warehouse)
        self._routes(product.route_ids | product.categ_id.total_route_ids, warehouse)
        digits = self.env['decimal.precision'].precision_get('Product Unit')
        quantum = Decimal(10) ** -digits
        quotas = self._complete('gt.allocation.quota', [('policy_id', '=', policy.id), ('active', '=', True)])
        quotas.partner_id.check_access('read')
        if any(q.partner_id != q.partner_id.commercial_partner_id or (q.partner_id.company_id and q.partner_id.company_id != company) for q in quotas):
            raise ValidationError(_('Quota customers must be commercial customers available to this company. Revise the policy.'))
        priorities = self._complete('gt.allocation.priority', [('company_id', '=', company.id)])
        default_priority = max(priorities.mapped('sequence') or [0]) + 1
        quants = self._complete('stock.quant', [('company_id', '=', company.id), ('product_id', '=', product.id), ('location_id', 'in', all_locations.ids)])
        eligible_quants = quants.filtered(lambda q: q.location_id in locations and not q.owner_id and not q.package_id and not q.lot_id)
        physical = sum((number(q.quantity) for q in eligible_quants), Decimal(0))
        protected = sum((number(q.reserved_quantity) for q in eligible_quants), Decimal(0))
        if any(number(q.reserved_quantity) < 0 for q in quants) or protected > max(physical, Decimal(0)):
            raise ValidationError(_('Inconsistent quant reservations: reconcile inventory reservations before calculating.'))
        # Native untracked semantics: sum all signed quantities, subtract reservations,
        # then clamp the aggregate. Do not call the native helper: it sudo-gathers
        # consignment and package quants outside this approved eligibility scope.
        pool = max(physical - protected, Decimal(0))
        reservation_lines = self._complete('stock.move.line', [('company_id', '=', company.id), ('product_id', '=', product.id),
            ('location_id', 'in', locations.ids), ('state', 'not in', ['done', 'cancel'])])
        by_location = {}
        for q in eligible_quants:
            by_location[q.location_id.id] = by_location.get(q.location_id.id, Decimal(0)) + number(q.reserved_quantity)
        line_reserved = {}
        for ml in reservation_lines:
            if not ml.owner_id and not ml.package_id and not ml.lot_id:
                line_reserved[ml.location_id.id] = line_reserved.get(ml.location_id.id, Decimal(0)) + number(ml.quantity_product_uom)
        if any(abs(by_location.get(loc, Decimal(0)) - line_reserved.get(loc, Decimal(0))) > quantum/2 for loc in set(by_location) | set(line_reserved)):
            raise ValidationError(_('Quant and move-line reservations disagree; reconcile reservations before calculating.'))
        moves = self._complete('stock.move', [('company_id', '=', company.id), ('product_id', '=', product.id),
            ('picking_type_id', '=', warehouse.out_type_id.id), ('state', 'not in', ['done', 'cancel'])])
        moves.picking_id.check_access('read')
        moves.sale_line_id.check_access('read')
        moves.sale_line_id.order_id.check_access('read')
        moves.sale_line_id.order_id.partner_id.check_access('read')
        moves.picking_id.partner_id.check_access('read')
        self._complete('stock.move.line', [('move_id', 'in', moves.ids)])
        partners = moves.sale_line_id.order_id.partner_id.commercial_partner_id
        partners.check_access('read')
        rows, excluded, move_inputs = [], [], []

        def root(uom):
            while uom.relative_uom_id:
                uom = uom.relative_uom_id
            return uom.id

        for move in moves:
            sale, lines = move.sale_line_id, move.move_line_ids
            order = sale.order_id
            reason = None
            if (not sale or order.state != 'sale' or order.company_id != company or order.warehouse_id != warehouse or
                    sale.product_id != product or move.picking_id.company_id != company or
                    move.picking_id.partner_id.commercial_partner_id != order.partner_id.commercial_partner_id):
                reason = 'unsupported_sale_demand'
            elif (move.state not in ('confirmed', 'partially_available', 'assigned') or move.location_id not in locations or
                  move.location_dest_id.usage != 'customer' or move.procure_method != 'make_to_stock' or
                  move.move_orig_ids or move.move_dest_ids or move.origin_returned_move_id or move.is_scrap):
                reason = 'unsupported_delivery_configuration'
            elif move.location_id != warehouse.lot_stock_id:
                # A bin-restricted move cannot consume the warehouse-wide pool.
                # Root-source native moves can gather stock from all eligible bins.
                reason = 'unsupported_source_restriction'
            elif (not move.rule_id or move.rule_id.action != 'pull' or move.rule_id.procure_method != 'make_to_stock' or
                  move.rule_id.picking_type_id != warehouse.out_type_id or move.rule_id.location_src_id != warehouse.lot_stock_id or
                  move.rule_id.location_dest_id.usage != 'customer' or (move.warehouse_id and move.warehouse_id != warehouse)):
                reason = 'unsupported_procurement_rule'
            elif move.picked or any(lines.mapped('picked')):
                reason = 'picked_demand'
            elif move.restrict_partner_id or move.picking_id.owner_id or any(lines.mapped('owner_id')) or any(lines.mapped('package_id')) or any(lines.mapped('result_package_id')) or any(lines.mapped('lot_id')):
                reason = 'unsupported_ownership_or_package'
            elif root(move.uom_id) != root(product.uom_id) or root(sale.product_uom_id) != root(product.uom_id):
                reason = 'incompatible_uom'
            else:
                try:
                    self._routes(move.route_ids | sale.route_ids, warehouse)
                except ValidationError:
                    reason = 'unsupported_route'
            number(move.product_uom_qty)  # Reject invalid values before native rounding.
            outstanding = number(move.uom_id._compute_quantity(move.product_uom_qty, product.uom_id, rounding_method='HALF-UP'))
            reserved = sum((number(ml.quantity_product_uom) for ml in lines), Decimal(0))
            if (outstanding < 0 or reserved < 0 or reserved > outstanding or
                    any(ml.location_id not in locations or ml.location_dest_id != move.location_dest_id or ml.product_id != product for ml in lines)):
                raise ValidationError(_('Invalid reservation data can affect this stock pool. Reconcile demand and reservations before calculating.'))
            raw = dict(id=move.id, state=move.state, demand=outstanding, reserved=reserved,
                source=move.location_id.id, destination=move.location_dest_id.id, procurement=move.procure_method,
                returned_move=move.origin_returned_move_id.id, scrap=move.is_scrap, move_warehouse=move.warehouse_id.id,
                orig=sorted(move.move_orig_ids.ids), dest=sorted(move.move_dest_ids.ids), picked=move.picked,
                sale=sale.id, sale_demand=number(sale.product_uom_qty) if sale else 0, picking=move.picking_id.id,
                order=order.id, order_partner=order.partner_id.id, order_state=order.state, warehouse=order.warehouse_id.id,
                partner=order.partner_id.commercial_partner_id.id, date=str(move.picking_id.scheduled_date or ''),
                order_date=str(order.date_order or ''), uom=move.uom_id.id, factor=move.uom_id.factor,
                sale_uom=sale.product_uom_id.id, sale_factor=sale.product_uom_id.factor, owner=move.restrict_partner_id.id,
                picking_owner=move.picking_id.owner_id.id, picking_partner=move.picking_id.partner_id.id,
                rule=[move.rule_id.id, move.rule_id.action, move.rule_id.procure_method, move.rule_id.location_src_id.id,
                      move.rule_id.location_dest_id.id, move.rule_id.picking_type_id.id],
                lines=[(ml.id, ml.location_id.id, ml.location_dest_id.id, ml.owner_id.id, ml.package_id.id, ml.result_package_id.id,
                        ml.lot_id.id, ml.picked, ml.uom_id.id, ml.uom_id.factor, number(ml.quantity_product_uom)) for ml in lines.sorted('id')],
                routes=sorted((move.route_ids | sale.route_ids).ids), reason=reason)
            move_inputs.append(raw)
            if reason:
                excluded.append(dict(move=move.id, code=reason, message=_('Demand excluded: %s', reason)))
                continue
            if outstanding == 0:
                continue
            partner = order.partner_id.commercial_partner_id
            priority = partner.allocation_priority_id
            if priority and priority.company_id != company:
                raise ValidationError(_('Customer priority belongs to another company.'))
            # Common lattice of base precision and converted move precision.
            ratio = Fraction(str(move.uom_id.factor)) / Fraction(str(product.uom_id.factor))
            step = quantum * Decimal(lcm(ratio.numerator, ratio.denominator)) / Decimal(ratio.denominator)
            if step < quantum or step % quantum:
                step = quantum * ratio.numerator
            rows.append(dict(move=move.id, partner=partner.id, order=order.id, sale_line=sale.id, picking=move.picking_id.id,
                scheduled=str(move.picking_id.scheduled_date or ''), order_date=str(order.date_order or ''),
                priority=priority.sequence if priority and priority.active else default_priority,
                priority_name=priority.name if priority and priority.active else _('Default (lowest)'),
                outstanding=outstanding, reserved=reserved, step=step))
        payload = dict(company=company.id, warehouse=warehouse.id, product=product.id, algorithm=VERSION,
            policy=[policy.id, policy.revision, policy.strategy, str(policy.effective_start), str(policy.effective_end)],
            product_configuration=[product.is_storable, product.tracking, product.active, product.uom_id.id, product.uom_id.factor, digits,
                product.categ_id.packaging_reserve_method,
                product.categ_id.removal_strategy_id.id,
                sorted(product.route_ids.ids), sorted(product.categ_id.total_route_ids.ids)],
            native_removal_strategy=self.env['stock.quant']._get_removal_strategy(product, warehouse.lot_stock_id),
            removal_location_order=[(loc.id, loc.complete_name) for loc in all_locations]
                if self.env['stock.quant']._get_removal_strategy(product, warehouse.lot_stock_id) == 'closest' else [],
            operation=[warehouse.delivery_steps, warehouse.company_id.id, warehouse.out_type_id.id, warehouse.out_type_id.active,
                warehouse.out_type_id.code, warehouse.out_type_id.reservation_method,
                warehouse.out_type_id.default_location_src_id.id, warehouse.out_type_id.default_location_dest_id.id],
            locations=[(loc.id, loc.usage, loc.active, loc.company_id.id, loc.warehouse_id.id, loc.removal_strategy_id.id) for loc in all_locations],
            quotas=[(q.partner_id.id, number(q.percentage)) for q in quotas],
            priorities=[(p.id, p.allocation_priority_id.id, p.allocation_priority_id.sequence, p.allocation_priority_id.active) for p in partners.sorted('id')],
            quants=[(q.id, q.location_id.id, number(q.quantity), number(q.reserved_quantity), q.owner_id.id, q.package_id.id, q.lot_id.id) for q in quants],
            reservation_lines=[(ml.id, ml.move_id.id, ml.location_id.id, number(ml.quantity_product_uom), ml.picked, ml.owner_id.id, ml.package_id.id, ml.lot_id.id) for ml in reservation_lines],
            moves=move_inputs, rows=[{k:v for k,v in r.items() if k != 'priority_name'} for r in rows])
        try:
            result = calculate(pool, rows, policy.strategy, quantum, {q.partner_id.id: q.percentage for q in quotas})
        except (ValueError, DecimalException, OverflowError) as exc:
            raise ValidationError(_('Allocation validation failed: %s', str(exc))) from exc
        result.update(policy=policy, physical=physical, protected=protected,
            excluded_physical=sum((number(q.quantity) for q in quants - eligible_quants), Decimal(0)),
            stock_exclusions=[dict(quant=q.id, physical=str(number(q.quantity)),
                codes=[code for code, present in [('third_party_owned_stock',q.owner_id), ('packaged_stock',q.package_id),
                    ('tracked_stock',q.lot_id), ('unsupported_location',q.location_id not in locations)] if present],
                message=_('Physical stock excluded by ownership, package, tracking or source scope restrictions.')) for q in quants - eligible_quants],
            exclusions=excluded, source=canonical(payload), fingerprint=fingerprint(payload), locations=locations.ids,
            quotas={q.partner_id.id: q.percentage for q in quotas})
        return result

    def _calculate(self, company, warehouse, product):
        try:
            return self._calculate_authorized(company, warehouse, product)
        except AccessError:
            # Native debug AccessErrors can contain forbidden record names.
            # The calculation boundary must never disclose hidden customers/orders.
            raise AccessError(_('Allocation User or Manager permissions and full native read access to the required scope are required.')) from None

    def _calculate_authorized(self, company, warehouse, product):
        self._authorize(company)
        warehouse.check_access('read')
        product.check_access('read')
        self.env.flush_all()
        baseline = self._committed_versions(company, warehouse, product)
        result = self._collect(company, warehouse, product)
        # Detect local/ORM changes between collection and persistence. PostgreSQL
        # repeatable-read is a consistent preview, never a physical stock lock.
        self.env.invalidate_all()
        check = self._collect(company, warehouse, product)
        if check['fingerprint'] != result['fingerprint'] or baseline != self._committed_versions(company, warehouse, product):
            raise ValidationError(_('Simulation inputs changed; calculate again.'))
        check['committed_guard'] = baseline
        return check

    def _committed_versions(self, company, warehouse, product):
        """Fresh-connection optimistic guard, separate from the business fingerprint.

        The caller's repeatable-read snapshot cannot observe concurrent commits.
        Compare committed row identities/versions before and after the preview;
        no business values leave this private guard. Own uncommitted fixtures do
        not need to exist in this connection. No locks, writes, commits or sudo.
        Conservative false positives are preferable to saving a changed scope.
        """
        selections = [
            ('stock_quant', SQL('company_id = %s AND product_id = %s', company.id, product.id)),
            ('stock_move', SQL('company_id = %s AND product_id = %s AND picking_type_id = %s', company.id, product.id, warehouse.out_type_id.id)),
            ('stock_move_line', SQL('company_id = %s AND product_id = %s', company.id, product.id)),
            ('stock_location', SQL('company_id = %s', company.id)),
            ('stock_warehouse', SQL('id = %s', warehouse.id)),
            ('stock_picking_type', SQL('id = %s', warehouse.out_type_id.id)),
            ('gt_allocation_policy', SQL('company_id = %s AND warehouse_id = %s AND product_id = %s', company.id, warehouse.id, product.id)),
            ('gt_allocation_quota', SQL('policy_id IN (SELECT id FROM gt_allocation_policy WHERE company_id = %s AND warehouse_id = %s AND product_id = %s)', company.id, warehouse.id, product.id)),
            ('gt_allocation_priority', SQL('company_id = %s', company.id)),
            ('res_company', SQL('id = %s', company.id)),
            ('product_product', SQL('id = %s', product.id)),
            ('product_template', SQL('id = %s', product.product_tmpl_id.id)),
            ('product_category', SQL('id = %s', product.categ_id.id or 0)),
            ('stock_rule', SQL('company_id = %s OR company_id IS NULL', company.id)),
            ('decimal_precision', SQL('name = %s', 'Product Unit')),
            ('uom_uom', SQL('id = %s OR id IN (SELECT uom_id FROM stock_move WHERE company_id = %s AND product_id = %s)', product.uom_id.id, company.id, product.id)),
            ('sale_order', SQL('id IN (SELECT sol.order_id FROM sale_order_line sol JOIN stock_move m ON m.sale_line_id = sol.id WHERE m.company_id = %s AND m.product_id = %s)', company.id, product.id)),
            ('sale_order_line', SQL('id IN (SELECT sale_line_id FROM stock_move WHERE company_id = %s AND product_id = %s)', company.id, product.id)),
            ('stock_picking', SQL('id IN (SELECT picking_id FROM stock_move WHERE company_id = %s AND product_id = %s)', company.id, product.id)),
            ('res_partner', SQL('id IN (SELECT p.commercial_partner_id FROM res_partner p JOIN sale_order so ON so.partner_id = p.id JOIN sale_order_line sol ON sol.order_id = so.id JOIN stock_move m ON m.sale_line_id = sol.id WHERE m.company_id = %s AND m.product_id = %s) OR id IN (SELECT so.partner_id FROM sale_order so JOIN sale_order_line sol ON sol.order_id = so.id JOIN stock_move m ON m.sale_line_id = sol.id WHERE m.company_id = %s AND m.product_id = %s)', company.id, product.id, company.id, product.id)),
        ]
        versions = []
        with self.env.registry.cursor() as cr:
            for table, domain in selections:
                # Closed historical moves are irrelevant to open demand. Restrict
                # their version watches as well as the main ORM discovery.
                if table in ('stock_move', 'stock_move_line'):
                    domain = SQL('(%s) AND state NOT IN (%s, %s)', domain, 'done', 'cancel')
                cr.execute(SQL('SELECT id, xmin::text FROM %s WHERE %s ORDER BY id LIMIT 20001', SQL.identifier(table), domain))
                rows = cr.fetchall()
                if len(rows) > 20000:
                    raise ValidationError(_('Source version scope exceeds 20,000 records; narrow or archive historical demand.'))
                versions.append((table, rows))
        return fingerprint(versions)

    def _is_current(self, batch):
        batch.check_access('read')
        return self._collect(batch.company_id, batch.warehouse_id, batch.product_id)['fingerprint'] == batch.source_fingerprint
