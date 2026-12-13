import logging

from inventory.stock import STOCK

log = logging.getLogger("inventory.restock")


def parse_line(line: dict) -> tuple[str, int]:
    """One line of a supplier's restock feed: {"sku": "A-100", "qty": "25"}."""
    return line["sku"], int(line["qty"])


def apply_feed(supplier: str, feed: list[dict]) -> int:
    added = 0
    for line in feed:
        sku, qty = parse_line(line)
        STOCK[sku] = STOCK.get(sku, 0) + qty
        added += qty
    log.info("restock applied supplier=%s lines=%d units=%d", supplier, len(feed), added)
    return added
