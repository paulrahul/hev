from .models import Item


class Inventory:
    def __init__(self) -> None:
        self._items: dict[str, Item] = {}

    def add_item(self, item: Item) -> None:
        if item.sku in self._items:
            raise ValueError(f"duplicate sku: {item.sku}")
        self._items[item.sku] = item

    def get(self, sku: str) -> Item:
        return self._items[sku]

    def items(self) -> list[Item]:
        return sorted(self._items.values(), key=lambda i: i.sku)

    def restock(self, sku: str, qty: int) -> None:
        if qty <= 0:
            raise ValueError("qty must be positive")
        self._items[sku].quantity += qty

    def sell(self, sku: str, qty: int) -> None:
        item = self._items[sku]
        if qty <= 0:
            raise ValueError("qty must be positive")
        if qty > item.quantity:
            raise ValueError(f"insufficient stock for {sku}")
        item.quantity -= qty

    def low_stock(self) -> list[Item]:
        return [i for i in self.items()
                if i.reorder_level > 0 and i.quantity <= i.reorder_level]

    def total_value(self) -> float:
        return round(sum(i.value() for i in self._items.values()), 2)
