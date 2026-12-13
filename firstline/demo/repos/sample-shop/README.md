# Sample Shop

A tiny storefront backend (demo for firstline).

- `shop/checkout.py` — checkout flow: price, ship, charge, analytics
- `shop/pricing.py` — totals and coupons
- `shop/shipping.py` — shipping cost and labels
- `shop/payments.py` — external payment gateway client

Digital-only orders (e-books, gift cards) have no shipping address.

Tests: `python -m unittest discover -s tests`
