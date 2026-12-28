# -*- coding: utf-8 -*-
"""
非公式 OpenAPI 出走表（④ フォールバック/クロスチェック）
-------------------------------------------------------------------------
公式の番組表(B-file, LZH)が主データ。本モジュールはその「保険」と「発走時刻」用。

取得元: https://boatraceopenapi.github.io/api/v1/{YYYY}/{YYYYMMDD}.json（当日は today.json）
  旧 programs/v2・results/v2 は 2026-12 に Deprecated → 配信停止（12-02で凍結し「更新が止まる」
  障害が発生）したため、統合フィード api/v1 に移行。1日1ファイルに 出走表/直前/結果/払戻を内包。
  ※ 主データ(歴史的結果K・出走表B)は公式LZHのまま。ここは置換しない（欠落日の保険）。

用途:
  1. fetch_start_times(): race_id -> "HH:MM"（締切＝発走予定時刻）。
     ※2026-07-20から主ソースは公式B-fileの『電話投票締切予定』(build_today.bfile_start_times)。
     ここはB-fileが読めない時のフォールバック（フィードは丸1日止まることがある）。
  2. fetch_programs(): 正規化した当日出走表。公式Bが取れない時のフォールバック源／
     艇番・登番のクロスチェック用。
  3. CLI（crosscheck）: 同一日の OpenAPI 由来と B-file 由来の (艇番→登番) を突き合わせ、
     差分0なら「フォールバックに使える」ことを確認する。

通信失敗時はすべて空（呼び出し側は公式Bにフォールバック）＝サイト/予想は止めない。

使い方:
  py -3 fetch_openapi.py                 # 当日の B-file とクロスチェック
  py -3 fetch_openapi.py --date 2026-06-27
  py -3 fetch_openapi.py --times         # race_id と発走時刻を一覧表示
"""
import datetime
import re
import time

import requests

# 新 api/v1（統合フィード）。当日は today.json（約10分間隔で更新）、過去日は確定ファイル。
# 1ファイルに programs.stadiums.{場}.races.{R}.{stadium_number,race_number,date,closed_at,
#   grade_number,day_number,racers:{<枠>:{...}},preview:{...},result:{...}} を内包。
API_TODAY_URL = "https://boatraceopenapi.github.io/api/v1/today.json"
API_DAY_URL = "https://boatraceopenapi.github.io/api/v1/{y}/{ymd}.json"
HEADERS = {"User-Agent": "Mozilla/5.0 (boatrace-study-script)"}

# grade_number → 表示グレード（codes.md: 1SG 2G1 3G2 4G3 5一般 6PG1。旧programs/v2とは別採番）。
_GRADE_NUM = {1: "SG", 2: "G1", 3: "G2", 4: "G3", 5: "一般", 6: "PG1"}
# weather_number → 天候名 / 交換部品 number → 略称（codes.md）。build_today exView がこの文字列を表示。
_WEATHER_NUM = {1: "晴", 2: "曇り", 3: "雨", 4: "雪", 5: "霧", 6: "台風", 99: "その他"}
_PART_NUM = {1: "ピストン", 2: "リング", 3: "電気", 4: "キャブ", 5: "シリンダ",
             6: "シャフト", 7: "ギヤ", 8: "キャリボ"}

# フィードは GitHub Pages 静的配信で、たまに一瞬 空/未更新 を返す。その1回で
# 締切時刻が全消えするのを防ぐため、取得を数回リトライ（指数バックオフ）する。
_MAX_TRIES = 4
_BACKOFF = (2, 4, 8)   # 秒

_DAY_CACHE = {}        # date_str('' or YYYYMMDD) -> その日のJSON全体（1プロセス内メモ・重複取得回避）


def _today_ymd():
    return datetime.date.today().strftime("%Y%m%d")


def _day_json(date_str=None):
    """api/v1 の「その日1ファイル」を取得して dict を返す。失敗/未配信(404)は None。
    date_str 省略/今日JST は today.json（更新中）、過去日は {YYYY}/{YYYYMMDD}.json（確定）。
    1プロセス内でメモ（同日を programs/results 等が何度も参照するため）。"""
    key = date_str or ""
    if key in _DAY_CACHE:
        return _DAY_CACHE[key]
    url = (API_TODAY_URL if (not date_str or date_str == _today_ymd())
           else API_DAY_URL.format(y=date_str[:4], ymd=date_str))
    last, result = "?", None
    for i in range(_MAX_TRIES):
        try:
            res = requests.get(url, headers=HEADERS, timeout=30)
        except requests.RequestException as e:
            last = f"通信失敗 {type(e).__name__}"
        else:
            if res.status_code == 404:
                last = "HTTP 404（未配信日）"; break        # その日は無い＝即終了（リトライ不要）
            if res.status_code != 200:
                last = f"HTTP {res.status_code}"
            else:
                try:
                    j = res.json()
                except ValueError:
                    last = "JSON parse 失敗"
                else:
                    if ((j.get("programs") or {}).get("stadiums")):
                        result = j; break
                    last = "stadiums 空"
        if i < _MAX_TRIES - 1:
            time.sleep(_BACKOFF[min(i, len(_BACKOFF) - 1)])
    if result is None and not last.startswith("HTTP 404"):
        print(f"  [fetch_openapi] api/v1 取得できず（{_MAX_TRIES}回試行）: {last}")
    _DAY_CACHE[key] = result
    return result


