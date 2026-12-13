import logging

from shop import payments, pricing, shipping
from shop.models import Order

log = logging.getLogger("shop.checkout")


def checkout(order: Order) -> dict:
    total = pricing.total_cents(order)
    ship = shipping.shipping_cost_cents(order)
    charge_id = payments.charge(order.customer, total + ship)
    log.info("order %s paid total=%d shipping=%d charge=%s", order.id, total, ship, charge_id)
    avg = pricing.average_item_price_cents(order)
    log.debug("analytics order=%s avg_item=%d", order.id, avg)
    return {"order": order.id, "total": total, "shipping": ship, "charge": charge_id}
