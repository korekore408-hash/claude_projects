#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""build_lab.py — 別系統「ラボ」ページ(lab.html)のビルダ。

本番(today.html / build_today.py / daily.py / boatrace-daily.yml)には一切触れない
実験用の独立パイプライン。コミット済みデータだけで完結する:
  - predict_win_history.csv … 朝の学習モデルの各艇 p_win（race_id,枠番,p_win）
  - data/k{yymmdd}.csv       … 確定結果（展示タイム・進入・ST・天候・風・波・配当）

実装する3点:
  ① 展示反映の予想モデル … 朝 p_win を土台に、展示(展示タイム順位・進入の動き)＋
     気象(風×コース・波×コース)で条件付きロジット(Plackett–Luce)を再推定。
     前向き(forward-chain)で学習/評価を分割し、朝モデルとの的中率・回収率を比較。
  ② 潮汐×コース・風×場の特徴量 … 風向×コースの勝率表、海水場/淡水場のコース別勝率
     （潮汐の素地。実潮汐データ源は未接続のため該当場を明示）。
  ③ インタラクティブ・バックテスタ … 券種(3連単/2連単/2連複)・点数K・期間・賭け方を
     画面で変えて回収率(ROI)を即時再計算（過去の確定配当で評価）。
"""
import csv
import glob
import json
import math
import os
import sys
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))

# ── 会場コード（公式）
VENUE = {
    1: "桐生", 2: "戸田", 3: "江戸川", 4: "平和島", 5: "多摩川", 6: "浜名湖",
    7: "蒲郡", 8: "常滑", 9: "津", 10: "三国", 11: "びわこ", 12: "住之江",
    13: "尼崎", 14: "鳴門", 15: "丸亀", 16: "児島", 17: "宮島", 18: "徳山",
    19: "下関", 20: "若松", 21: "芦屋", 22: "福岡", 23: "唐津", 24: "大村",
}
NAME2CODE = {v: k for k, v in VENUE.items()}
# 水面種別（潮汐が効く＝海水/汽水。淡水は潮汐対象外）
SEAWATER = {3, 4, 6, 7, 8, 9, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24}


def _op(path):
    return open(path, encoding="cp932", errors="replace", newline="")


def _f(x):
    try:
        return float(str(x).strip())
    except Exception:
        return None


def _i(x):
    try:
        return int(str(x).strip())
    except Exception:
        return None


# ── 1) 朝 p_win を読む: race_id = {code:02d}{YYYYMMDD}{RR}
def load_pwin():
    pw = {}  # (code,date8,rr) -> {waku:p_win}
    path = os.path.join(HERE, "predict_win_history.csv")
    with _op(path) as f:
        r = csv.reader(f)
        next(r, None)
        for row in r:
            if len(row) < 3:
                continue
            rid = row[0].strip()
            if len(rid) < 12:
                continue
            code = _i(rid[0:2])
            date8 = rid[2:10]
            rr = _i(rid[10:12])
            waku = _i(row[1])
            p = _f(row[2])
            if None in (code, rr, waku, p):
                continue
            pw.setdefault((code, date8, rr), {})[waku] = p
    return pw


# ── 2) K-file を読む: 確定結果＋展示＋気象＋配当
def load_results():
    races = {}  # (code,date8,rr) -> dict
    for kf in sorted(glob.glob(os.path.join(HERE, "data", "k*.csv"))):
        with _op(kf) as f:
            rd = csv.DictReader(f)
            for row in rd:
                code = NAME2CODE.get((row.get("会場") or "").strip())
                if not code:
                    continue
                d = (row.get("日付") or "").strip().replace("/", "")
                if len(d) != 8:
                    continue
                rr = _i(row.get("レース"))
                waku = _i(row.get("艇番"))
                if None in (rr, waku) or not (1 <= waku <= 6):
                    continue
                key = (code, d, rr)
                rc = races.get(key)
                if rc is None:
                    rc = races[key] = {
                        "code": code, "date": d, "rr": rr, "boats": {},
                        "wx": {
                            "wd": (row.get("風向") or "").strip(),
                            "ws": _f(row.get("風速")),
                            "wave": _f(row.get("波高")),
                            "weather": (row.get("天候") or "").strip(),
                        },
                        "pay": {
                            "san": _i(row.get("3連単_配当")),
                            "nitan": _i(row.get("2連単_配当")),
                            "nifuku": _i(row.get("2連複_配当")),
                            "san_combo": (row.get("3連単_組合") or "").strip(),
                        },
                    }
                rc["boats"][waku] = {
                    "chaku": _i(row.get("着順")),
                    "et": _f(row.get("展示タイム")),        # 展示タイム（小さい=速い）
                    "shin": _i(row.get("進入コース")),       # 実際の進入コース
                    "st": _f(row.get("スタートタイミング")),
                }
    return races


# ── 風向(公式: 1..16 の方位番号 or 文字)を「向かい/追い」区分に
def wind_kind(wd):
    """1..16 の方位番号を 向かい風(head)/追い風(tail)/横(side) に粗く区分。
    公式の number は 1=北 を基準に時計回り。スタンド→水面の向きは場で異なるが、
    ラボでは『向かい風=11..15(南寄り)』の近似を用いる（inotaka の windLogRatio と同系）。
    """
    n = _i(wd)
    if n is None:
        return "na"
    if 11 <= n <= 15:
        return "head"
    if n in (1, 2, 3, 16):
        return "tail"
    return "side"


# ── 特徴量ベクトル（1艇ぶん）: 展示＋気象。朝 p_win は土台（別扱い）
def features(rc, waku):
    b = rc["boats"].get(waku, {})
    boats = rc["boats"]
    ets = [bb["et"] for bb in boats.values() if bb.get("et")]
    f = {}
    et = b.get("et")
    # 展示タイム順位（1=最速）→ 速いほど＋
    if et and ets:
        rank = 1 + sum(1 for e in ets if e < et)
        f["etRank"] = (3.5 - rank) / 2.5
        m = sum(ets) / len(ets)
        f["etDev"] = (m - et) * 10.0          # 平均より速い=＋（0.1秒=1.0）
    else:
        f["etRank"] = 0.0
        f["etDev"] = 0.0
    # 進入の動き（枠より内に入った=＋ / 外=−）。展示で進入が動いた分だけ効く
    shin = b.get("shin")
    f["shinMove"] = float(waku - shin) if shin else 0.0
    # 風×コース（向かい風は1号艇不利・外有利 / 追い風は逆の弱い傾向）
    ws = rc["wx"]["ws"] or 0.0
    wk = wind_kind(rc["wx"]["wd"])
    course = shin or waku
    wc = 0.0
    if wk == "head":
        wc = -ws / 10.0 if course == 1 else (ws / 20.0 if course >= 4 else 0.0)
    elif wk == "tail":
        wc = ws / 20.0 if course == 1 else (-ws / 30.0 if course >= 4 else 0.0)
    f["windCourse"] = wc
    # 波×コース（荒れ水面は1号艇不利・外有利）
    wave = rc["wx"]["wave"] or 0.0
    f["waveCourse"] = (-wave / 10.0 if course == 1 else (wave / 20.0 if course >= 4 else 0.0))
    return f


FEATS = ["etRank", "etDev", "shinMove", "windCourse", "waveCourse"]


# ── 条件付きロジット(Plackett–Luce 1着)で重みを学習
# score_i = log(p_win_i) + Σ w_k f_ik ; p_adj_i = softmax(score_i) over race
# 目的: 実際の1着艇の対数尤度を最大化（L2正則化つき・純Python勾配法）
def fit_model(samples, l2=1.0, lr=0.3, epochs=400):
    w = {k: 0.0 for k in FEATS}
    n = max(1, len(samples))
    for _ in range(epochs):
        grad = {k: 0.0 for k in FEATS}
        for s in samples:
            # s: list of (waku, logp_win, featdict), win_waku
            logits = []
            for (waku, lp, fd) in s["boats"]:
                sc = lp + sum(w[k] * fd[k] for k in FEATS)
                logits.append((waku, sc, fd))
            mx = max(sc for (_, sc, _) in logits)
            exps = [(waku, math.exp(sc - mx), fd) for (waku, sc, fd) in logits]
            Z = sum(e for (_, e, _) in exps) or 1.0
            probs = {waku: e / Z for (waku, e, _) in exps}
            win = s["win"]
            for k in FEATS:
                # ∂LL/∂w_k = f_win,k − Σ_i p_i f_ik
                fwin = next((fd[k] for (waku, _, fd) in logits if waku == win), 0.0)
                exp_f = sum(probs[waku] * fd[k] for (waku, _, fd) in logits)
                grad[k] += (fwin - exp_f)
        for k in FEATS:
            w[k] += lr * (grad[k] / n - l2 * w[k] / n)
    return w


def predict_adj(boats_lp_fd, w):
    """boats_lp_fd: list of (waku, logp_win, featdict) -> {waku: p_adj}"""
    logits = []
    for (waku, lp, fd) in boats_lp_fd:
        logits.append((waku, lp + sum(w[k] * fd[k] for k in FEATS)))
    mx = max(sc for (_, sc) in logits)
    exps = [(waku, math.exp(sc - mx)) for (waku, sc) in logits]
    Z = sum(e for (_, e) in exps) or 1.0
    return {waku: e / Z for (waku, e) in exps}


def main():
    pw = load_pwin()
    res = load_results()
    # 朝 p_win と結果の両方が揃うレースのみ（学習/評価対象）
    keys = sorted(k for k in pw if k in res)
    built = []
    for key in keys:
        rc = res[key]
        pwmap = pw[key]
        boats = []
        ok = True
        for waku in range(1, 7):
            p = pwmap.get(waku)
            b = rc["boats"].get(waku)
            if p is None or b is None:
                ok = False
                break
            lp = math.log(max(p, 1e-6))
            boats.append((waku, lp, features(rc, waku)))
        if not ok:
            continue
        win = None
        for waku, b in rc["boats"].items():
            if b.get("chaku") == 1:
                win = waku
                break
        if win is None:
            continue
        built.append({"key": key, "rc": rc, "pw": pwmap, "boats": boats, "win": win})

    if not built:
        print("build_lab: 学習データ無し（朝予想と結果の重なり日が無い）", file=sys.stderr)
        return 1

    # 前向き分割: 日付順に 60% 学習 / 40% 評価（leakage 防止）
    by_day = defaultdict(list)
    for r in built:
        by_day[r["key"][1]].append(r)
    days = sorted(by_day)
    cut = max(1, int(len(days) * 0.6))
    train_days, eval_days = set(days[:cut]), set(days[cut:])
    train = [r for r in built if r["key"][1] in train_days]
    ev = [r for r in built if r["key"][1] in eval_days]

    samples = [{"boats": r["boats"], "win": r["win"]} for r in train]
    w = fit_model(samples)

    # 評価: 朝 argmax vs 展示反映 argmax の1着的中率 + logloss/Brier
    def evaluate(rows):
        n = 0
        hit_pw = hit_adj = 0
        ll_pw = ll_adj = 0.0
        for r in rows:
            n += 1
            padj = predict_adj(r["boats"], w)
            pwn = {waku: math.exp(lp) for (waku, lp, _) in r["boats"]}
            zp = sum(pwn.values()) or 1.0
            pwn = {k: v / zp for k, v in pwn.items()}
            win = r["win"]
            if max(pwn, key=pwn.get) == win:
                hit_pw += 1
            if max(padj, key=padj.get) == win:
                hit_adj += 1
            ll_pw -= math.log(max(pwn[win], 1e-6))
            ll_adj -= math.log(max(padj[win], 1e-6))
        return {
            "n": n,
            "hit_pw": hit_pw / n, "hit_adj": hit_adj / n,
            "ll_pw": ll_pw / n, "ll_adj": ll_adj / n,
        }

    metrics = {"train": evaluate(train), "eval": evaluate(ev),
               "weights": w, "train_days": len(train_days), "eval_days": len(eval_days)}

    # ② 風向×コース勝率表／海水場・淡水場のコース別勝率（潮汐の素地）
    wind_tab = defaultdict(lambda: [0, 0])     # (kind,course)->[win,n]
    water_tab = defaultdict(lambda: [0, 0])    # (sea/fresh,course)->[win,n]
    for r in built:
        rc = r["rc"]
        wk = wind_kind(rc["wx"]["wd"])
        sea = "sea" if rc["code"] in SEAWATER else "fresh"
        for waku, b in rc["boats"].items():
            course = b.get("shin") or waku
            won = 1 if b.get("chaku") == 1 else 0
            wind_tab[(wk, course)][0] += won
            wind_tab[(wk, course)][1] += 1
            water_tab[(sea, course)][0] += won
            water_tab[(sea, course)][1] += 1

    def tab_out(t):
        return {f"{a}|{b}": {"win": v[0], "n": v[1],
                             "rate": round(v[0] / v[1], 4) if v[1] else 0.0}
                for (a, b), v in sorted(t.items())}

    # ③ バックテスタ用データ（評価期間中心・全期間も可）。クライアントが組合確率を再計算
    def race_row(r):
        rc = r["rc"]
        padj = predict_adj(r["boats"], w)
        pwn = {waku: math.exp(lp) for (waku, lp, _) in r["boats"]}
        zp = sum(pwn.values()) or 1.0
        fin = sorted(((b.get("chaku"), waku) for waku, b in rc["boats"].items()
                      if b.get("chaku")), key=lambda x: x[0])
        top3 = [waku for (_, waku) in fin[:3]]
        return {
            "d": rc["date"], "v": rc["code"], "r": rc["rr"],
            "pa": [round(padj.get(i, 0.0), 4) for i in range(1, 7)],
            "pw": [round(pwn.get(i, 0.0) / zp, 4) for i in range(1, 7)],
            "fin": top3,
            "p3": rc["pay"]["san"], "p2t": rc["pay"]["nitan"], "p2f": rc["pay"]["nifuku"],
            "sea": 1 if rc["code"] in SEAWATER else 0,
        }

    bt_rows = [race_row(r) for r in built if len(
        [1 for waku, b in r["rc"]["boats"].items() if b.get("chaku")]) >= 3]

    data = {
        "generated": None,
        "range": [days[0], days[-1]],
        "cut_day": days[cut] if cut < len(days) else days[-1],
        "metrics": metrics,
        "wind_tab": tab_out(wind_tab),
        "water_tab": tab_out(water_tab),
        "venues": VENUE,
        "feats": FEATS,
        "bt": bt_rows,
    }
    import datetime
    data["generated"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    out_json = os.path.join(HERE, "data", "lab", "lab_data.json")
    os.makedirs(os.path.dirname(out_json), exist_ok=True)
    with open(out_json, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    html = render_html(data)
    with open(os.path.join(HERE, "lab.html"), "w", encoding="utf-8") as f:
        f.write(html)

    m = metrics["eval"]
    print(f"build_lab: races(total)={len(built)} train={len(train)}({metrics['train_days']}d) "
          f"eval={len(ev)}({metrics['eval_days']}d)")
    print(f"  1着的中率  朝={m['hit_pw']*100:.1f}%  展示反映={m['hit_adj']*100:.1f}%  "
          f"(eval n={m['n']})")
    print(f"  logloss    朝={m['ll_pw']:.4f}  展示反映={m['ll_adj']:.4f}")
    print(f"  weights    {json.dumps({k: round(v,4) for k,v in w.items()}, ensure_ascii=False)}")
    print(f"  backtest rows={len(bt_rows)} -> {out_json}, lab.html")
    return 0


def render_html(data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return LAB_TEMPLATE.replace("/*__DATA__*/", payload)


LAB_TEMPLATE = r"""<!DOCTYPE html>
<html lang="ja"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>競艇ラボ（実験）</title>
<style>
 :root{--bg:#0f1115;--card:#1a1e27;--fg:#e8ecf3;--mut:#9aa6b8;--acc:#5b9dff;--good:#3ddc84;--bad:#ff6b6b;--line:#2a2f3a}
 *{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Hiragino Kaku Gothic ProN",Meiryo,sans-serif}
 .wrap{max-width:860px;margin:0 auto;padding:16px}
 h1{font-size:18px;margin:4px 0}h2{font-size:15px;margin:22px 0 8px;border-left:3px solid var(--acc);padding-left:8px}
 .mut{color:var(--mut)}.badge{display:inline-block;background:#2a2f3a;border-radius:4px;padding:1px 7px;font-size:12px;margin-left:6px}
 .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px;margin:10px 0}
 table{border-collapse:collapse;width:100%;font-size:13px}th,td{border:1px solid var(--line);padding:5px 8px;text-align:center}
 th{background:#20252f;color:var(--mut);font-weight:600}
 .kpi{display:flex;gap:14px;flex-wrap:wrap}.kpi .b{flex:1;min-width:120px;background:#20252f;border-radius:8px;padding:10px;text-align:center}
 .kpi .v{font-size:22px;font-weight:700}.kpi .v.good{color:var(--good)}.kpi .v.bad{color:var(--bad)}
 .ctl{display:flex;gap:16px;flex-wrap:wrap;align-items:center;margin:6px 0 12px}
 .ctl label{font-size:13px;color:var(--mut)}select,input[type=range]{vertical-align:middle}
 .seg{display:inline-flex;border:1px solid var(--line);border-radius:7px;overflow:hidden}
 .seg button{background:#20252f;color:var(--fg);border:0;padding:5px 11px;cursor:pointer;font-size:13px}
 .seg button.on{background:var(--acc);color:#001}
 .heat td{position:relative}.note{font-size:12px;color:var(--mut);margin-top:6px}
 .warn{background:#2a2410;border:1px solid #6b5a1a;color:#e8d58a;border-radius:8px;padding:8px 10px;font-size:12.5px}
</style></head><body><div class="wrap">
<h1>競艇ラボ<span class="badge">実験 / 本番とは独立</span></h1>
<div class="mut" id="sub"></div>

<div class="card warn">
 これは研究用の別系統ページです。本番アプリ(today.html)・日次ビルドには影響しません。
 予想・回収率は過去の確定データに基づく検証値で、的中・利益を保証しません。
</div>

<h2>① 展示反映の予想モデル <span class="mut" style="font-size:12px">朝 p_win ＋ 展示/気象の条件付きロジット再推定</span></h2>
<div class="card">
 <div class="kpi" id="kpi"></div>
 <div class="note" id="mnote"></div>
 <table id="wtab" style="margin-top:10px"><thead><tr><th>特徴量</th><th>重み</th><th>意味</th></tr></thead><tbody></tbody></table>
</div>

<h2>② 風×コース・水面(潮汐の素地)</h2>
<div class="card">
 <div class="mut" style="font-size:12.5px;margin-bottom:6px">風向×進入コースの1着率（全期間）</div>
 <table id="windtab" class="heat"></table>
 <div class="mut" style="font-size:12.5px;margin:14px 0 6px">海水/汽水場 vs 淡水場のコース別1着率（潮汐が効く候補＝海水/汽水場）</div>
 <table id="watertab" class="heat"></table>
 <div class="warn" style="margin-top:10px">潮汐×コースの本実装には潮汐データ源(満干・潮位)の接続が必要です（現状は未接続のため水面種別で代替表示）。接続すれば海水/汽水場のみ潮位フェーズを特徴量に追加できます。</div>
</div>

<h2>③ インタラクティブ・バックテスタ</h2>
<div class="card">
 <div class="ctl">
  <div><label>券種</label><div class="seg" id="bet"><button data-k="san" class="on">3連単</button><button data-k="nitan">2連単</button><button data-k="nifuku">2連複</button></div></div>
  <div><label>モデル</label><div class="seg" id="model"><button data-k="pa" class="on">展示反映</button><button data-k="pw">朝のみ</button></div></div>
  <div><label>賭け方</label><div class="seg" id="stake"><button data-k="flat" class="on">均等</button><button data-k="prob">確率比</button></div></div>
 </div>
 <div class="ctl">
  <div><label>点数(上位K): <b id="kval">2</b></label><br><input type="range" id="k" min="1" max="12" value="2"></div>
  <div><label>期間: <b id="pval">評価期間</b></label><br>
   <div class="seg" id="period"><button data-k="eval" class="on">評価期間</button><button data-k="30">30日</button><button data-k="all">全期間</button></div></div>
  <div><label>水面</label><div class="seg" id="water"><button data-k="all" class="on">全場</button><button data-k="sea">海水/汽水</button><button data-k="fresh">淡水</button></div></div>
 </div>
 <div class="kpi" id="btkpi"></div>
 <div class="note" id="btnote"></div>
</div>

<div class="mut" style="font-size:11.5px;margin:16px 0 30px" id="foot"></div>

<script>
const D=/*__DATA__*/;
const FEAT_DESC={etRank:"展示タイム順位(速いほど＋)",etDev:"展示タイム偏差(平均より速い＝＋)",shinMove:"進入の動き(枠より内＝＋)",windCourse:"風×コース",waveCourse:"波×コース"};
document.getElementById('sub').textContent=`対象 ${D.range[0]}–${D.range[1]} / 生成 ${D.generated} / 前向き分割 学習60%・評価40%(cut ${D.cut_day})`;

// ① KPI
(function(){
 const e=D.metrics.eval;
 const dHit=(e.hit_adj-e.hit_pw)*100, dLL=e.ll_pw-e.ll_adj;
 const kpi=document.getElementById('kpi');
 kpi.innerHTML=[
  ['評価レース数',e.n,''],
  ['1着的中 朝',(e.hit_pw*100).toFixed(1)+'%',''],
  ['1着的中 展示反映',(e.hit_adj*100).toFixed(1)+'%',dHit>=0?'good':'bad'],
  ['的中 差分',(dHit>=0?'+':'')+dHit.toFixed(1)+'pt',dHit>=0?'good':'bad'],
  ['logloss改善',(dLL>=0?'+':'')+dLL.toFixed(4),dLL>=0?'good':'bad'],
 ].map(([l,v,c])=>`<div class="b"><div class="mut">${l}</div><div class="v ${c}">${v}</div></div>`).join('');
 document.getElementById('mnote').textContent=`学習 ${D.metrics.train_days}日 / 評価 ${D.metrics.eval_days}日。差分>0＝展示反映が朝モデルを上回る（評価=未学習期間）。`;
 const tb=document.querySelector('#wtab tbody');
 tb.innerHTML=D.feats.map(k=>`<tr><td>${k}</td><td>${D.metrics.weights[k].toFixed(4)}</td><td class="mut">${FEAT_DESC[k]||''}</td></tr>`).join('');
})();

// ② heatmap tables
function heat(el,rows,cols,get){
 let h='<thead><tr><th></th>'+cols.map(c=>`<th>${c}</th>`).join('')+'</tr></thead><tbody>';
 for(const r of rows){h+=`<tr><th>${r.label}</th>`;for(const c of cols){const v=get(r.key,c);
   const rate=v?v.rate:null;const bg=rate==null?'':`background:rgba(91,157,255,${(rate*1.7).toFixed(3)})`;
   h+=`<td style="${bg}">${rate==null?'–':(rate*100).toFixed(1)+'%'}<br><span class="mut" style="font-size:10px">${v?('n='+v.n):''}</span></td>`;}h+='</tr>';}
 el.innerHTML=h+'</tbody>';
}
(function(){
 const C=[1,2,3,4,5,6];
 const wk=[['head','向かい風'],['tail','追い風'],['side','横風'],['na','無風/不明']];
 heat(document.getElementById('windtab'),wk.map(([k,l])=>({key:k,label:l})),C,(k,c)=>D.wind_tab[k+'|'+c]);
 const wt=[['sea','海水/汽水場'],['fresh','淡水場']];
 heat(document.getElementById('watertab'),wt.map(([k,l])=>({key:k,label:l})),C,(k,c)=>D.water_tab[k+'|'+c]);
})();

// ③ backtester
const S={bet:'san',model:'pa',stake:'flat',k:2,period:'eval',water:'all'};
function seg(id,key){document.querySelectorAll('#'+id+' button').forEach(b=>{
 b.onclick=()=>{S[key]=b.dataset.k;document.querySelectorAll('#'+id+' button').forEach(x=>x.classList.remove('on'));b.classList.add('on');run();};});}
['bet','model','stake','period','water'].forEach(id=>seg(id,id));
document.getElementById('k').oninput=e=>{S.k=+e.target.value;document.getElementById('kval').textContent=S.k;run();};

function combos(p,bet){ // p=[6] prob -> ranked combos with probability
 const idx=[1,2,3,4,5,6],out=[];
 if(bet==='san'){ // 3連単 i-j-k
  for(const i of idx)for(const j of idx){if(j===i)continue;for(const k of idx){if(k===i||k===j)continue;
   const pi=p[i-1],pj=p[j-1],pk=p[k-1];const den1=1-pi,den2=1-pi-pj;
   if(den1<=1e-6||den2<=1e-6)continue;const pr=pi*(pj/den1)*(pk/den2);
   out.push([`${i}-${j}-${k}`,pr,[i,j,k]]);}}
 }else if(bet==='nitan'){ // 2連単 i-j
  for(const i of idx)for(const j of idx){if(j===i)continue;const pi=p[i-1],pj=p[j-1];const d=1-pi;
   if(d<=1e-6)continue;out.push([`${i}-${j}`,pi*(pj/d),[i,j]]);}
 }else{ // 2連複 {i,j}
  for(let i=1;i<=6;i++)for(let j=i+1;j<=6;j++){const pi=p[i-1],pj=p[j-1];
   const pr=pi*(pj/Math.max(1-pi,1e-6))+pj*(pi/Math.max(1-pj,1e-6));out.push([`${i}=${j}`,pr,[i,j]]);}
 }
 out.sort((a,b)=>b[1]-a[1]);return out;
}
function matchWin(bet,combo,fin){ // did combo hit? fin=[1st,2nd,3rd] 艇番
 if(fin.length<2)return false;
 if(bet==='san'){if(fin.length<3)return false;return combo[0]===fin[0]&&combo[1]===fin[1]&&combo[2]===fin[2];}
 if(bet==='nitan'){return combo[0]===fin[0]&&combo[1]===fin[1];}
 const s=new Set(combo);return s.has(fin[0])&&s.has(fin[1]); // 2連複
}
function run(){
 const payKey={san:'p3',nitan:'p2t',nifuku:'p2f'}[S.bet];
 const cutDay=D.cut_day;
 let rows=D.bt.filter(r=>{
  if(S.water==='sea'&&!r.sea)return false;
  if(S.water==='fresh'&&r.sea)return false;
  if(S.period==='eval'&&r.d<cutDay)return false;
  if(S.period==='30'){const mx=D.range[1];if(dayDiff(r.d,mx)>30)return false;}
  return true;});
 let cost=0,ret=0,bets=0,hits=0,races=0;
 for(const r of rows){
  const pay=r[payKey];if(pay==null)continue;races++;
  const cs=combos(r[S.model],S.bet).slice(0,S.k);
  const probs=cs.map(c=>c[1]);const psum=probs.reduce((a,b)=>a+b,0)||1;
  let hit=false;
  cs.forEach((c,ix)=>{
   const stake=S.stake==='flat'?100:Math.max(1,Math.round(100*S.k*probs[ix]/psum));
   cost+=stake;bets++;
   if(matchWin(S.bet,c[2],r.fin)){ret+=pay/100*stake;hit=true;}
  });
  if(hit)hits++;
 }
 const roi=cost?ret/cost*100:0;
 const hitr=races?hits/races*100:0;
 document.getElementById('pval').textContent=S.period==='eval'?'評価期間':(S.period==='30'?'直近30日':'全期間');
 const k=document.getElementById('btkpi');
 k.innerHTML=[
  ['対象レース',races,''],
  ['購入点数',bets,''],
  ['的中率(レース)',hitr.toFixed(1)+'%',''],
  ['回収率(ROI)',roi.toFixed(1)+'%',roi>=100?'good':'bad'],
  ['収支',(ret-cost>=0?'+':'')+Math.round(ret-cost).toLocaleString()+'円',ret-cost>=0?'good':'bad'],
 ].map(([l,v,c])=>`<div class="b"><div class="mut">${l}</div><div class="v ${c}">${v}</div></div>`).join('');
 document.getElementById('btnote').textContent=`券種=${({san:'3連単',nitan:'2連単',nifuku:'2連複'})[S.bet]} / モデル=${S.model==='pa'?'展示反映':'朝のみ'} / 上位${S.k}点 / 賭け方=${S.stake==='flat'?'均等100円':'確率比(合計≒K×100円)'}。確定配当で評価。ROI100%超=理論上プラス。`;
}
function dayDiff(a,b){ // "yymmdd" diff in days (approx via Date)
 const f=s=>new Date(2000+ +s.slice(0,2),+s.slice(2,4)-1,+s.slice(4,6));
 return Math.round((f(b)-f(a))/86400000);
}
document.getElementById('foot').textContent=`データ: predict_win_history.csv(朝p_win)＋data/k*.csv(確定結果・展示・気象・配当)。モデル: 条件付きロジット(Plackett–Luce 1着, L2正則化, 前向き分割). backtest rows=${D.bt.length}.`;
run();
</script>
</div></body></html>
"""


if __name__ == "__main__":
    sys.exit(main())
