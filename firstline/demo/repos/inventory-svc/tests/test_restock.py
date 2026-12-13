import unittest

from inventory import restock


class RestockTest(unittest.TestCase):
    def test_parse_line(self):
        self.assertEqual(restock.parse_line({"sku": "A-100", "qty": "25"}), ("A-100", 25))

    def test_apply_feed(self):
        before = restock.STOCK.get("Z-1", 0)
        restock.apply_feed("acme", [{"sku": "Z-1", "qty": "3"}])
        self.assertEqual(restock.STOCK["Z-1"], before + 3)


if __name__ == "__main__":
    unittest.main()
