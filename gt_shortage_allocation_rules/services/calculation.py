"""Pure deterministic allocation. All quantities are Decimal base-UoM values.

No ORM, clocks, workflows or stock mutations belong in this module.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
import json

VERSION = '051.3.0'


def number(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError('Invalid numeric quantity') from None
    if not result.is_finite():
        raise ValueError('Quantity must be finite')
    return result


def floor(value, step):
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def canonical(value):
    if isinstance(value, Decimal):
        return format(value.normalize(), 'f') if value else '0'
    if isinstance(value, dict):
        return {str(k): canonical(v) for k, v in sorted(value.items(), key=lambda p: str(p[0]))}
    if isinstance(value, (tuple, list)):
        return [canonical(v) for v in value]
    if isinstance(value, float):
        return canonical(number(value))
    return value


def fingerprint(source):
    return hashlib.sha256(json.dumps(canonical(source), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def customer_key(customer):
    return (customer['priority'], customer['scheduled'] or '9999', customer['partner'])


def calculate(pool, rows, strategy, quantum, quotas=None):
    pool, quantum = number(pool), number(quantum)
    if pool < 0 or quantum <= 0 or strategy not in ('priority', 'quota', 'proportional'):
        raise ValueError('Invalid allocation configuration')
    quotas = {int(k): number(v) for k, v in (quotas or {}).items()}
    if any(v < 0 or v > 100 for v in quotas.values()) or sum(quotas.values()) > 100:
        raise ValueError('Invalid quota total')
    customers, moves = {}, []
    for source in sorted(rows, key=lambda r: r['move']):
        row = dict(source)
        for key in ('outstanding', 'reserved', 'step'):
            row[key] = number(row[key])
        if row['step'] <= 0 or row['step'] % quantum or row['outstanding'] < 0 or not 0 <= row['reserved'] <= row['outstanding']:
            raise ValueError('Invalid demand or reservation')
        row['unmet'] = row['outstanding'] - row['reserved']
        row['capacity'] = floor(row['unmet'], row['step'])
        row['allocation'] = Decimal(0)
        row['initial'] = Decimal(0)
        row['redistributed'] = Decimal(0)
        row['rounding'] = Decimal(0)
        moves.append(row)
        c = customers.setdefault(row['partner'], dict(partner=row['partner'], priority=row['priority'], scheduled=None,
                                                      demand=Decimal(0), unmet=Decimal(0), grant=Decimal(0), initial=Decimal(0), rounding=Decimal(0), rows=[]))
        if row.get('scheduled') and (not c['scheduled'] or row['scheduled'] < c['scheduled']):
            c['scheduled'] = row['scheduled']
        c['demand'] += row['capacity']
        c['unmet'] += row['unmet']
        c['rows'].append(row)
    if len({r['move'] for r in moves}) != len(moves):
        raise ValueError('Duplicate move')
    ordered = sorted(customers.values(), key=customer_key)
    demand = sum((r['unmet'] for r in moves), Decimal(0))
    budget = min(floor(pool, quantum), floor(demand, quantum))

    def priority_grants(remaining):
        for c in ordered:
            extra = min(remaining, c['demand'] - c['grant'])
            c['grant'] += extra
            remaining -= extra

    if strategy == 'priority':
        priority_grants(budget)
    else:
        if strategy == 'proportional':
            total = sum((c['unmet'] for c in ordered), Decimal(0))
            exact = {c['partner']: budget * c['unmet'] / total if total else Decimal(0) for c in ordered}
            initial_budget = budget
        else:
            # Quotas are shares of allocatable stock, including absent customers.
            exact = {c['partner']: budget * quotas.get(c['partner'], Decimal(0)) / 100 for c in ordered}
            initial_budget = floor(budget * sum(quotas.values()) / 100, quantum)
        for c in ordered:
            c['grant'] = min(c['demand'], floor(exact[c['partner']], quantum))
        remaining = initial_budget - sum((c['grant'] for c in ordered), Decimal(0))
        remainders = sorted(ordered, key=lambda c: (-(exact[c['partner']] - floor(exact[c['partner']], quantum)), customer_key(c)))
        for c in remainders:
            if remaining >= quantum and c['grant'] + quantum <= min(c['demand'], exact[c['partner']] + quantum) and exact[c['partner']] % quantum:
                c['grant'] += quantum
                c['rounding'] += quantum
                remaining -= quantum
        for c in ordered:
            c['initial'] = c['grant']
        priority_grants(budget - sum((c['grant'] for c in ordered), Decimal(0)))

    for c in ordered:
        remaining, initial, rounding = c['grant'], c['initial'], c['rounding']
        c['rows'].sort(key=lambda r: (r.get('scheduled') or '9999', r.get('order_date') or '9999', r['order'], r['move']))
        for row in c['rows']:
            qty = floor(min(remaining, row['capacity']), row['step'])
            row['allocation'] = qty
            row['initial'] = min(initial, qty)
            row['rounding'] = min(rounding, qty)
            rounding -= row['rounding']
            row['redistributed'] = qty - row['initial'] if strategy == 'quota' else Decimal(0)
            initial -= row['initial']
            remaining -= qty
    # A move UoM can make a customer grant infeasible. One bounded priority pass
    # reallocates safe complete move quanta; it never loops per unit of stock.
    remaining = budget - sum((r['allocation'] for r in moves), Decimal(0))
    for c in ordered:
        for row in c['rows']:
            extra = floor(min(remaining, row['capacity'] - row['allocation']), row['step'])
            row['allocation'] += extra
            if strategy == 'quota':
                row['redistributed'] += extra
            remaining -= extra
        c['grant'] = sum((r['allocation'] for r in c['rows']), Decimal(0))
        c['initial_entitlement'] = c['initial']
        c['initial'] = sum((r['initial'] for r in c['rows']), Decimal(0))
        c['redistributed'] = sum((r['redistributed'] for r in c['rows']), Decimal(0))
        c['rounding'] = sum((r['rounding'] for r in c['rows']), Decimal(0))
        c['outstanding'] = sum((r['outstanding'] for r in c['rows']), Decimal(0))
        c['reserved'] = sum((r['reserved'] for r in c['rows']), Decimal(0))
        c['order_count'] = len({r['order'] for r in c['rows']})
        c['move_count'] = len(c['rows'])
        c['quota'] = quotas.get(c['partner'], Decimal(0))
    allocated = sum((r['allocation'] for r in moves), Decimal(0))
    outstanding = sum((r['outstanding'] for r in moves), Decimal(0))
    reserved = sum((r['reserved'] for r in moves), Decimal(0))
    for row in moves:
        row['remaining'] = row['unmet'] - row['allocation']
        if not (0 <= row['allocation'] <= row['unmet'] and row['remaining'] >= 0 and row['allocation'] % row['step'] == 0):
            raise ValueError('Move allocation violates demand or precision invariants')
    if allocated > pool or allocated != sum((c['grant'] for c in ordered), Decimal(0)):
        raise ValueError('Customer grants do not conserve allocation stock')
    if strategy == 'quota' and any(c['initial'] + c['redistributed'] != c['grant'] for c in ordered):
        raise ValueError('Initial quota and redistribution do not reconcile with customer grants')
    if not all(remaining < r['step'] or r['capacity'] == r['allocation'] for r in moves):
        raise ValueError('Feasible allocation quanta remain unused')
    return dict(rows=moves, customers=ordered, pool=pool, outstanding=outstanding, reserved=reserved, unmet=demand,
                shortage=max(demand-pool, Decimal(0)), allocated=allocated, remaining=demand-allocated,
                unused=pool-allocated, precision_residual=min(pool, demand)-allocated,
                fill_rate=allocated/demand*100 if demand else Decimal(0),
                coverage=(reserved+allocated)/outstanding*100 if outstanding else Decimal(0))
