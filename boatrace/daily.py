# -*- coding: utf-8 -*-
"""
当日予想 デイリー実行（取得→変換→特徴量→予測→ページ生成を一括）
=========================================================================
朝の出走表（B-file）が出たら、これ1本で当日の予想ページを更新する。

  1. fetch_range : 指定日のB（出走表）＋前日のK（結果）を取得
  2. convert_all : 追加分を CSV 化
  3. features_player_history / features_race_relative / race_flags : 全期間 as-of 再計算
  4. 予測:
     4a. train<=260430 固定で全レース予測（直近=OOSのまま honest な的中率/回収率）
     4b. 前日まで全データで再学習した最新モデルで予測（学習を毎日追加）
     4c. 当日のレース行だけ最新モデルに差し替え（過去はそのまま＝評価は honest）
  5. build_today : 当日予想メインページ（携帯向け）
  6. build_viewer --last-days 14 : 直近14日の詳細ビューア（当日が既定表示）

注: 全期間ウォークフォワード（毎日全データ再学習）は約97分かかり非現実的なため、
    上記の「当日のみ最新モデル差し替え」で学習追加を実現。検証では再学習しても
    1着的中率は約0.567で頭打ち（直前情報なしモデルの構造的上限）。

使い方:
  py -3 daily.py                 # 今日（システム日付）
  py -3 daily.py --date 2026-06-16
"""

import argparse
import csv
import datetime
import os
import subprocess
import sys


def run(args, **kw):
    print(f"\n$ {' '.join(args)}")
    r = subprocess.run([sys.executable] + args, **kw)
    if r.returncode != 0:
        print(f"× 失敗 (exit {r.returncode}): {args}")
        sys.exit(r.returncode)


def run_optional(args, **kw):
    """失敗してもパイプライン全体は止めない（PDF/ビューア等の非必須生成物用）。
    例: Linux(GitHub Actions)では today.pdf の日本語フォント(msgothic.ttc)が無く落ちるが、
    クラウド配信に PDF は不要なので警告だけ出して続行し、today.html の commit を妨げない。"""
    print(f"\n$ {' '.join(args)}")
    r = subprocess.run([sys.executable] + args, **kw)
    if r.returncode != 0:
        print(f"⚠ スキップ（exit {r.returncode}・続行）: {args}")


def merge_today(today, base="predict_win.csv", latest="predict_win_latest.csv"):
    """当日のレース行だけ、最新モデル(前日まで学習)の予測に差し替える。
    過去レースは base（固定split）のまま＝直近の評価は honest OOS を維持。"""
    ymd = today.strftime("%Y%m%d")
    with open(latest, encoding="cp932") as f:
        lat = {(r["race_id"], r["枠番"]): r for r in csv.DictReader(f)}
    with open(base, encoding="cp932") as f:
        rows = list(csv.DictReader(f))
        fn = list(rows[0].keys())
    nrep = 0
    for i, r in enumerate(rows):
        if r["race_id"][2:10] == ymd:
            k = (r["race_id"], r["枠番"])
            if k in lat:
                rows[i] = lat[k]
                nrep += 1
    with open(base, "w", encoding="cp932", newline="", errors="replace") as f:
        w = csv.DictWriter(f, fieldnames=fn)
        w.writeheader()
        w.writerows(rows)
    print(f"  当日 {nrep} 行を最新モデル予測に差し替え")