def _iter_races(day):
    """day JSON から各レースの生dict（stadium_number/race_number/closed_at/racers/preview/result…）を列挙。"""
    for sv in (((day or {}).get("programs") or {}).get("stadiums") or {}).values():
        for race in ((sv or {}).get("races") or {}).values():
            if race:
                yield race


def _racers_list(obj):
    """racers（枠番キーのオブジェクト）を entry_number 昇順の list に。無ければ []。"""
    out = list(((obj or {}).get("racers") or {}).values())
    out.sort(key=lambda r: (r.get("entry_number") is None, r.get("entry_number") or 0))
    return out


def _raw(date_str=None):
    """api/v1 を旧 programs/v2 互換の「当日出走表 list」に変換して返す。失敗/未配信は []。
    各要素は旧フラット形式（race_stadium_number, race_number, race_date, race_closed_at,
    race_grade_number, race_day_number, boats:[{racer_*}]）＝下流(fetch_programs等)は無改修で動く。"""
    day = _day_json(date_str)
    if not day:
        if date_str:
            print(f"  [fetch_openapi] 要求日 {date_str} の api/v1 が未配信/空（発走時刻が付きません）")
        return []
    # today.json は日跨ぎ直後（JST 0時〜フィード更新まで）にまだ「前日」を配信していることがある。
    # 要求日を明示した場合は、実データの日付が一致するレースだけを採用し、前日のレースを要求日の
    # 出走表に取り違える「日ずれ（前日の番組を当日として焼く）」を防ぐ。未配信なら [] を返し、
    # build_today は直近のデータ実在日へ安全フォールバックする（＝幽霊日付・内容不一致を作らない）。
    want = date_str.replace("-", "") if date_str else None
    out = []
    for race in _iter_races(day):
        if want:
            rd = str(race.get("date") or "").replace("-", "")
            if rd and rd != want:
                continue
        boats = []
        for r in _racers_list(race):
            boats.append({
                "racer_boat_number": r.get("entry_number"),
                "racer_number": r.get("number"),
                "racer_name": r.get("name", ""),
                "racer_class_number": r.get("rank_number"),
                "racer_age": r.get("age"),
                "racer_weight": r.get("weight"),
                "racer_national_top_1_percent": r.get("national_win_rate"),
                "racer_national_top_2_percent": r.get("national_top_2_percent"),
                "racer_local_top_1_percent": r.get("local_win_rate"),
                "racer_local_top_2_percent": r.get("local_top_2_percent"),
                "racer_assigned_motor_number": r.get("motor_number"),
                "racer_assigned_motor_top_2_percent": r.get("motor_top_2_percent"),
                "racer_assigned_boat_number": r.get("boat_number"),
                "racer_assigned_boat_top_2_percent": r.get("boat_top_2_percent"),
                "racer_flying_count": r.get("flying_count"),
                "racer_late_count": r.get("late_count"),
            })
        out.append({
            "race_stadium_number": race.get("stadium_number"),
            "race_number": race.get("race_number"),
            "race_date": race.get("date"),
            "race_closed_at": race.get("closed_at"),
            "race_grade_number": race.get("grade_number"),
            "race_day_number": race.get("day_number"),      # 日目（旧フィードには無かった）
            "boats": boats,
        })
    return out


def fetch_programs(date_str=None):
    """正規化した当日出走表を返す。失敗時 []。
    各要素: {race_id, code, race_no, date, closed_at, hm(発走HH:MM), grade, boats:[...]}
      boats[i] = {艇番, 登番, 選手名, 級別num, 全国勝率, 当地勝率, モーター番号}
    race_id は他モジュールと同形式: 場コード2桁 + YYYYMMDD + レース2桁。"""
    out = []
    for p in _raw(date_str):
        try:
            code = f"{int(p['race_stadium_number']):02d}"
            race_no = int(p["race_number"])
            ymd = p["race_date"].replace("-", "")
        except (KeyError, ValueError, TypeError):
            continue
        race_id = f"{code}{ymd}{race_no:02d}"
        closed = str(p.get("race_closed_at") or "")
        m = re.search(r"(\d{1,2}):(\d{2})", closed)
        hm = f"{int(m.group(1)):d}:{m.group(2)}" if m else ""
        boats = []
        for b in p.get("boats", []):
            boats.append({
                "艇番": b.get("racer_boat_number"),
                "登番": b.get("racer_number"),
                "選手名": b.get("racer_name", ""),
                "級別num": b.get("racer_class_number"),
                "全国勝率": b.get("racer_national_top_1_percent"),
                "当地勝率": b.get("racer_local_top_1_percent"),
                "モーター番号": b.get("racer_assigned_motor_number"),
                # 持ちフライング(F数)/出遅れ(L数): 選手が現在保有する事故点（期内・斡旋停止に直結）。
                # 今節フライング（この開催内）とは別物。フィールドが無い時は None（表示しない）。
                "F数": b.get("racer_flying_count"),
                "L数": b.get("racer_late_count"),
            })
        out.append({
            "race_id": race_id, "code": code, "race_no": race_no,
            "date": p["race_date"], "closed_at": closed, "hm": hm,
            "grade": _GRADE_NUM.get(p.get("race_grade_number"), "一般"),
            "boats": boats,
        })
    return out


def fetch_start_times(date_str=None):
    """race_id -> "HH:MM"（締切＝発走予定時刻）。失敗時 {}。build_today から import して使う。"""
    return {p["race_id"]: p["hm"] for p in fetch_programs(date_str) if p["hm"]}


