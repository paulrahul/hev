import json
import tempfile
import unittest
from pathlib import Path

from inventory import Inventory, Item, storage


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.inv = Inventory()
        self.inv.add_item(Item("B2", "Bolt", 10, 0.5))
        self.inv.add_item(Item("A1", "Anchor", 3, 2.0))

    def test_items_sorted(self):
        self.assertEqual([i.sku for i in self.inv.items()], ["A1", "B2"])

    def test_duplicate_rejected(self):
        with self.assertRaises(ValueError):
            self.inv.add_item(Item("A1", "Again"))

    def test_sell_and_restock(self):
        self.inv.sell("B2", 4)
        self.inv.restock("A1", 2)
        self.assertEqual(self.inv.get("B2").quantity, 6)
        self.assertEqual(self.inv.get("A1").quantity, 5)

    def test_oversell(self):
        with self.assertRaises(ValueError):
            self.inv.sell("A1", 4)

    def test_total_value(self):
        self.assertEqual(self.inv.total_value(), 11.0)

    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            storage.save(self.inv, path)
            again = storage.load(path)
            self.assertEqual([i.sku for i in again.items()], ["A1", "B2"])
            self.assertEqual(json.loads(path.read_text())[0]["name"], "Anchor")

    def test_low_stock(self):
        inv = Inventory()
        inv.add_item(Item("C3", "Cog", 5, 1.0, reorder_level=5))
        inv.add_item(Item("A1", "Anchor", 1, 1.0, reorder_level=2))
        inv.add_item(Item("B2", "Bolt", 9, 1.0, reorder_level=5))
        inv.add_item(Item("D4", "Dowel", 0, 1.0))
        self.assertEqual([i.sku for i in inv.low_stock()], ["A1", "C3"])

    def test_reorder_level_persistence(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            self.inv.get("A1").reorder_level = 4
            storage.save(self.inv, path)
            self.assertEqual(storage.load(path).get("A1").reorder_level, 4)
            path.write_text('[{"sku": "X", "name": "x"}]')
            self.assertEqual(storage.load(path).get("X").reorder_level, 0)

    def test_cli_low_stock(self):
        import contextlib, io
        from inventory import cli
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            buf = io.StringIO()
            storage.save(self.inv, path)
            with contextlib.redirect_stdout(buf):
                cli.main(["low-stock", str(path)])
            self.assertEqual(buf.getvalue(), "No low-stock items.\n")
            self.inv.get("A1").reorder_level = 3
            storage.save(self.inv, path)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(["low-stock", str(path)])
            self.assertEqual(buf.getvalue(), "A1\tAnchor\t3/3\n")


if __name__ == "__main__":
    unittest.main()
