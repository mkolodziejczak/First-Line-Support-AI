import unittest

from shop import pricing
from shop.models import Item, Order


class PricingTest(unittest.TestCase):
    def test_total_with_coupon(self):
        o = Order(1, "ann", [Item("A", 1000, 2), Item("B", 500)], coupon_pct=10)
        self.assertEqual(pricing.total_cents(o), 2250)

    def test_average_item_price(self):
        o = Order(2, "bob", [Item("A", 1000, 3)])
        self.assertEqual(pricing.average_item_price_cents(o), 1000)


if __name__ == "__main__":
    unittest.main()