def fetch_flying(date_str=None):
    """race_id -> [F数×6]（艇番1..6順・選手の持ちフライング）。当日のみ・失敗/欠損時は空 {}。
    「持ちフライング」＝選手が現在保有するフライング事故点（期内・次のFで即帰郷/斡旋停止のリスク）。
    今節フライング（この開催中のF・B-fileの今節成績由来）とは別物。build_today が当日レースに付与。
    フィードにF数が無い/全艇 None のレースは載せない（＝表示しない・縮退安全）。"""
    out = {}
    for p in fetch_programs(date_str):
        arr = [None] * 6
        for b in p.get("boats", []):
            try:
                i = int(b.get("艇番")) - 1
            except (TypeError, ValueError):
                continue
            if 0 <= i < 6:
                f = b.get("F数")
                try:
                    arr[i] = int(f) if f is not None else None
                except (TypeError, ValueError):
                    arr[i] = None
        if any(v is not None for v in arr):
            out[p["race_id"]] = arr
    return out


def fetch_previews(date_str=None):
    """api/v1 の preview(直前情報=展示) を race_id -> ex dict に変換。展示未実施レースは載せない。
    ex = {time:[6], tilt:[6], course:[6], st:[6], parts:[[略称..] or None ×6],
          weather:{tenki, winddir, wind, wave, temp, stabilizer}}
      ＝ fetch_before.parse_beforeinfo と同形式で、build_today の展示パネル(exView)がそのまま描画。
    枠番(entry_number 1..6)順に 0..5 へ格納。展示タイムが1艇も無いレースは展示前＝載せない。
    公式 www.boatrace.jp のブロック時でも、GitHub Actions から展示を日次ビルドに焼き込める。"""
    out = {}
    day = _day_json(date_str)
    if not day:
        return out
    for race in _iter_races(day):
        pv = race.get("preview") or {}
        rl = _racers_list(pv)
        if not rl:
            continue
        time_, tilt = [None] * 6, [None] * 6
        course, st, parts = [None] * 6, [None] * 6, [None] * 6
        any_t = False
        for r in rl:
            try:
                i = int(r.get("entry_number")) - 1
            except (TypeError, ValueError):
                continue
            if not 0 <= i < 6:
                continue
            et = r.get("exhibition_time")
            if et is not None:
                time_[i] = et
                any_t = True
            tilt[i] = r.get("tilt_adjustment")
            course[i] = r.get("course_number")
            st[i] = r.get("start_timing")
            names = [_PART_NUM.get(p.get("number"), str(p.get("number")))
                     for p in (r.get("parts") or []) if (p or {}).get("number") is not None]
            parts[i] = names or None
        if not any_t:
            continue                                   # 展示タイムが1艇も無い＝展示前（載せない）
        try:
            rid = f"{int(race['stadium_number']):02d}{str(race.get('date') or '').replace('-', '')}{int(race['race_number']):02d}"
        except (KeyError, ValueError, TypeError):
            continue
        out[rid] = {
            "time": time_, "tilt": tilt, "course": course, "st": st, "parts": parts,
            "weather": {
                "tenki": _WEATHER_NUM.get(pv.get("weather_number")),
                "winddir": pv.get("wind_direction_number"),
                "wind": pv.get("wind_speed"),
                "wave": pv.get("wave_height"),
                "temp": pv.get("air_temperature"),
                "stabilizer": None,                    # 安定板使用の有無はフィードに無い
            },
        }
    return out


# ============================================================
# B-file フォールバック: 公式 B-file(出走表) が取得できない日、OpenAPI フィードから
# fetch_range.py が保存するのと同形式の「番組表CSV行」を生成する。
#   クロスチェック(data/openapi_crosscheck_log.csv)で (艇番→登番) が B-file と n_diff=0
#   で一致し続けているため、B-file 欠落時の代替入力として妥当。OpenAPI は「当日」専用
#   フィードなので、対象日が当日のときのみ有効（過去日は空）。
#   欠損フィールドは "" にする（下流の to_float は "" を None 扱いで縮退安全）。
# ============================================================

# 場コード(int) → 会場名。features_* は 会場名→コード で突合するため名称で出力する。
_CODE_TO_VENUE = {
    1: "桐生", 2: "戸田", 3: "江戸川", 4: "平和島", 5: "多摩川", 6: "浜名湖",
    7: "蒲郡", 8: "常滑", 9: "津", 10: "三国", 11: "びわこ", 12: "住之江",
    13: "尼崎", 14: "鳴門", 15: "丸亀", 16: "児島", 17: "宮島", 18: "徳山",
    19: "下関", 20: "若松", 21: "芦屋", 22: "福岡", 23: "唐津", 24: "大村",
}
# OpenAPI racer_class_number(1..4) → 公式級別ラベル（B-file 級別 と同形式）。
_CLASS_NUM_TO_LABEL = {1: "A1", 2: "A2", 3: "B1", 4: "B2"}


# data/b{yymmdd}.csv の正式な列（to_csv.convert_program 出力・cp932・18列）。
# ★日付列は無い（features_player_history はファイル名YYMMDDから日付を導く）。
BFILE_COLUMNS = [
    "会場", "レース", "艇番", "登番", "選手名", "年齢", "支部", "体重", "級別",
    "全国勝率", "全国2率", "当地勝率", "当地2率", "モーター番号", "モーター2率",
    "ボート番号", "ボート2率", "今節成績ほか",
]


