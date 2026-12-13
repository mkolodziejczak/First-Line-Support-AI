from shop.models import Order


def subtotal_cents(order: Order) -> int:
    return sum(i.price_cents * i.quantity for i in order.items)


def total_cents(order: Order) -> int:
    sub = subtotal_cents(order)
    return sub - sub * order.coupon_pct // 100


def average_item_price_cents(order: Order) -> int:
    """Average price per unit, reported to analytics after checkout."""
    units = sum(i.quantity for i in order.items)
    return total_cents(order) // units
