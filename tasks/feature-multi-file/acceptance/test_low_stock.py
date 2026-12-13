"""Hidden acceptance tests for the low-stock feature."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from inventory import Inventory, Item, storage
from inventory import cli


def make(sku, name, qty, level=None):
    item = Item(sku, name, qty, 1.0)
    if level is not None:
        item.reorder_level = level
    return item


class LowStockTests(unittest.TestCase):
    def test_default_reorder_level_is_zero(self):
        self.assertEqual(Item("X", "x").reorder_level, 0)

    def test_low_stock_selection_and_order(self):
        inv = Inventory()
        inv.add_item(make("C3", "Clip", 5, 5))      # at level -> low
        inv.add_item(make("A1", "Anchor", 1, 4))    # below -> low
        inv.add_item(make("B2", "Bolt", 9, 4))      # above -> not low
        inv.add_item(make("D4", "Dowel", 0, 0))     # no level -> ignored
        self.assertEqual([i.sku for i in inv.low_stock()], ["A1", "C3"])

    def test_roundtrip_keeps_reorder_level(self):
        inv = Inventory()
        inv.add_item(make("A1", "Anchor", 1, 4))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            storage.save(inv, path)
            self.assertEqual(json.loads(path.read_text())[0]["reorder_level"], 4)
            self.assertEqual(storage.load(path).get("A1").reorder_level, 4)

    def test_old_files_still_load(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            path.write_text(json.dumps([{"sku": "A1", "name": "Anchor", "quantity": 2, "unit_price": 1.0}]))
            self.assertEqual(storage.load(path).get("A1").reorder_level, 0)

    def _run_cli(self, rows):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            path.write_text(json.dumps(rows))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = cli.main(["low-stock", str(path)])
            return code, buf.getvalue()

    def test_cli_lists_low_stock(self):
        code, out = self._run_cli([
            {"sku": "B2", "name": "Bolt", "quantity": 2, "unit_price": 1.0, "reorder_level": 5},
            {"sku": "A1", "name": "Anchor", "quantity": 9, "unit_price": 1.0, "reorder_level": 5},
        ])
        self.assertIn(code, (0, None))
        self.assertEqual(out.strip().splitlines(), ["B2\tBolt\t2/5"])

    def test_cli_none(self):
        code, out = self._run_cli([{"sku": "A1", "name": "Anchor", "quantity": 9, "unit_price": 1.0}])
        self.assertEqual(out.strip(), "No low-stock items.")

    def test_existing_commands_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "inv.json"
            path.write_text(json.dumps([{"sku": "A1", "name": "Anchor", "quantity": 2, "unit_price": 1.5}]))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cli.main(["value", str(path)])
            self.assertEqual(buf.getvalue().strip(), "3.00")


if __name__ == "__main__":
    unittest.main()
