from dataclasses import dataclass, field


@dataclass
class Item:
    sku: str
    price_cents: int
    quantity: int = 1
    digital: bool = False


@dataclass
class Order:
    id: int
    customer: str
    items: list[Item] = field(default_factory=list)
    shipping_address: dict | None = None
    coupon_pct: int = 0

    @property
    def is_digital(self) -> bool:
        return bool(self.items) and all(i.digital for i in self.items)
