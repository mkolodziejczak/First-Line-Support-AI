import logging

log = logging.getLogger("inventory.stock")

STOCK: dict[str, int] = {"A-100": 40, "B-200": 12, "C-300": 0, "D-400": 7}


def reserve(sku: str, qty: int) -> bool:
    available = STOCK.get(sku, 0)
    if available < qty:
        log.warning("insufficient stock sku=%s want=%d have=%d", sku, qty, available)
        return False
    STOCK[sku] = available - qty
    log.info("reserved sku=%s qty=%d left=%d", sku, qty, STOCK[sku])
    return True
