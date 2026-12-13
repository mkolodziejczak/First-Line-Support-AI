import random


class GatewayTimeout(TimeoutError):
    pass


def charge(customer: str, amount_cents: int) -> str:
    """Charge through the external payment gateway (simulated)."""
    if random.random() < 0.04:
        raise GatewayTimeout("payment gateway did not respond within 10s (pay.example.net:443)")
    return f"ch_{random.getrandbits(48):012x}"