def program_rows_for_bfile(date_str):
    """OpenAPI フィードから B-file 番組表CSV(data/b*.csv)と同じ列の行リストを返す
    （失敗/非当日は []）。列は BFILE_COLUMNS（18列・日付列なし）。
    下流が使う列を優先し、未提供列は ""（to_float は "" を None 扱いで縮退安全）。"""
    def g(d, *keys):
        """最初に見つかった非None値を返す（フィールド名ゆらぎ対策）。無ければ ""。"""
        for k in keys:
            v = d.get(k)
            if v is not None:
                return v
        return ""

    rows = []
    for p in _raw(date_str):
        try:
            code = int(p["race_stadium_number"])
            race_no = int(p["race_number"])
        except (KeyError, ValueError, TypeError):
            continue
        venue = _CODE_TO_VENUE.get(code, "")
        for b in p.get("boats", []):
            cls = _CLASS_NUM_TO_LABEL.get(b.get("racer_class_number"), "")
            reg = b.get("racer_number")
            rows.append({
                "会場": venue, "レース": race_no,
                "艇番": g(b, "racer_boat_number"),
                "登番": (str(reg) if reg is not None else ""),
                "選手名": g(b, "racer_name"),
                "年齢": g(b, "racer_age"),
                "支部": "",
                "体重": g(b, "racer_weight"),
                "級別": cls,
                "全国勝率": g(b, "racer_national_top_1_percent"),
                "全国2率": g(b, "racer_national_top_2_percent"),
                "当地勝率": g(b, "racer_local_top_1_percent"),
                "当地2率": g(b, "racer_local_top_2_percent"),
                "モーター番号": g(b, "racer_assigned_motor_number"),
                "モーター2率": g(b, "racer_assigned_motor_top_2_percent",
                                 "racer_motor_top_2_percent"),
                "ボート番号": g(b, "racer_assigned_boat_number", "racer_boat_number_assigned"),
                "ボート2率": g(b, "racer_assigned_boat_top_2_percent",
                               "racer_boat_top_2_percent"),
                "今節成績ほか": "",
            })
    return rows


