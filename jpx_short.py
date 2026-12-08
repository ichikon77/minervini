# -*- coding: utf-8 -*-
"""
JPX「空売りの残高に関する情報」（残高割合 0.5% 以上の報告）の取り込み → 銘柄チェッカー（margin.html）用の集計

出所: https://www.jpx.co.jp/markets/public/short-selling/index.html
  ・毎営業日 17:00 目処に Excel 1本（YYYYMMDD_Short_Positions.xls、全銘柄ぶん）
  ・直近5営業日は index.html、過去分は 00-archives-01〜12.html（約13か月ぶん）
  ・載るのは「その日に報告があった分」だけ。残高が変わらない日は行が無い
    → 銘柄 × 空売り者ごとに直近の報告を持ち越し、0.5% 未満の報告が出たら消す
  ・公表は計算日のおおむね2営業日後

蓄積: short_pos/YYYY-MM.json（公表月ごと。当月のファイルだけが毎日変わる）
  {"sellers": [空売り者の表示名...], "days": {公表日: [[計算日, コード, sellers の番号, 割合%, 株数], ...]}}
出力: margin_short.json（margin.html が fetch する）
  {"updated": 最新の公表日, "latest_calc": 最新の計算日, "stale_days": 120, "sellers": [...],
   "codes": {コード: {"t": [[計算日, 合計株数, 合計%, 社数], ...],        … 合計が変わった日だけ（古い順）
                      "now": [[sellers の番号, %, 株数, 計算日], ...],     … いま 0.5% 以上の空売り者
                      "out": [[sellers の番号, %, 計算日], ...]}}}         … 最近 0.5% 未満になった空売り者

2026-12-08 作成（6479 ミネベアミツミの売出しで、制度売残の急増と機関の残高を並べて読みたかったため）。
"""
import os
import re
import io
import json
import time
import datetime

import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STORE_DIR = os.path.join(SCRIPT_DIR, "short_pos")
OUT_JSON = os.path.join(SCRIPT_DIR, "margin_short.json")

JPX_BASE = "https://www.jpx.co.jp"
INDEX_URL = JPX_BASE + "/markets/public/short-selling/index.html"
ARCHIVE_URL = JPX_BASE + "/markets/public/short-selling/00-archives-{:02d}.html"
ARCHIVE_PAGES = 12
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
}

PUBLISH_MIN = 0.5      # 公表の対象になる残高割合（%）。これ未満の報告は「対象から外れた」として扱う
STALE_DAYS = 120       # 最後の報告からこの日数を過ぎた残高は持ち越さない（報告漏れで残り続けるのを防ぐ）
OUT_RECENT_DAYS = 14   # 「最近 0.5% 未満になった」として内訳に残す日数
BOOT_MIN_DAYS = 60     # 蓄積がこの公表日数より少なければ、過去分（アーカイブ）も取りに行く
T_START = "2026-06-01"  # margin.html の推移表が始まる少し前。これより前の合計は出力しない（ファイルを軽くする）

LINK_RE = re.compile(r'href="([^"]*?/(\d{8})_Short_Positions\.xls)"')
NA = {"", "n/a", "na", "-", "－", "ー"}


def _iso(v, datemode=0):
    """Excel の日付シリアル（または文字列）→ 'YYYY-MM-DD'"""
    import xlrd
    if isinstance(v, (int, float)) and v > 0:
        return xlrd.xldate_as_datetime(v, datemode).date().isoformat()
    s = str(v).strip().replace("/", "-")
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else None


def _code(v):
    if isinstance(v, (int, float)):
        return str(int(v))
    return str(v).strip()


def _clean(v):
    s = str(v).replace("　", " ").strip()
    return "" if s.lower() in NA else s


def list_files(session, with_archive=False):
    """[(公表日ISO, URL)] 古い順"""
    pages = [INDEX_URL] + ([ARCHIVE_URL.format(i) for i in range(1, ARCHIVE_PAGES + 1)] if with_archive else [])
    found = {}
    for p in pages:
        try:
            r = session.get(p, headers=HEADERS, timeout=60)
            r.raise_for_status()
        except Exception:
            continue
        for href, ymd in LINK_RE.findall(r.text):
            d = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"
            found[d] = href if href.startswith("http") else JPX_BASE + href
        if with_archive:
            time.sleep(0.3)
    return sorted(found.items())