def append_history(today, base="predict_win.csv", hist="predict_win_history.csv"):
    """当日のレース行の p_win（＝前日まで学習した最新モデル予測＝merge_today で当日に差し替え
    済みの値）を予測履歴に保存する。build_today がこれで過去日を「その日に当日として使った
    予測」に統一＝翌日以降も投資・回収がブレない（predict_win.csv は評価用の固定split で過去日を
    毎回上書きするため、履歴が無いと当日=最新／翌日=固定split でモデルが入れ替わってしまう）。
    列は最小限（race_id,枠番,p_win）。当日の再ビルドでは同じ (race_id,枠番) を上書き（last-write）。"""
    ymd = today.strftime("%Y%m%d")
    with open(base, encoding="cp932") as f:
        day_rows = [{"race_id": r["race_id"], "枠番": r["枠番"], "p_win": r.get("p_win", "")}
                    for r in csv.DictReader(f) if r["race_id"][2:10] == ymd]
    if not day_rows:
        print("  予測履歴: 当日行なし・保存スキップ")
        return
    existing = []
    if os.path.exists(hist):
        with open(hist, encoding="cp932") as f:
            existing = list(csv.DictReader(f))
    keyset = {(r["race_id"], r["枠番"]) for r in day_rows}
    merged = [r for r in existing if (r.get("race_id"), r.get("枠番")) not in keyset] + day_rows
    fn = ["race_id", "枠番", "p_win"]
    with open(hist, "w", encoding="cp932", newline="", errors="replace") as f:
        w = csv.DictWriter(f, fieldnames=fn)
        w.writeheader()
        w.writerows(merged)
    print(f"  予測履歴に当日 {len(day_rows)} 行を保存（累計 {len(merged)} 行）: {hist}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=None, help="対象日 YYYY-MM-DD（既定=今日）")
    args = ap.parse_args()

    today = (datetime.date.fromisoformat(args.date) if args.date
             else datetime.date.today())
    prev = today - datetime.timedelta(days=1)
    print(f"=== 当日予想デイリー: {today} ===")

    # 0. 前日・前々日Kの強制取り直し（再発防止）。
    #    ナイター場(蒲郡/若松/大村等)は終了が遅く、その日の夕方に取得したKは不完全版に
    #    なる（一部レースの着順・配当が欠落）。サマリー(当日/前日/前々日)はKの完走レース
    #    だけを集計するため、Kが後から埋まると前日・前々日の数字が動いてしまう。
    #    download_lzh は既存ファイルがあると再DLしないので、前日と前々日のKを消してから
    #    取り直し、完全版へ上書きする（前日だけでなく前々日も確定させ、数字のブレを止める）。
    prev2 = today - datetime.timedelta(days=2)
    prev_key = prev.strftime("%y%m%d")
    for _d in (prev, prev2):
        for ext in ("lzh", "txt", "csv"):
            p = os.path.join("data", f"k{_d.strftime('%y%m%d')}.{ext}")
            if os.path.exists(p):
                os.remove(p)
                print(f"  {_d} K 再取得のため削除: {p}")

    # 1. 取得（前々日〜前日Kで履歴を最新化 ＋ 当日Bで出走表）。当日Kはまだ無いので404でOK。
    run(["fetch_range.py", "--start", prev2.isoformat(),
         "--end", today.isoformat(), "--which", "both"])
    # 2. 変換（未変換のみ）
    run(["convert_all.py"])
    # 2a. B-fileフォールバック: 公式B-file(出走表LZH)が取れず data/b{当日}.csv が未生成の日、
    #     非公式OpenAPIから同形式CSVを生成して欠落を埋める（本物が有れば温存＝冪等）。
    #     これが無いと、公式B-file欠落日は当日ラインナップが作れず today.html の基準日が
    #     「最後にB-fileが取れた日」で凍結する（＝日付がずれる不具合の恒久対策）。
    #     OpenAPI today.json は「当日」専用なので、対象日がシステム日付と一致する時だけ実行。
    if today == datetime.date.today():
        run_optional(["fetch_openapi.py", "--bfile-fallback",
                      "--date", today.strftime("%Y%m%d")])
    # 2b. 非公式OpenAPIと公式B-fileの (艇番→登番) クロスチェックを毎日ログ化
    #     （data/openapi_crosscheck_log.csv に追記）。フォールバック本組込の前提条件＝
    #     n_diff=0 が数日続くのを自動で蓄積するための観測。OpenAPI today.json は「当日」専用
    #     なので、対象日がシステム日付と一致するときだけ実行。失敗してもパイプラインは止めない。
    if today == datetime.date.today():
        run_optional(["fetch_openapi.py", "--log", "--date", today.strftime("%Y%m%d")])
    # 2c. K-fileフォールバック: 公式K(結果LZH)が取れない日、OpenAPI results(日付別)から
    #     data/k{d}.csv を生成して欠落を埋める（本物K優先・冪等・中止/失格はfail-safe）。
    #     これが無いと公式K欠落日は着順・配当が焼けず、10万円チャレンジ・場別成績・前日/前々日の
    #     結果表示が止まる（公式サイト仕様変更＝boatrace.jp構造変化/od2リダイレクトの恒久対策）。
    #     前日(prev)から35日さかのぼり、K-CSVが無い日だけ生成（公式が生きていれば全スキップ）。
    if today == datetime.date.today():
        run_optional(["fetch_openapi.py", "--kfile-backfill",
                      "--end", prev.strftime("%Y%m%d"), "--days", "35"])
    # 2d. B-file（出走表）修復: 過去日の出走表が結果(K-file)と食い違う日を、api/v1 の日付別
    #     (確定)ファイルから再生成して直す。日跨ぎ直後(JST 0時台)のビルドが today.json 未更新の
    #     まま前日の番組を当日ファイルに焼いてしまい、以後固定化して「前日/前々日の開催場・内容が
    #     不一致」になる不具合の後始末（_raw の日付ガードで新規発生は停止済み・一致日は温存＝冪等）。
    #     結果(K)は日付別 results 由来で日ずれしない正解表なので、照合して誤り日だけを直せる。
    if today == datetime.date.today():
        run_optional(["fetch_openapi.py", "--bfile-heal",
                      "--end", prev.strftime("%Y%m%d"), "--days", "7"])
    # 2e. K-file（結果）修復: K-fileに「結果が空のまま固定された」レース（生成時まだ発走前/未確定
    #     だった開催場が status=K0・着順空で焼かれ、以後 write_kfile_fallback の既存スキップで固定）を
    #     api/v1 日付別(確定)から当該レースだけ埋め直す。例: 前々日の三国だけ着順・配当が出ず
    #     アプリで更新できない症状の後始末（確定済みレース・真の中止は温存＝冪等）。
    if today == datetime.date.today():
        run_optional(["fetch_openapi.py", "--kfile-heal",
                      "--end", prev.strftime("%Y%m%d"), "--days", "7"])
    # 3. 特徴量（全期間 as-of 再計算）
    run(["features_player_history.py"])
    # 当日の気象は「後で反映する」方針＝中立化（未反映）。場の荒れ度は構造的なので残す。
    run(["features_race_relative.py", "--neutral-weather-date", today.isoformat()])
    run(["race_flags.py"])
    # 4a. 評価用予測（train<=260430 固定。直近=OOSのまま honest な的中率/回収率）。
    run(["predict_combos.py", "--mode", "split", "--train-end", "260430"])
    # 4b. 当日用に「前日まで全データ」で再学習した最新モデルで予測（学習を毎日追加）。
    run(["predict_combos.py", "--mode", "split", "--train-end", prev_key,
         "--out", "predict_win_latest.csv"])
    # 4c. 当日のレース行だけ最新モデルの予測に差し替え（過去はそのまま）。
    merge_today(today)
    # 4d. 当日の最新モデル予測を履歴に保存＝過去日を「その日に当日として使った予測」で固定表示。
    #     これで当日/前日/前々日の投資・回収がモデル入れ替えでブレなくなる（build_today が読む）。
    append_history(today)
    # 5-7. ページ生成（HTMLアプリ ＋ 携帯どこでも用PDF ＋ 詳細ビューア）
    run(["build_today.py", "--date", today.isoformat()])
    # PDF/ビューアは非必須（クラウド配信不要）。失敗しても today.html の commit を止めない。
    run_optional(["build_today_pdf.py", "--date", today.isoformat()])
    run_optional(["build_viewer.py", "--last-days", "14"])

    print(f"\n○ 完了:")
    print("  today.html … 当日予想アプリ（自宅LAN配信や保存用）")
    print("  today.pdf  … 携帯でどこでも開ける当日予想（OneDrive同期で外出先もOK）")
    print("  viewer.html… 直近14日の詳細ビューア（PC向け）")


if __name__ == "__main__":
    main()
