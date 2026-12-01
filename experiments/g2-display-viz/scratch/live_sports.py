import asyncio, sys
from dataclasses import replace
import numpy as np
from PIL import Image
from slate.visuals.routes import Visuals
from slate.visuals import cards as vc
from slate.screen import screens
from slate.screen.fixtures import BASE
from slate.screen.draw import rgb888
async def main():
    v = Visuals()
    out = []
    jobs = [("score", v.sports.find("Arsenal")), ("score", v.sports.find("Lakers")), ("score", v.sports.find("Barcelona", "last")), ("scores", v.sports.scoreboard("Premier League")), ("table", v.sports.standings("Premier League")), ("stock", v.market.series("Nvidia", "month")), ("stocks", None)]
    for kind, job in jobs:
        try:
            if kind == "score":
                c = vc.score_card(await job)
            elif kind == "scores":
                c = vc.scores_table(await job)
            elif kind == "table":
                c = vc.standings_table(await job, "Arsenal")
            elif kind == "stock":
                c = vc.stock_chart(await job)
            else:
                ss = await asyncio.gather(*(v.market.series(q, "day") for q in ["AAPL","NVDA","MSFT","TSLA"]))
                c = vc.watchlist(ss)
        except Exception as e:
            print(kind, "fail", repr(e)); continue
        print(kind, str(c["data"])[:240])
        out.append(rgb888(screens.render(replace(BASE, content="card", card=dict(c["data"], kind=c["kind"]))).pixels()))
    await v.close()
    im = np.concatenate(out, axis=1)
    Image.fromarray(im).resize((im.shape[1]*2, im.shape[0]*2), Image.NEAREST).save(sys.argv[1])
asyncio.run(main())
