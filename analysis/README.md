# Fire report analysis

Offline only — reads existing `reports/fire-YYYY-MM-DD.json` files, never talks to the broker. From the repo root: `pip install pandas pytest --break-system-packages`, then `python analyze.py reports/ --out analysis/` to print the per-day table and write `analysis/summary.csv`, `analysis/orders.csv`, and `analysis/verdicts.txt`; run `python -m pytest tests/test_analyze.py` for the offline unit checks.
