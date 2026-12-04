# Copyright 2026 Golok Technology
from decimal import Decimal
import random
from odoo.tests.common import TransactionCase, tagged
from ..services.calculation import calculate, fingerprint


@tagged('post_install', '-at_install')
class TestCalculation(TransactionCase):
    def rows(self, demands=(400, 300, 200, 100), **values):
        return [dict(move=i+1, partner=i+1, order=i+1, priority=i+1, scheduled='', order_date='',
                     outstanding=d, reserved=0, step=1, **values) for i, d in enumerate(demands)]

    def grants(self, result):
        return [c['grant'] for c in sorted(result['customers'], key=lambda c: c['partner'])]

    def test_priority_example(self):
        self.assertEqual(self.grants(calculate(600, self.rows(), 'priority', 1)), [400, 200, 0, 0])

    def test_quota_example(self):
        self.assertEqual(self.grants(calculate(600, self.rows(), 'quota', 1, {1:50, 2:30, 3:15, 4:5})), [300, 180, 90, 30])

    def test_proportional_example(self):
        self.assertEqual(self.grants(calculate(600, self.rows(), 'proportional', 1)), [240, 180, 120, 60])

    def test_quota_redistribution(self):
        result = calculate(300, self.rows((50, 100, 400)), 'quota', 1, {1:50, 2:25})
        self.assertEqual(self.grants(result), [50, 100, 150])
        self.assertEqual([r['initial'] for r in result['rows']], [50, 75, 0])
        self.assertEqual([r['redistributed'] for r in result['rows']], [0, 25, 150])

    def test_absent_quota_customer(self):
        self.assertEqual(calculate(10, self.rows((20,)), 'quota', 1, {9:100})['allocated'], 10)

    def test_equal_remainders(self):
        rows = self.rows((10,10,10))
        for r in rows: r['priority'] = 1
        self.assertEqual(self.grants(calculate(10, rows, 'proportional', 1)), [4,3,3])
        self.assertEqual(self.grants(calculate(10, rows[::-1], 'proportional', 1)), [4,3,3])

    def test_schedule_ties(self):
        rows = self.rows((10,10,10))
        for r in rows: r['priority'] = 1
        rows[1]['scheduled'] = '2026-01-01'
        rows[2]['scheduled'] = '2026-02-01'
        self.assertEqual(self.grants(calculate(15, rows, 'priority', 1)), [0,10,5])

    def test_customer_move_distribution(self):
        rows = self.rows((100,80,40))
        for r in rows: r['partner'] = 1
        result = calculate(150, rows, 'priority', 1)
        self.assertEqual([r['allocation'] for r in result['rows']], [100,50,0])

    def test_order_splitting(self):
        rows = self.rows((100,100))
        split = [dict(rows[0], outstanding=40), dict(rows[0], move=3, order=3, outstanding=60), rows[1]]
        for strategy in ('proportional', 'quota'):
            self.assertEqual(self.grants(calculate(99, rows, strategy, 1, {1:50,2:50})), self.grants(calculate(99, split, strategy, 1, {1:50,2:50})))

    def test_reserved_unmet(self):
        rows = self.rows((100,100))
        rows[0]['reserved'] = 40
        result = calculate(120, rows, 'proportional', 1)
        self.assertEqual(self.grants(result), [45,75])
        self.assertEqual(result['unmet'], 160)

    def test_zero_and_excess(self):
        for strategy in ('priority','quota','proportional'):
            for pool, rows, expected in [(0,self.rows(),0),(100,[],0),(100,self.rows((0,)),0),(100,self.rows((10,)),10),(10,self.rows((10,)),10)]:
                self.assertEqual(calculate(pool, rows, strategy, 1)['allocated'], expected)

    def test_fractional_rounding(self):
        rows = self.rows((1,1,1))
        for r in rows: r['step'] = '.01'
        self.assertEqual(self.grants(calculate('1', rows, 'proportional', '.01')), [Decimal('.34'), Decimal('.33'), Decimal('.33')])

    def test_fractional_quota_budget(self):
        result = calculate(11, self.rows((20,20,20)), 'quota', 1, {1:33.33,2:33.33,3:33.33})
        self.assertEqual(sum(r['initial'] for r in result['rows']), 10)
        self.assertEqual(result['allocated'], 11)

    def test_move_precision(self):
        rows = self.rows((10,10))
        rows[0]['step'] = 3
        self.assertEqual(calculate(10, rows, 'proportional', 1)['allocated'], 10)
        rows = self.rows(('.12','.12'))
        for row in rows: row['step'] = '.12'
        result = calculate('.12',rows,'quota','.01',{1:50,2:50})
        self.assertEqual(self.grants(result),[Decimal('.12'),0])
        self.assertEqual(sum(c['initial'] for c in result['customers']),0)
        self.assertEqual(sum(c['redistributed'] for c in result['customers']),Decimal('.12'))

    def test_invalid_numbers(self):
        for bad in ('NaN','Infinity','-Infinity',-1,'invalid'):
            with self.assertRaises(ValueError): calculate(bad, self.rows(), 'priority', 1)
        with self.assertRaises(ValueError): calculate(1, self.rows(), 'priority', 0)
        with self.assertRaises(ValueError): calculate(1, self.rows(), 'quota', 1, {1:101})
        with self.assertRaises(ValueError): calculate(1, self.rows()+self.rows(), 'priority', 1)

    def test_fingerprint_canonical(self):
        self.assertEqual(fingerprint({'a':1.0,'b':Decimal('2.00')}), fingerprint({'b':Decimal('2'),'a':1.0}))
        self.assertNotEqual(fingerprint({'a':1}), fingerprint({'a':2}))

    def test_randomized_conservation(self):
        rng = random.Random(51)
        for _ in range(300):
            rows = self.rows([rng.randrange(200) for i in range(rng.randrange(1,20))])
            for row in rows:
                row['reserved'] = rng.randrange(row['outstanding']+1)
                row['partner'] = rng.randrange(1,5)
                row['priority'] = row['partner']
            pool = rng.randrange(1000)
            for strategy in ('priority','quota','proportional'):
                result = calculate(pool, rows, strategy, 1, {1:25,2:25,3:25,4:25})
                self.assertEqual(result['allocated'], min(pool, result['unmet']))
                self.assertEqual(result['remaining'], result['unmet']-result['allocated'])
                self.assertEqual(result['rows'], calculate(pool, rows[::-1], strategy, 1, {1:25,2:25,3:25,4:25})['rows'])