def parse_xls(content):
    """Excel 1本 → [(計算日, コード, 空売り者の表示名, 割合%, 株数)]"""
    import xlrd
    book = xlrd.open_workbook(file_contents=content)
    sh = book.sheet_by_index(0)
    head = None
    for r in range(min(sh.nrows, 20)):
        if any("計算年月日" in str(x) for x in sh.row_values(r)):
            head = r
            break
    if head is None:
        raise ValueError("見出し行（計算年月日）が見つからない")
    hv = [str(x) for x in sh.row_values(head)]

    def col(key, default):
        for i, x in enumerate(hv):
            if x.startswith(key):
                return i
        return default
    c_calc, c_code, c_name = col("計算年月日", 1), col("銘柄コード", 2), col("商号", 5)
    c_fund, c_ratio, c_qty = col("信託財産", 9), col("空売り残高割合", 10), col("空売り残高数量", 11)
    out = []
    for r in range(head + 1, sh.nrows):
        v = sh.row_values(r)
        calc = _iso(v[c_calc], book.datemode)
        code = _code(v[c_code])
        if not calc or not re.match(r"^[0-9]{3}[0-9A-Z]$", code):
            continue          # 英語の見出し行・空行
        name = _clean(v[c_name])
        if not name:
            continue
        fund = _clean(v[c_fund])
        label = name + (" ／ " + fund if fund else "")
        try:
            ratio = round(float(v[c_ratio]) * 100, 2)
            qty = int(float(v[c_qty]))
        except (TypeError, ValueError):
            continue
        out.append((calc, code, label, ratio, qty))
    return out


# ---------------- 蓄積（公表月ごとの JSON） ----------------
def _month_path(pub):
    return os.path.join(STORE_DIR, pub[:7] + ".json")


def load_store():
    """{公表日: [(計算日, コード, 表示名, 割合%, 株数)]}"""
    days = {}
    if not os.path.isdir(STORE_DIR):
        return days
    for fn in sorted(os.listdir(STORE_DIR)):
        if not re.match(r"^\d{4}-\d{2}\.json$", fn):
            continue
        with open(os.path.join(STORE_DIR, fn), encoding="utf-8") as f:
            m = json.load(f)
        sellers = m["sellers"]
        for pub, rows in m["days"].items():
            days[pub] = [(c, code, sellers[s], ratio, qty) for c, code, s, ratio, qty in rows]
    return days


def save_month(month, days):
    """days のうち公表月が month のものを1ファイルに書く"""
    os.makedirs(STORE_DIR, exist_ok=True)
    sellers, idx, out = [], {}, {}
    for pub in sorted(d for d in days if d[:7] == month):
        rows = []
        for calc, code, label, ratio, qty in days[pub]:
            if label not in idx:
                idx[label] = len(sellers)
                sellers.append(label)
            rows.append([calc, code, idx[label], ratio, qty])
        out[pub] = rows
    with open(os.path.join(STORE_DIR, month + ".json"), "w", encoding="utf-8") as f:
        json.dump({"sellers": sellers, "days": out}, f, ensure_ascii=False, separators=(",", ":"))


def update(log=print, force_archive=False):
    """JPX から未取得の公表日を取り込む。返り値 = (蓄積 days, 追加した本数)"""
    days = load_store()
    s = requests.Session()
    need_archive = force_archive or len(days) < BOOT_MIN_DAYS
    files = list_files(s, with_archive=need_archive)
    # PC を数日止めたあとなど、トップページ（直近5営業日）より前に取りこぼしがありそうなら過去分のページも見る
    if files and days and not need_archive and files[0][0] > max(days):
        need_archive = True
        files = list_files(s, with_archive=True)
    if not files:
        log("  空売り残高: JPX ページにリンクが見つからない（サイト改定の可能性。jpx_short.list_files を確認）")
        return days, 0
    todo = [(d, u) for d, u in files if d not in days]
    if need_archive and todo:
        log(f"  空売り残高: 過去分を含めて {len(todo)} 本を取り込み（初回のみ数分かかる）")
    added, touched = 0, set()
    for d, u in todo:
        try:
            r = s.get(u, headers=HEADERS, timeout=90)
            r.raise_for_status()
            rows = parse_xls(r.content)
        except Exception as e:
            log(f"  空売り残高 {d}: 取得・パース失敗 {e}")
            continue
        if len(rows) < 50:
            log(f"  空売り残高 {d}: 行数が少なすぎるためスキップ（{len(rows)}）")
            continue
        days[d] = rows
        touched.add(d[:7])
        added += 1
        if added % 25 == 0:
            for m in sorted(touched):
                save_month(m, days)      # 途中で落ちても再開できるように
            touched.clear()
            log(f"  空売り残高: {added}/{len(todo)} 本（{d} まで）")
        if need_archive:
            time.sleep(0.25)
    for m in sorted(touched):
        save_month(m, days)
    if added:
        log(f"  空売り残高: {added} 本を追加（公表日 {min(days)} 〜 {max(days)}・{len(days)} 日ぶん）")
    return days, added


