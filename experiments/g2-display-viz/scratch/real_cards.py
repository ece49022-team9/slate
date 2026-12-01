import json, sys, time
from pathlib import Path
from dataclasses import replace
import numpy as np
from PIL import Image
from slate.visuals import market, cards as vc
from slate.screen import screens
from slate.screen.fixtures import BASE
from slate.screen.draw import rgb888
F = Path("tests/fixtures/visuals/market")
def load(n): return json.loads((F / n).read_text())
inst = market.Instrument("AAPL", "Apple Inc.", "stock")
now = time.time()
out = []
for name, span in (("yahoo-aapl-day.json", "day"), ("yahoo-aapl-week.json", "week"), ("yahoo-aapl-year.json", "year")):
    s = market.yahoo_series(load(name), inst, span, now)
    c = vc.stock_chart(s)
    print(span, json.dumps(c["data"])[:300])
    out.append(dict(c["data"], kind="chart"))
btc = market.yahoo_series(load("yahoo-btc-usd-week.json"), market.Instrument("BTC-USD", "Bitcoin", "crypto"), "week", now)
out.append(dict(vc.stock_stat(btc)["data"], kind="stat"))
spx = market.yahoo_series(load("yahoo-gspc-day.json"), market.Instrument("^GSPC", "S&P 500", "index"), "day", now)
out.append(dict(vc.stock_chart(spx)["data"], kind="chart"))
s_day = market.yahoo_series(load("yahoo-aapl-day.json"), inst, "day", now)
out.append(dict(vc.watchlist([s_day, spx, btc])["data"], kind="table"))
out.append(dict(vc.plain_chart("Steps this week", [8200, 10400, 6100, 12000, 9100, 4000, 11000], ["Mon","Tue","Wed","Thu","Fri","Sat","Sun"], "bar", "Apple Health", value="61K steps", highlight=6)["data"], kind="chart"))
ims = [rgb888(screens.render(replace(BASE, content="card", card=c)).pixels()) for c in out]
im = np.concatenate(ims, axis=1)
Image.fromarray(im).resize((im.shape[1]*2, im.shape[0]*2), Image.NEAREST).save(sys.argv[1])
