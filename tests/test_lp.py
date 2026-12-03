"""符号 Big-M 单纯形求解器的独立单元测试。

覆盖精确分数、等式、退化基、不可行检测与无界检测，保证发运联合上界
所依赖的线性规划在各种相量组合下都给出正确最优值。
"""
import unittest
from fractions import Fraction

from desalt.crystal import _linear_program


class LinearProgram(unittest.TestCase):
    def test_equality_with_degenerate_inequality(self):
        # M==0、p<=4、M-p>=0 强迫 p=0；人工变量以零值留在基的退化情形
        assignment, value = _linear_program(
            ['p', 'M'],
            [({'M': 1}, '==', 0), ({'p': 1}, '>=', 0),
             ({'p': 1}, '<=', 4), ({'M': 1, 'p': -1}, '>=', 0)],
            {'p': 1})
        self.assertEqual(value, 0)
        self.assertEqual(assignment['p'], 0)

    def test_conservation_chain(self):
        assignment, value = _linear_program(
            ['mL', 'p', 'M'],
            [({'p': 1}, '<=', 2), ({'p': 1}, '>=', 0),
             ({'mL': 1}, '>=', 0), ({'mL': 1}, '<=', 0),
             ({'M': 1, 'p': -1, 'mL': -1}, '==', 0),
             ({'M': 1}, '==', 2)],
            {'p': 1})
        self.assertEqual(value, 2)
        self.assertEqual(assignment['p'], 2)
        self.assertEqual(assignment['M'], 2)

    def test_two_variable_packing(self):
        _, value = _linear_program(
            ['x', 'y'],
            [({'x': 1}, '>=', 0), ({'y': 1}, '>=', 0),
             ({'x': 1}, '<=', 3), ({'y': 1}, '<=', 4),
             ({'x': 1, 'y': 1}, '<=', 5)],
            {'x': 1, 'y': 1})
        self.assertEqual(value, 5)

    def test_infeasible_detected(self):
        from desalt.model import Rejected
        with self.assertRaises(Rejected):
            _linear_program(['x'], [({'x': 1}, '<=', 1), ({'x': 1}, '>=', 2)], {})

    def test_unbounded_detected(self):
        from desalt.model import Rejected
        with self.assertRaises(Rejected):
            _linear_program(['x'], [({'x': 1}, '>=', 0)], {'x': 1})

    def test_fractional_optimum_stays_exact(self):
        assignment, value = _linear_program(
            ['x'], [({'x': 1}, '<=', Fraction(13, 10)), ({'x': 1}, '>=', 0)], {'x': 1})
        self.assertEqual(value, Fraction(13, 10))
        self.assertIsInstance(value, Fraction)

    def test_equality_pins_value(self):
        assignment, value = _linear_program(
            ['z'], [({'z': 1}, '==', Fraction(7, 2))], {'z': 1})
        self.assertEqual(value, Fraction(7, 2))
        self.assertEqual(assignment['z'], Fraction(7, 2))

    def test_negative_rhs_normalized(self):
        _, value = _linear_program(
            ['x'], [({'x': 1}, '>=', -2), ({'x': 1}, '<=', 5)], {'x': 1})
        self.assertEqual(value, 5)


if __name__ == '__main__':
    unittest.main()
