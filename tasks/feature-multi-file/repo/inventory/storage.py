import json
from pathlib import Path

from .models import Item
from .store import Inventory


def load(path: str | Path) -> Inventory:
    inv = Inventory()
    for row in json.loads(Path(path).read_text()):
        inv.add_item(Item(sku=row["sku"], name=row["name"],
                          quantity=row.get("quantity", 0), unit_price=row.get("unit_price", 0.0),
                          reorder_level=row.get("reorder_level", 0)))
    return inv


def save(inv: Inventory, path: str | Path) -> None:
    rows = [{"sku": i.sku, "name": i.name, "quantity": i.quantity, "unit_price": i.unit_price,
             "reorder_level": i.reorder_level}
            for i in inv.items()]
    Path(path).write_text(json.dumps(rows, indent=2))
