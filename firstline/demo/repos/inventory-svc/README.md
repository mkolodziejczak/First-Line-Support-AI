# Inventory Service

Stock levels and supplier restock feeds (demo for firstline). Logs are JSON lines.

- `inventory/stock.py` — reservations against stock
- `inventory/restock.py` — parses and applies supplier restock feeds. Suppliers send quantities as
  strings; some send them with a unit suffix (`"25 pcs"`) or as decimals (`"12.0"`).

Tests: `python -m unittest discover -s tests`
