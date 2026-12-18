"""Rebuild day-busyness RTT tables in dashboard.db from the shot tables.

Criterion (exact):
  1. For each day, median_probe2 = median(rtt_ms) of role='probe2' rows in
     cat1_ok_ranked ∪ cat2_rejected_11000 ∪ cat3_ok_no_rank
     (cat4 is a subset of cat2 keys → not double-counted).
  2. Sort days by median_probe2 descending (higher = busier).
  3. Split into 5 bins with bin_i = min(4, i * 5 // n_days):
       0 خیلی شلوغ, 1 شلوغ, 2 متوسط, 3 خلوت, 4 خیلی خلوت.

  python3 build_busyness.py [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import statistics
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / "dashboard.db"
LABELS = ("خیلی شلوغ", "شلوغ", "متوسط", "خلوت", "خیلی خلوت")
ROLES = ("probe1", "probe2", "key", "safety")

SCHEMA = """
CREATE TABLE IF NOT EXISTS day_busyness(
  day TEXT PRIMARY KEY,
  median_probe2 REAL NOT NULL,
  n_probe2 INTEGER NOT NULL,
  probe2_rtts TEXT NOT NULL,
  busyness TEXT NOT NULL,
  busyness_rank INTEGER NOT NULL,
  n_days INTEGER NOT NULL,
  rule TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS busyness_rtt_detail(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  busyness TEXT NOT NULL,
  busyness_rank INTEGER NOT NULL,
  host TEXT,
  host_group TEXT,
  account TEXT,
  role TEXT NOT NULL,
  rtt_ms INTEGER NOT NULL,
  sent_rel INTEGER,
  order_id TEXT,
  source_table TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_busy_detail_bin ON busyness_rtt_detail(busyness_rank, role);
CREATE INDEX IF NOT EXISTS ix_busy_detail_day ON busyness_rtt_detail(day);
CREATE TABLE IF NOT EXISTS busyness_rtt_summary(
  busyness TEXT NOT NULL,
  busyness_rank INTEGER NOT NULL,
  role TEXT NOT NULL,
  n INTEGER NOT NULL,
  mean_rtt REAL NOT NULL,
  min_rtt INTEGER NOT NULL,
  max_rtt INTEGER NOT NULL,
  days TEXT NOT NULL,
  median_probe2_days TEXT NOT NULL,
  rtts TEXT NOT NULL,
  PRIMARY KEY (busyness_rank, role)
);
CREATE VIEW IF NOT EXISTS v_busyness_day_rtt AS
  SELECT d.day, d.busyness, d.busyness_rank, d.median_probe2, d.n_probe2,
         x.role, count(*) AS n, avg(x.rtt_ms) AS mean_rtt,
         min(x.rtt_ms) AS min_rtt, max(x.rtt_ms) AS max_rtt
  FROM day_busyness d
  JOIN busyness_rtt_detail x ON x.day = d.day
  GROUP BY d.day, d.busyness, d.busyness_rank, d.median_probe2, d.n_probe2, x.role;
"""

RULE = (
    "median(probe2 rtt_ms) per day from cat1∪cat2∪cat3; "
    "sort desc; bin=min(4, i*5//n_days); "
    "labels=خیلی شلوغ,شلوغ,متوسط,خلوت,خیلی خلوت"
)


def load_shots(con: sqlite3.Connection) -> list[dict]:
    con.row_factory = sqlite3.Row
    rows = []
    for table in ("cat1_ok_ranked", "cat2_rejected_11000", "cat3_ok_no_rank"):
        for r in con.execute(
            f"select day, host, host_group, account, role, rtt_ms, sent_rel, order_id "
            f"from {table} where rtt_ms is not null"
        ):
            d = dict(r)
            d["source_table"] = table
            rows.append(d)
    return rows


def classify(shots: list[dict]) -> dict[str, dict]:
    by_day: dict[str, list[int]] = {}
    for s in shots:
        if s["role"] == "probe2":
            by_day.setdefault(s["day"], []).append(int(s["rtt_ms"]))
    if not by_day:
        raise SystemExit("no probe2 rtt rows in dashboard.db")
    days = sorted(by_day)
    n = len(days)
    ranked = sorted(
        ((d, statistics.median(by_day[d]), by_day[d]) for d in days),
        key=lambda t: (-t[1], t[0]),
    )
    out = {}
    for i, (day, med, vals) in enumerate(ranked):
        rank = min(4, i * 5 // n)
        out[day] = {
            "day": day,
            "median_probe2": float(med),
            "n_probe2": len(vals),
            "probe2_rtts": ",".join(str(x) for x in sorted(vals)),
            "busyness": LABELS[rank],
            "busyness_rank": rank + 1,
            "n_days": n,
            "rule": RULE,
        }
    return out


def summaries(day_map: dict[str, dict], shots: list[dict]) -> list[dict]:
    buckets: dict[tuple[int, str], list[int]] = {}
    days_of: dict[int, list[str]] = {}
    meds_of: dict[int, list[str]] = {}
    for s in shots:
        info = day_map[s["day"]]
        br = info["busyness_rank"]
        days_of.setdefault(br, [])
        if info["day"] not in days_of[br]:
            days_of[br].append(info["day"])
            meds_of.setdefault(br, []).append(
                f"{info['day']}={info['median_probe2']:g}"
            )
        for role in (s["role"], "ALL"):
            buckets.setdefault((br, role), []).append(int(s["rtt_ms"]))
    rows = []
    for br in range(1, 6):
        label = LABELS[br - 1]
        for role in list(ROLES) + ["ALL"]:
            xs = buckets.get((br, role), [])
            if not xs:
                continue
            rows.append({
                "busyness": label,
                "busyness_rank": br,
                "role": role,
                "n": len(xs),
                "mean_rtt": sum(xs) / len(xs),
                "min_rtt": min(xs),
                "max_rtt": max(xs),
                "days": ",".join(days_of.get(br, [])),
                "median_probe2_days": ",".join(meds_of.get(br, [])),
                "rtts": ",".join(str(x) for x in sorted(xs)),
            })
    return rows


def write_db(con: sqlite3.Connection, day_map: dict[str, dict], shots: list[dict],
             sums: list[dict], dry: bool) -> None:
    print(f"days: {len(day_map)}; shots with rtt: {len(shots)}; summary rows: {len(sums)}")
    for d in sorted(day_map, key=lambda x: day_map[x]["busyness_rank"]):
        i = day_map[d]
        print(f"  {i['busyness_rank']}. {i['busyness']:10s} {d}  "
              f"median_probe2={i['median_probe2']:g} n_p2={i['n_probe2']}")
    if dry:
        return
    con.executescript(SCHEMA)
    with con:
        con.execute("delete from day_busyness")
        con.execute("delete from busyness_rtt_detail")
        con.execute("delete from busyness_rtt_summary")
        for i in day_map.values():
            con.execute(
                "insert into day_busyness(day, median_probe2, n_probe2, probe2_rtts, "
                "busyness, busyness_rank, n_days, rule) values (?,?,?,?,?,?,?,?)",
                (i["day"], i["median_probe2"], i["n_probe2"], i["probe2_rtts"],
                 i["busyness"], i["busyness_rank"], i["n_days"], i["rule"]),
            )
        for s in shots:
            info = day_map[s["day"]]
            con.execute(
                "insert into busyness_rtt_detail("
                "day, busyness, busyness_rank, host, host_group, account, role, "
                "rtt_ms, sent_rel, order_id, source_table) values (?,?,?,?,?,?,?,?,?,?,?)",
                (s["day"], info["busyness"], info["busyness_rank"], s["host"],
                 s["host_group"], s["account"], s["role"], int(s["rtt_ms"]),
                 s["sent_rel"], s["order_id"], s["source_table"]),
            )
        for r in sums:
            con.execute(
                "insert into busyness_rtt_summary("
                "busyness, busyness_rank, role, n, mean_rtt, min_rtt, max_rtt, "
                "days, median_probe2_days, rtts) values (?,?,?,?,?,?,?,?,?,?)",
                (r["busyness"], r["busyness_rank"], r["role"], r["n"], r["mean_rtt"],
                 r["min_rtt"], r["max_rtt"], r["days"], r["median_probe2_days"], r["rtts"]),
            )
    print(f"written tables day_busyness / busyness_rtt_detail / busyness_rtt_summary → {DB_PATH}")


def export_json(con: sqlite3.Connection) -> dict:
    con.row_factory = sqlite3.Row
    days = [dict(r) for r in con.execute(
        "select * from day_busyness order by busyness_rank, median_probe2 desc, day")]
    summary = [dict(r) for r in con.execute(
        "select * from busyness_rtt_summary order by busyness_rank, "
        "case role when 'probe1' then 1 when 'probe2' then 2 when 'key' then 3 "
        "when 'safety' then 4 else 5 end")]
    detail = [dict(r) for r in con.execute(
        "select day, busyness, busyness_rank, host, role, rtt_ms, order_id, source_table "
        "from busyness_rtt_detail order by busyness_rank, day, "
        "case role when 'probe1' then 1 when 'probe2' then 2 when 'key' then 3 "
        "when 'safety' then 4 else 5 end, rtt_ms")]
    return {"rule": RULE, "labels": list(LABELS), "days": days,
            "summary": summary, "detail": detail}


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--json-out", default="")
    opt = ap.parse_args()
    con = sqlite3.connect(DB_PATH)
    shots = load_shots(con)
    day_map = classify(shots)
    # drop shots whose day somehow has no probe2 (should not happen)
    shots = [s for s in shots if s["day"] in day_map]
    sums = summaries(day_map, shots)
    write_db(con, day_map, shots, sums, opt.dry_run)
    if not opt.dry_run:
        payload = export_json(con)
        if opt.json_out:
            Path(opt.json_out).write_text(
                json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
            print("json:", opt.json_out)
        else:
            # default sidecar next to db for dashboard rebuild
            out = DB_PATH.with_name("busyness.json")
            out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                           encoding="utf-8")
            print("json:", out)
    con.close()


if __name__ == "__main__":
    main()