# ---------------- 集計（margin.html 用） ----------------
def build(days):
    """蓄積 → margin_short.json の中身"""
    if not days:
        return None
    D = datetime.date.fromisoformat
    rep = {}          # コード → 表示名 → [(計算日, 公表日, 割合, 株数)]
    for pub in sorted(days):
        for calc, code, label, ratio, qty in days[pub]:
            rep.setdefault(code, {}).setdefault(label, []).append((calc, pub, ratio, qty))
    latest_pub = max(days)
    latest_calc = max(c for rows in days.values() for c, *_ in rows if c <= latest_pub)
    today = D(latest_pub)
    sellers, sidx = [], {}

    def si(label):
        if label not in sidx:
            sidx[label] = len(sellers)
            sellers.append(label)
        return sidx[label]

    codes = {}
    for code, by in rep.items():
        for label in by:
            by[label].sort()                       # 計算日 → 公表日の順（同じ計算日なら後から公表されたほうが正）
        # 合計が変わりうる日: 報告の計算日と、持ち越しが切れる日
        ev = set()
        for label, rs in by.items():
            for i, (calc, pub, ratio, qty) in enumerate(rs):
                ev.add(calc)
                if ratio >= PUBLISH_MIN:
                    exp = (D(calc) + datetime.timedelta(days=STALE_DAYS + 1)).isoformat()
                    nxt = rs[i + 1][0] if i + 1 < len(rs) else None
                    if (nxt is None or nxt > exp) and exp <= latest_pub:
                        ev.add(exp)
        t, prev = [], None
        for d in sorted(ev):
            tot_q, tot_r, n = 0, 0.0, 0
            for label, rs in by.items():
                cur = None
                for x in rs:
                    if x[0] <= d:
                        cur = x
                    else:
                        break
                if cur and cur[2] >= PUBLISH_MIN and (D(d) - D(cur[0])).days <= STALE_DAYS:
                    tot_q += cur[3]
                    tot_r += cur[2]
                    n += 1
            state = (tot_q, round(tot_r, 2), n)
            if state != prev:
                t.append([d, tot_q, round(tot_r, 2), n])
                prev = state
        now, out = [], []
        for label, rs in by.items():
            calc, pub, ratio, qty = rs[-1]
            age = (today - D(calc)).days
            if ratio >= PUBLISH_MIN and age <= STALE_DAYS:
                now.append([si(label), ratio, qty, calc])
            elif ratio < PUBLISH_MIN and age <= OUT_RECENT_DAYS:
                out.append([si(label), ratio, calc])
        now.sort(key=lambda x: -x[1])
        out.sort(key=lambda x: x[2], reverse=True)
        # 推移表より前の変化点は、直前の1点だけ残して捨てる
        cut = 0
        for i, x in enumerate(t):
            if x[0] <= T_START:
                cut = i
        t = t[cut:]
        if not now and not out and all(x[3] == 0 for x in t):
            continue
        rec = {"t": t}
        if now:
            rec["now"] = now
        if out:
            rec["out"] = out
        codes[code] = rec
    return {"updated": latest_pub, "latest_calc": latest_calc, "stale_days": STALE_DAYS,
            "publish_min": PUBLISH_MIN, "sellers": sellers, "codes": codes}


def write_json(days, log=print):
    data = build(days)
    if not data:
        return None
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    n_now = sum(1 for c in data["codes"].values() if c.get("now"))
    log(f"  空売り残高: 公表 {data['updated']} まで／いま 0.5% 以上の報告がある銘柄 {n_now}／出力 {os.path.getsize(OUT_JSON) / 1e6:.1f}MB")
    return data


if __name__ == "__main__":
    import sys

    def _log(m):
        print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {m}", flush=True)
    d, _ = update(_log, force_archive="--archive" in sys.argv)
    write_json(d, _log)
