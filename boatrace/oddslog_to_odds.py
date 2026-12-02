# -*- coding: utf-8 -*-
"""オッズ時系列ログ（data/odds_log/oddslog_YYYYMMDD.csv）→ 確定オッズ（data/odds/odds_YYYYMMDD.csv）。

Cloudflare Worker(odds_logger.js)が「締切30分前〜締切+2分」を5分毎に記録した時系列から、
各 (レース×券種×組) について最終スナップショット（＝hhmm最大＝締切直前/直後の確定相当）を
1つ選び、バックテスト(backtest_ev.py)や10万円チャレンジが読む確定オッズCSVに変換する。

GitHub Actions が公式サイト(www.boatrace.jp)から直接取れなくなった(データセンターIP遮断・2026-11)
代替として、Cloudflare網から取った時系列を「前日確定オッズ」相当に落とすための後段。

入力列: date,hhmm,jcd,rno,close,kind(2t/2f/3t),combo,odds   （fetch_oddslog.py 出力）
出力列: race_id,bet_type,combo,odds,fetched_at              （fetch_odds.py と同一スキーマ）
  race_id = f"{jcd:02d}{YYYYMMDD}{rno:02d}"
  fetched_at = その組を採用したスナップショットの "YYYY-MM-DD HH:MM"（hhmm最大）

使い方:
  py -3 oddslog_to_odds.py --date 20261202
  py -3 oddslog_to_odds.py --all          # data/odds_log/ の全日付を変換
"""
import argparse
import csv
import glob
import os
import re

LOG_DIR = os.path.join("data", "odds_log")
OUT_DIR = os.path.join("data", "odds")


def convert_one(date):
    """1日分: oddslog_{date}.csv → odds_{date}.csv。書き出した行数を返す（0なら未作成）。"""
    src = os.path.join(LOG_DIR, f"oddslog_{date}.csv")
    if not os.path.exists(src):
        return 0
    # (race_id, bet_type, combo) -> (hhmm, odds)   hhmm が大きい方（締切直前）を採用
    best = {}
    with open(src, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            kind = (r.get("kind") or "").strip()
            combo = (r.get("combo") or "").strip()
            if kind not in ("2t", "2f", "3t") or not combo:
                continue
            try:
                jcd = int(r["jcd"]); rno = int(r["rno"])
                odds = float(r["odds"]); hhmm = r["hhmm"].strip()
            except (ValueError, KeyError, TypeError):
                continue
            if odds <= 0:
                continue
            rid = f"{jcd:02d}{date}{rno:02d}"
            key = (rid, kind, combo)
            prev = best.get(key)
            if prev is None or hhmm > prev[0]:
                best[key] = (hhmm, odds)
    if not best:
        return 0
    os.makedirs(OUT_DIR, exist_ok=True)
    out = os.path.join(OUT_DIR, f"odds_{date}.csv")
    d8 = f"{date[0:4]}-{date[4:6]}-{date[6:8]}"
    rows = []
    for (rid, bet, combo), (hhmm, odds) in best.items():
        fetched = f"{d8} {hhmm[:2]}:{hhmm[2:4]}" if re.fullmatch(r"\d{4}", hhmm) else d8
        rows.append([rid, bet, combo, odds, fetched])
    # race_id→券種→組 で安定ソート（差分を読みやすく）
    order = {"3t": 0, "2t": 1, "2f": 2}
    rows.sort(key=lambda x: (x[0], order.get(x[1], 9), x[2]))
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["race_id", "bet_type", "combo", "odds", "fetched_at"])
        w.writerows(rows)
    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="オッズ時系列ログ→確定オッズCSV 変換")
    ap.add_argument("--date", help="YYYYMMDD（省略時 --all）")
    ap.add_argument("--all", action="store_true", help="data/odds_log の全日付を変換")
    args = ap.parse_args()

    if args.date:
        dates = [args.date]
    else:
        dates = sorted(re.search(r"oddslog_(\d{8})", p).group(1)
                       for p in glob.glob(os.path.join(LOG_DIR, "oddslog_*.csv")))
    if not dates:
        print("変換対象なし（data/odds_log/ に oddslog_*.csv が無い）")
        return
    total = 0
    for d in dates:
        n = convert_one(d)
        total += n
        print(f"  {d}: {n}行 → data/odds/odds_{d}.csv" if n else f"  {d}: スナップショット無し（skip）")
    print(f"○ 変換完了: 計{total}行（{len(dates)}日分）")


if __name__ == "__main__":
    main()
