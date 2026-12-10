# Legal events tracker

A page of upcoming lawyer events for the next 90 days, gathered once a day from public event listings.

- `collector/collect.py` reads each listing and writes `page/data.json`. Run it with `uv run collector/collect.py`.
- `page/index.html` is the page. It loads `data.json` from beside it.
- `.github/workflows/daily.yml` runs the collector every morning and publishes the `page` folder.

The collector identifies itself honestly, reads each list once a day, and does not work around sites that block it.
