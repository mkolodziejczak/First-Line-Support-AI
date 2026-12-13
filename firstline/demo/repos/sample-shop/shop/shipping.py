from shop.models import Order

RATES = {"PL": 1500, "DE": 1900, "US": 3900}


def shipping_cost_cents(order: Order) -> int:
    country = order.shipping_address["country"]
    return RATES.get(country, 2900)


def label(order: Order) -> str:
    addr = order.shipping_address
    return f"{order.customer}\n{addr['street']}\n{addr['city']} {addr['country']}"