def write_bfile_fallback(date_str, force=False):
    """公式B-fileが無い日、OpenAPIから data/b{yymmdd}.csv を生成する（cp932・18列）。
    既に非空の data/b{yymmdd}.csv があれば生成しない（本物のB-fileを優先）＝冪等。
    戻り値: 書き出した行数（スキップ/失敗時 0）。daily.py から当日分だけ呼ぶ想定。"""
    import csv
    import os
    yymmdd = date_str[2:4] + date_str[4:6] + date_str[6:8]
    path = f"data/b{yymmdd}.csv"
    if not force and os.path.exists(path) and os.path.getsize(path) > 0:
        print(f"  [bfile-fallback] {path} 既存（本物B-file優先）— スキップ")
        return 0
    rows = program_rows_for_bfile(date_str)
    if not rows:
        print(f"  [bfile-fallback] OpenAPI 0件（当日データ無し/通信失敗）— 生成せず")
        return 0
    os.makedirs("data", exist_ok=True)
    # cp932 に無い文字（稀な人名漢字等）は "?" に置換して落とさない（errors="replace"）。
    with open(path, "w", encoding="cp932", newline="", errors="replace") as f:
        w = csv.DictWriter(f, fieldnames=BFILE_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    print(f"  [bfile-fallback] {path} を OpenAPI から生成: {len(rows)}行")
    return len(rows)


def _bfile_roster(yymmdd):
    """data/b{yymmdd}.csv（出走表）→ {(会場,レース,艇番): 登番}。無ければ None。"""
    import csv
    import os
    path = f"data/b{yymmdd}.csv"
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    out = {}
    try:
        with open(path, encoding="cp932", errors="replace") as f:
            for r in csv.DictReader(f):
                out[(r.get("会場"), r.get("レース"), r.get("艇番"))] = r.get("登番")
    except OSError:
        return None
    return out


def _kfile_roster(yymmdd):
    """data/k{yymmdd}.csv（結果＝実際に出走した艇の正解表）→ {(会場,レース,艇番): 登番}。無ければ None。"""
    import csv
    import os
    path = f"data/k{yymmdd}.csv"
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    out = {}
    try:
        with open(path, encoding="cp932", errors="replace") as f:
            for r in csv.DictReader(f):
                reg = r.get("登番")
                if reg:
                    out[(r.get("会場"), r.get("レース"), r.get("艇番"))] = reg
    except OSError:
        return None
    return out


def heal_bfiles(end_ymd=None, days=7):
    """過去日の B-file(出走表) が K-file(結果)の実ロスターと食い違う日を検出し、api/v1 の
    日付別ファイルから正しい出走表を再生成して修復する。

    背景: 日跨ぎ直後（JST 0時〜フィード更新まで）に当日ビルドが走ると、当時は today.json が
    まだ前日を配信しており、前日の番組が b{当日}.csv として焼かれることがあった（write_bfile_fallback
    は既存ファイルをスキップするため、以後その誤りが固定＝前日/前々日の開催場・内容が不一致に）。
    _raw の日付ガードで新規発生は止まるが、既に焼かれた誤りファイルはこの修復で後始末する。

    判定: 結果(K-file)は日付別 results 由来で日ずれしない正解表。出走表と結果のロスター一致率が
    低い日だけ、api/v1 の日付別(確定)ファイルから出走表を再生成（force 上書き）。一致する日・結果が
    無い日・api/v1 が空の日は触らない（＝正しい日を壊さない・冪等）。戻り値: 修復した日数。"""
    end = (datetime.date(int(end_ymd[:4]), int(end_ymd[4:6]), int(end_ymd[6:8]))
           if end_ymd else datetime.date.today() - datetime.timedelta(days=1))
    healed = 0
    for i in range(days):
        d = (end - datetime.timedelta(days=i)).strftime("%Y%m%d")
        yymmdd = d[2:4] + d[4:6] + d[6:8]
        kros = _kfile_roster(yymmdd)
        if not kros:
            continue                               # 正解(結果)が無い日は判定不能＝触らない
        bros = _bfile_roster(yymmdd)
        if bros:
            keys = set(bros) & set(kros)
            if keys:
                match = sum(1 for x in keys if bros[x] == kros[x])
                if match >= len(keys) * 0.8:
                    continue                       # 8割以上一致＝出走表と結果が同じ選手＝正しい日
        # B-file 欠落 or 結果と不一致（別日の番組が焼かれている）→ 日付別 api/v1 から正しく再生成
        before = bros
        r = write_bfile_fallback(d, force=True)    # 過去日は _day_json が日付別(確定)ファイルを使う
        if r:
            after = _bfile_roster(yymmdd)
            if after and after != before:
                healed += 1
                print(f"  [bfile-heal] {yymmdd}: 出走表が結果と不一致 → api/v1 日付別から修復 ({r}行)")
    if healed:
        print(f"  [bfile-heal] 修復 {healed}日")
    return healed


# ================================================================
# K-file（競走成績）フォールバック: 公式K(結果LZH)欠落日を OpenAPI results で補完
# ================================================================
# data/k{yymmdd}.csv（k_to_csv.py 出力）と同じ列。1艇1行。完走行は全列、非完走行は着順空+status。
KFILE_COLUMNS = [
    "会場", "日付", "レース", "着順", "艇番", "登番", "選手名", "status",
    "モーター番号", "ボート番号", "展示タイム", "進入コース", "スタートタイミング",
    "レースタイム", "決まり手", "距離", "天候", "風向", "風速", "波高",
    "3連単_組合", "3連単_配当", "3連複_組合", "3連複_配当",
    "2連単_組合", "2連単_配当", "2連複_組合", "2連複_配当",
]
# race_technique_number → 決まり手(和名)。公式の決まり手コード。
_TECH_NUM_TO_KM = {1: "逃げ", 2: "差し", 3: "まくり", 4: "まくり差し", 5: "抜き", 6: "恵まれ"}

def _fetch_results(date_str, today_ymd=None):
    """api/v1 の各レース result を旧 results/v2 互換の list に変換（失敗/未配信/未確定は []）。
    各要素: {race_stadium_number, race_number, race_technique_number, race_wind, race_wave,
             payouts:{賭式:[{combination, payout}]},
             boats:[{racer_boat_number, racer_number, racer_name, racer_place_number,
                     racer_start_timing, racer_course_number}]}。
    today_ymd は旧シグネチャ互換のため受けるが、当日判定は _day_json が内部で行う。"""
    day = _day_json(date_str)
    if not day:
        return []
    out = []
    for race in _iter_races(day):
        res = race.get("result") or {}
        rl = _racers_list(res)
        if not rl:
            continue                                   # まだ結果なし（レース前）
        payouts = {}
        for key, arr in (res.get("payouts") or {}).items():
            lst = [{"combination": e.get("combination", ""), "payout": e.get("amount")}
                   for e in (arr or [])]
            if lst:
                payouts[key] = lst                     # amount→payout 名で旧 comb_pay 互換
        boats = []
        for r in rl:
            boats.append({
                "racer_boat_number": r.get("entry_number"),
                "racer_number": r.get("number"),
                "racer_name": r.get("name", ""),
                "racer_place_number": r.get("place_number"),
                "racer_start_timing": r.get("start_timing"),
                "racer_course_number": r.get("course_number"),
            })
        out.append({
            "race_stadium_number": race.get("stadium_number"),
            "race_number": race.get("race_number"),
            "race_technique_number": res.get("technique_number"),
            "race_wind": res.get("wind_speed"),
            "race_wave": res.get("wave_height"),
            "payouts": payouts,
            "boats": boats,
        })
    return out


def results_rows_for_kfile(date_str, today_ymd=None):
    """OpenAPI results → K-file CSV(data/k*.csv)と同じ列の行リスト（1艇1行）。失敗/空は []。
    着順=racer_place_number(1..6=着・それ以外は非完走で着順空)。配当は payouts の金額。
    下流が使う列（着順/艇番/登番/会場/status/配当）を優先。未提供列は ""（to_float/guard で縮退安全）。"""
    def first(a):
        return a[0] if isinstance(a, list) and a else None

    def comb_pay(pay, key):
        e = first((pay or {}).get(key))
        if not e:
            return "", ""
        comb = str(e.get("combination", "")).replace("=", "-")
        amt = e.get("payout")
        return comb, (amt if amt is not None else "")

    date_fmt = f"{int(date_str[:4])}/{int(date_str[4:6])}/{int(date_str[6:8])}"
    rows = []
    for rs in _fetch_results(date_str, today_ymd):
        try:
            code = int(rs["race_stadium_number"])
            race_no = int(rs["race_number"])
        except (KeyError, ValueError, TypeError):
            continue
        venue = _CODE_TO_VENUE.get(code, "")
        pay = rs.get("payouts") or {}
        p3c, p3a = comb_pay(pay, "trifecta")
        p3fc, p3fa = comb_pay(pay, "trio")
        p2c, p2a = comb_pay(pay, "exacta")
        p2fc, p2fa = comb_pay(pay, "quinella")
        km = _TECH_NUM_TO_KM.get(rs.get("race_technique_number"), "")
        wind = rs.get("race_wind")
        wave = rs.get("race_wave")
        for b in rs.get("boats") or []:
            try:
                waku = int(b["racer_boat_number"])
            except (KeyError, ValueError, TypeError):
                continue
            reg = b.get("racer_number")
            pl = b.get("racer_place_number")
            st = b.get("racer_start_timing")
            finisher = isinstance(pl, int) and 1 <= pl <= 6
            if finisher:
                status, chaku = "finish", pl
            elif isinstance(st, (int, float)) and st < 0:
                status, chaku = "F", ""            # フライング（flying_rate 用）
            else:
                status, chaku = "K0", ""           # 欠場/失格など（starts 分母から除外）
            row = {c: "" for c in KFILE_COLUMNS}
            row["会場"] = venue
            row["日付"] = date_fmt
            row["レース"] = race_no
            row["着順"] = chaku
            row["艇番"] = waku
            row["登番"] = (str(reg) if reg is not None else "")
            row["選手名"] = b.get("racer_name", "") or ""
            row["status"] = status
            course = b.get("racer_course_number")
            if course is not None:
                row["進入コース"] = course
            elif finisher:
                # race_flags は完走行で int(進入コース) を未ガードで行うため、欠損時は
                # 枠番で埋める（枠なり扱い＝中立）。公式Kでは完走行に進入は常に入る。
                row["進入コース"] = waku
            if st is not None:
                row["スタートタイミング"] = st
            if finisher:                            # 決まり手/気象/配当は完走行に（k_to_csv と同様）
                row["決まり手"] = km
                if wind is not None:
                    row["風速"] = wind
                if wave is not None:
                    row["波高"] = wave
                row["3連単_組合"], row["3連単_配当"] = p3c, p3a
                row["3連複_組合"], row["3連複_配当"] = p3fc, p3fa
                row["2連単_組合"], row["2連単_配当"] = p2c, p2a
                row["2連複_組合"], row["2連複_配当"] = p2fc, p2fa
            rows.append(row)
    return rows


def write_kfile_fallback(date_str, force=False, today_ymd=None):
    """公式K-fileが無い日、OpenAPI results から data/k{yymmdd}.csv を生成（cp932・k_to_csv同形式）。
    既に非空の data/k{yymmdd}.csv があれば生成しない（本物のK-fileを優先）＝冪等。
    1着(確定)が1つも無い日（全レース未確定/中止）は生成しない＝決着前の空ファイルを作らない。
    戻り値: 書き出した行数（スキップ/失敗時 0）。"""
    import csv
    import os
    yymmdd = date_str[2:4] + date_str[4:6] + date_str[6:8]
    path = f"data/k{yymmdd}.csv"
    if not force and os.path.exists(path) and os.path.getsize(path) > 0:
        print(f"  [kfile-fallback] {path} 既存（本物K-file優先）— スキップ")
        return 0
    rows = results_rows_for_kfile(date_str, today_ymd)
    if not rows:
        print(f"  [kfile-fallback] results 0件 {date_str}（未配信/中止/通信失敗）— 生成せず")
        return 0
    if not any(r["status"] == "finish" and str(r["着順"]) == "1" for r in rows):
        print(f"  [kfile-fallback] {date_str} 確定(1着)レース無し — 生成せず")
        return 0
    os.makedirs("data", exist_ok=True)
    with open(path, "w", encoding="cp932", newline="", errors="replace") as f:
        w = csv.DictWriter(f, fieldnames=KFILE_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    nfin = sum(1 for r in rows if r["status"] == "finish")
    print(f"  [kfile-fallback] {path} を OpenAPI results から生成: {len(rows)}行(完走{nfin})")
    return len(rows)


def backfill_kfiles(end_ymd, days=35, force=False):
    """end_ymd(含む・通常=昨日)から days 日さかのぼり、K-CSV が無い日を OpenAPI results で生成。
    本物K優先・冪等。公式K欠落で止まった 10万円チャレンジ/場別成績/過去日結果の復旧用。
    戻り値: (生成した日数, 総行数)。"""
    today_ymd = datetime.date.today().strftime("%Y%m%d")
    end = datetime.date(int(end_ymd[:4]), int(end_ymd[4:6]), int(end_ymd[6:8]))
    n_days, n_rows = 0, 0
    for i in range(days):
        d = (end - datetime.timedelta(days=i)).strftime("%Y%m%d")
        r = write_kfile_fallback(d, force=force, today_ymd=today_ymd)
        if r:
            n_days += 1
            n_rows += r
    print(f"  [kfile-backfill] {end_ymd} から{days}日: {n_days}日 生成 / 計{n_rows}行")
    return n_days, n_rows


def _kfile_rows(yymmdd):
    """data/k{yymmdd}.csv を行dictのリストで読む（cp932）。無ければ None。"""
    import csv
    import os
    path = f"data/k{yymmdd}.csv"
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    try:
        with open(path, encoding="cp932", errors="replace") as f:
            return list(csv.DictReader(f))
    except OSError:
        return None


def _races_with_finish(rows):
    """行リスト → 1着(着順=='1')が存在する (会場,レース) の集合。"""
    out = set()
    for r in rows:
        if str(r.get("着順") or "").strip() == "1":
            out.add((r.get("会場"), str(r.get("レース"))))
    return out


def heal_kfiles(end_ymd=None, days=7):
    """過去日の K-file(結果) に『結果が空のまま固定された』レースを検出し、api/v1 の日付別
    (確定)ファイルから当該レースだけ結果を埋め直して修復する。

    背景: K-file 生成時にまだ発走前/未確定だった開催場は status=K0・着順空の“空の器”行で
    書かれ、write_kfile_fallback は既存ファイル(非空)をスキップするため以後その空が固定される
    （例: 前々日の三国だけ着順・配当が出ない＝アプリで更新できない）。クライアントの過去日
    フォールバックは凍結フィードなので自己修復もできない。これをサーバ側で後始末する。

    判定: api/v1 日付別結果で 1着が存在するレースのうち、今の K-file に 1着が無いレースだけを
    api/v1 由来の行で置換する。既に結果のあるレース・api/v1 にも結果が無いレース(真の中止)は
    触らない＝正しいデータを壊さない・冪等。戻り値: 修復した日数。"""
    import csv
    import os
    end = (datetime.date(int(end_ymd[:4]), int(end_ymd[4:6]), int(end_ymd[6:8]))
           if end_ymd else datetime.date.today() - datetime.timedelta(days=1))
    healed = 0
    for i in range(days):
        d = (end - datetime.timedelta(days=i)).strftime("%Y%m%d")
        yymmdd = d[2:4] + d[4:6] + d[6:8]
        cur = _kfile_rows(yymmdd)
        if cur is None:
            continue                                   # K-file 自体が無い日は backfill 側の管轄
        have = _races_with_finish(cur)
        api_rows = results_rows_for_kfile(d)           # 過去日は _day_json が日付別(確定)を使う
        if not api_rows:
            continue                                   # api/v1 未配信/空＝判定不能＝触らない
        api_have = _races_with_finish(api_rows)
        fix = api_have - have                          # api/v1 に1着あり・今のKに1着無し＝修復対象
        if not fix:
            continue
        api_by_race = {}
        for r in api_rows:
            api_by_race.setdefault((r.get("会場"), str(r.get("レース"))), []).append(r)
        # 修復対象レースだけ api/v1 行で置換、それ以外の既存行はそのまま温存。
        merged = [r for r in cur if (r.get("会場"), str(r.get("レース"))) not in fix]
        for key in fix:
            merged.extend(api_by_race.get(key, []))
        path = f"data/k{yymmdd}.csv"
        os.makedirs("data", exist_ok=True)
        with open(path, "w", encoding="cp932", newline="", errors="replace") as f:
            w = csv.DictWriter(f, fieldnames=KFILE_COLUMNS, extrasaction="ignore")
            w.writeheader()
            w.writerows(merged)
        healed += 1
        print(f"  [kfile-heal] {yymmdd}: 結果が空のレース {len(fix)}件を api/v1 日付別から修復 "
              f"({sorted(f'{a}{b}R' for a, b in fix)})")
    if healed:
        print(f"  [kfile-heal] 修復 {healed}日")
    return healed


# ---- クロスチェック（CLI）: OpenAPI 由来 vs B-file 由来の (艇番→登番) 一致確認 ----
def _bfile_entry(date_str):
    """data/b{yymmdd}.txt（fetch_range が保存）を parse して {race_id: {艇番: 登番}}。"""
    import fetch_range
    from features_player_history import VENUE_CODE
    path = f"data/b{date_str[2:4]}{date_str[4:6]}{date_str[6:8]}.txt"
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    iso = f"{date_str[:4]}-{date_str[4:6]}-{date_str[6:8]}"
    ent = {}
    for r in fetch_range.program_text_to_rows(text, iso):
        code = VENUE_CODE.get(r["会場"], "00")
        try:
            rid = f"{code}{date_str}{int(r['レース']):02d}"
            ent.setdefault(rid, {})[int(r["艇番"])] = int(r["登番"])
        except (ValueError, KeyError, TypeError):
            pass
    return ent


def crosscheck(date_str):
    """OpenAPI と B-file の (艇番→登番) を突き合わせ、差分件数を表示。差分0なら一致。"""
    progs = fetch_programs(date_str)
    if not progs:
        print("× OpenAPI 取得失敗（または当日データ無し）")
        return
    api = {}
    for p in progs:
        api[p["race_id"]] = {b["艇番"]: b["登番"] for b in p["boats"]
                             if b["艇番"] is not None}
    bf = _bfile_entry(date_str)
    if bf is None:
        print(f"B-file 未取得（data/b{date_str[2:]}.txt 無し）。OpenAPI のみ {len(api)}レース取得。")
        return

    common = set(api) & set(bf)
    only_api = set(api) - set(bf)
    only_bf = set(bf) - set(api)
    diff = 0
    for rid in sorted(common):
        if api[rid] != bf[rid]:
            diff += 1
            print(f"  差分 {rid}: API={api[rid]} / B={bf[rid]}")
    print(f"OpenAPI {len(api)}レース / B-file {len(bf)}レース / 共通 {len(common)}")
    print(f"  艇番→登番の不一致: {diff}レース"
          + ("（★完全一致＝フォールバック利用可）" if diff == 0 else ""))
    if only_api:
        print(f"  OpenAPIのみ: {len(only_api)}レース {sorted(only_api)[:5]}")
    if only_bf:
        print(f"  B-fileのみ: {len(only_bf)}レース {sorted(only_bf)[:5]}")


def log_crosscheck(date_str, path="data/openapi_crosscheck_log.csv"):
    """crosscheck 結果を 1 行 CSV に追記（daily.py から毎日呼び、数日分の一致を自動蓄積）。
    フォールバック本組込は、このログで n_diff=0 が数日続くのを確認してから有効化する。
    同じ date の既存行は上書き（再実行で重複しない）。失敗時 None。"""
    import csv
    import os
    progs = fetch_programs(date_str)
    api = {}
    for p in progs:
        api[p["race_id"]] = {b["艇番"]: b["登番"] for b in p["boats"]
                             if b["艇番"] is not None}
    n_times = sum(1 for p in progs if p.get("hm"))
    bf = _bfile_entry(date_str)
    if not progs:
        row = {"date": date_str, "n_api": 0, "n_bfile": (len(bf) if bf else 0),
               "n_common": 0, "n_diff": "", "n_times": 0, "note": "no_openapi"}
    elif bf is None:
        row = {"date": date_str, "n_api": len(api), "n_bfile": 0,
               "n_common": 0, "n_diff": "", "n_times": n_times, "note": "no_bfile"}
    else:
        common = set(api) & set(bf)
        diff = sum(1 for rid in common if api[rid] != bf[rid])
        ok = diff == 0 and len(api) > 0 and len(common) > 0
        row = {"date": date_str, "n_api": len(api), "n_bfile": len(bf),
               "n_common": len(common), "n_diff": diff, "n_times": n_times,
               "note": "match" if ok else "check"}
    fn = ["date", "n_api", "n_bfile", "n_common", "n_diff", "n_times", "note"]
    rows = []
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8", newline="") as f:
                rows = [r for r in csv.DictReader(f) if r.get("date") != date_str]
        except OSError:
            rows = []
    rows.append(row)
    rows.sort(key=lambda r: r.get("date", ""))
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fn)
        w.writeheader()
        w.writerows(rows)
    print(f"crosscheck log → {path}: {row}")
    return row


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="非公式OpenAPI出走表 取得・クロスチェック")
    ap.add_argument("--date", default=datetime.date.today().strftime("%Y%m%d"),
                    help="対象日 YYYYMMDD（既定=今日）")
    ap.add_argument("--times", action="store_true", help="race_id と発走時刻を一覧表示")
    ap.add_argument("--log", action="store_true",
                    help="crosscheck 結果を data/openapi_crosscheck_log.csv に追記")
    ap.add_argument("--bfile-fallback", action="store_true",
                    help="公式B-fileが無い日、OpenAPIから data/b{yymmdd}.csv を生成（既存は温存）")
    ap.add_argument("--kfile-fallback", action="store_true",
                    help="公式K-fileが無い日、OpenAPI results から data/k{yymmdd}.csv を生成（既存は温存）")
    ap.add_argument("--kfile-backfill", action="store_true",
                    help="--end から --days 日さかのぼり、K-CSV が無い日を OpenAPI results で補完")
    ap.add_argument("--bfile-heal", action="store_true",
                    help="--end から --days 日さかのぼり、出走表B-fileが結果K-fileと食い違う日を"
                         "api/v1 日付別から再生成して修復（日跨ぎ取り違えの後始末・一致日は温存）")
    ap.add_argument("--kfile-heal", action="store_true",
                    help="--end から --days 日さかのぼり、K-fileに結果が空のまま固定されたレースを"
                         "api/v1 日付別から埋め直して修復（三国だけ結果が出ない等・確定済みは温存）")
    ap.add_argument("--end", default=None,
                    help="--kfile-backfill / --bfile-heal の終端日 YYYYMMDD（既定=昨日）")
    ap.add_argument("--days", type=int, default=35,
                    help="--kfile-backfill / --bfile-heal でさかのぼる日数（既定35／healは7推奨）")
    ap.add_argument("--force", action="store_true",
                    help="--bfile-fallback/--kfile-fallback 時、既存CSVがあっても上書きする")
    args = ap.parse_args()
    d = args.date.replace("-", "")

    if args.times:
        ts = fetch_start_times(d)
        print(f"date={d}  発走時刻 {len(ts)}レース")
        for rid in sorted(ts):
            print(f"  {rid}: {ts[rid]}")
    elif getattr(args, "bfile_fallback", False):
        write_bfile_fallback(d, force=args.force)
    elif getattr(args, "kfile_backfill", False):
        end = (args.end.replace("-", "") if args.end
               else (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d"))
        backfill_kfiles(end, days=args.days, force=args.force)
    elif getattr(args, "bfile_heal", False):
        end = (args.end.replace("-", "") if args.end
               else (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d"))
        heal_bfiles(end, days=args.days)
    elif getattr(args, "kfile_heal", False):
        end = (args.end.replace("-", "") if args.end
               else (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d"))
        heal_kfiles(end, days=args.days)
    elif getattr(args, "kfile_fallback", False):
        write_kfile_fallback(d, force=args.force,
                             today_ymd=datetime.date.today().strftime("%Y%m%d"))
    elif args.log:
        log_crosscheck(d)
    else:
        crosscheck(d)
