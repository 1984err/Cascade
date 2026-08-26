from __future__ import annotations
import json, statistics
from pathlib import Path
from validate_cascade import feature_frame, replay

CANDIDATES = [
 {"name":"T50_D25_L16","min_lot":50,"lot_step":25,"max_lot":250,"max_layers":16},
 {"name":"T75_D25_L16","min_lot":75,"lot_step":25,"max_lot":250,"max_layers":16},
 {"name":"T100_D25_L12","min_lot":100,"lot_step":25,"max_lot":300,"max_layers":12},
 {"name":"T75_D50_L12","min_lot":75,"lot_step":50,"max_lot":350,"max_layers":12},
 {"name":"T100_D50_L10","min_lot":100,"lot_step":50,"max_lot":400,"max_layers":10},
 {"name":"T125_D25_L10","min_lot":125,"lot_step":25,"max_lot":350,"max_layers":10}]
FOLDS=[(str(y)+"-01-01",str(y+1)+"-01-01") for y in range(2021,2026)]

def score(r):
 return r["total_wealth_with_withdrawn_profit"]+.2*r["realized_profit"]+500*r["max_equity_drawdown"]

def run():
 frame=feature_frame(Path("data/history/binance")); candidates=[]
 for c in CANDIDATES:
  kw={k:v for k,v in c.items() if k!="name"}; folds=[]
  for start,end in FOLDS:
   result,_=replay(frame[(frame.index>=start)&(frame.index<end)],"controller_1.3",architecture="market_ladder",**kw)
   folds.append({"period":start[:4],"score":score(result),**result})
  scores=[f["score"] for f in folds]
  candidates.append({"candidate":c["name"],"folds":folds,"median_score":statistics.median(scores),"worst_score":min(scores),"stability_score":statistics.median(scores)+.35*min(scores)})
 selected=sorted(candidates,key=lambda x:x["stability_score"],reverse=True)[:3]
 holdout=frame[frame.index>="2026-01-01"]; tested=[]
 for finalist in selected:
  c=next(x for x in CANDIDATES if x["name"]==finalist["candidate"]); kw={k:v for k,v in c.items() if k!="name"}
  result,_=replay(holdout,"controller_1.3",architecture="market_ladder",**kw); tested.append({"candidate":c["name"],**result})
 report={"selection_rule":"median annual economic score plus 35% worst-year score","folds":FOLDS,"candidates":candidates,"selected_without_2026":[x["candidate"] for x in selected],"final_holdout_2026":tested}
 Path("data/validation/controller_1_3_walk_forward_report.json").write_text(json.dumps(report,indent=2),encoding="utf-8"); return report

if __name__=="__main__": print(json.dumps(run(),indent=2))
