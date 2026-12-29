# -*- coding: utf-8 -*-
"""
ネットキャッシュ（清原式の割安株リスト） netcash_screen.py → netcash.html

何をするか:
  東証の内国株式（プライム・スタンダード・グロース。金融4業種は除く）について、
    ネットキャッシュ     = 流動資産 + 保有株（投資有価証券）× 0.7 − 負債の合計
                           （清原達郎『わが投資術』の式。動画で話していた「現金＋売掛金＋株×0.7−有利子負債」は簡略版で、
                             買掛金や預り金を引かないため卸売・決済代行・楽天グループなどが見かけ上 激安に出る → 本の式を採用）
    ネットキャッシュ比率 = ネットキャッシュ ÷ 時価総額
    実質PER              = （時価総額 − ネットキャッシュ） ÷ 純利益（直近4四半期。無ければ直近の年度）
  を計算し、比率の高い順に並べる。業種（東証33業種）と市場区分の列つき。
  不動産は比率に入れない（土地の簿価を別の列で出すだけ）。

データ:
  銘柄一覧・業種・市場  JPX data_j.xlsx（取れなければ netcash_cache.json に残っている前回の一覧）
  時価総額              margin_mcap_cache.json（億円、margin_weekly が毎週更新）。無い銘柄は yfinance
  貸借対照表・損益      yfinance（流動資産・負債は最新の四半期、保有株と土地は四半期に無ければ年次で補う）

キャッシュ netcash_cache.json:
  銘柄ごとに取得日つきで保存。REFRESH_DAYS 日以内に取った銘柄は取り直さない。
  取得に失敗した銘柄は前回の値を残す（上書きしない）。成功率が 50% 未満の回は保存しない。

実行: 毎週土曜（netcash_run.bat）。 --test で150銘柄・push無し。 --nopush。 --max N で今回取りに行く銘柄数の上限。
"""
import os, sys, re, io, json, math, time, datetime, subprocess, warnings
from concurrent.futures import ThreadPoolExecutor

warnings.filterwarnings("ignore")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT_HTML = os.path.join(SCRIPT_DIR, "netcash.html")
CACHE_JSON = os.path.join(SCRIPT_DIR, "netcash_cache.json")
# 名前を *_history.json にすると .gitignore（*_history.json）に当たって git add が失敗する（2026-12-29 初回実行で発生）→ rireki にした
HISTORY_JSON = os.path.join(SCRIPT_DIR, "netcash_rireki.json")
OLD_HISTORY_JSON = os.path.join(SCRIPT_DIR, "netcash_history.json")
MCAP_CACHE = os.path.join(SCRIPT_DIR, "margin_mcap_cache.json")
LOG = os.path.join(SCRIPT_DIR, "netcash_log.txt")

JPX_URLS = [
    "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx",
    "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xls",
]
EXCLUDE_SECTORS = {"銀行業", "保険業", "証券、商品先物取引業", "その他金融業"}
STOCK_HAIRCUT = 0.7        # 保有株は 0.7 倍で数える
REFRESH_DAYS = 6           # これより新しいキャッシュは取り直さない
WORKERS = 3
SMALL_OKU = 500            # 「小型」の印: 時価総額 500億円未満
LIST_MIN_RATIO = 0.5       # 初期表示に出す比率の下限


def log(msg):
    line = f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    print(line, flush=True)


def num(v):
    try:
        f = float(v)
        return None if math.isnan(f) or math.isinf(f) else f
    except Exception:
        return None


# -----------------------------------------
# 銘柄一覧（業種・市場）
# -----------------------------------------
def load_universe(cache):
    import requests, pandas as pd
    uni = {}
    try:
        resp = None
        for u in JPX_URLS:
            r = requests.get(u, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
            if r.status_code == 200 and len(r.content) > 10000:
                resp = r
                break
        if resp is None:
            raise RuntimeError("JPX 一覧をどの URL からも取れません")
        try:
            df = pd.read_excel(io.BytesIO(resp.content), engine="openpyxl")
        except Exception:
            df = pd.read_excel(io.BytesIO(resp.content), engine="xlrd")
        df.columns = df.columns.str.strip()
        for _, r in df.iterrows():
            mk = str(r["市場・商品区分"])
            if "内国株式" not in mk:
                continue
            code = str(r["コード"]).strip()
            uni[code] = {"name": str(r["銘柄名"]).strip(), "market": mk.split("（")[0], "sector": str(r["33業種区分"]).strip()}
        log(f"JPX 一覧: 内国株式 {len(uni)}銘柄")
    except Exception as e:
        log(f"JPX 一覧の取得失敗: {e} → 前回の一覧を使います")
        uni = cache.get("universe", {})
    if len(uni) < 2000:
        prev = cache.get("universe", {})
        if len(prev) > len(uni):
            log(f"  一覧が少なすぎる（{len(uni)}）→ 前回の一覧（{len(prev)}）を使います")
            uni = prev
    return uni


# -----------------------------------------
# 1銘柄の取得
# -----------------------------------------
def first(df, keys):
    """最新の列から、keys の順で最初に値がある行を返す"""
    if df is None or df.empty:
        return None
    col = df.iloc[:, 0]
    for k in keys:
        if k in col.index:
            v = num(col[k])
            if v is not None:
                return v
    return None


def fetch_one(code):
    import yfinance as yf
    t = yf.Ticker(code + ".T")
    out = {"fetched": datetime.date.today().isoformat()}
    try:
        q = t.quarterly_balance_sheet
    except Exception:
        q = None
    try:
        a = t.balance_sheet
    except Exception:
        a = None
    base = q if (q is not None and not q.empty) else a
    if base is None or base.empty:
        return None
    out["asof"] = str(base.columns[0])[:10]
    out["basis"] = "四半期" if base is q else "年次"
    cash = first(base, ["Cash Cash Equivalents And Short Term Investments", "Cash And Cash Equivalents"])
    if cash is None:
        return None
    out["cash"] = cash
    out["ar"] = first(base, ["Accounts Receivable"])
    debt = first(base, ["Total Debt"])
    if debt is None:
        parts = [first(base, ["Long Term Debt"]), first(base, ["Current Debt"])]
        debt = sum(p for p in parts if p is not None) if any(p is not None for p in parts) else None
    out["debt"] = debt                       # None＝借入の行が無い（無借金とみなす）
    sec = first(base, ["Investmentin Financial Assets", "Available For Sale Securities"])
    out["sec_src"] = out["basis"] if sec is not None else None
    if sec is None and a is not None and not a.empty and base is not a:
        sec = first(a, ["Investmentin Financial Assets", "Available For Sale Securities"])
        out["sec_src"] = "年次" if sec is not None else None
    out["sec"] = sec
    land = first(base, ["Land And Improvements"])
    if land is None and a is not None and not a.empty and base is not a:
        land = first(a, ["Land And Improvements"])
    out["land"] = land
    out["cur_assets"] = first(base, ["Current Assets"])
    out["tot_liab"] = first(base, ["Total Liabilities Net Minority Interest"])
    out["inventory"] = first(base, ["Inventory"])
    out["cur_liab"] = first(base, ["Current Liabilities"])
    out["cur_debt"] = first(base, ["Current Debt And Capital Lease Obligation", "Current Debt"])
    out["payables"] = first(base, ["Payables", "Accounts Payable"])
    # 純利益: 直近4四半期の合計。4つそろわなければ直近の年度
    ni, ni_src = None, None
    try:
        qi = t.quarterly_income_stmt
        if qi is not None and not qi.empty and "Net Income" in qi.index:
            vals = [num(v) for v in qi.loc["Net Income"].tolist()[:4]]
            if len(vals) == 4 and all(v is not None for v in vals):
                ni, ni_src = sum(vals), "直近4四半期"
    except Exception:
        pass
    if ni is None:
        try:
            ai = t.income_stmt
            if ai is not None and not ai.empty and "Net Income" in ai.index:
                v = num(ai.loc["Net Income"].iloc[0])
                if v is not None:
                    ni, ni_src = v, "年度 " + str(ai.columns[0])[:7]
        except Exception:
            pass
    out["ni"], out["ni_src"] = ni, ni_src
    return out


def fetch_mcap_oku(code):
    import yfinance as yf
    time.sleep(0.2)
    try:
        fi = yf.Ticker(code + ".T").fast_info
        mc = fi["marketCap"] if "marketCap" in fi else None
        mc = num(mc)
        return round(mc / 1e8) if mc else None
    except Exception:
        return None


# -----------------------------------------
# 計算
# -----------------------------------------
def compute(code, u, d, mcap_oku):
    oku = lambda v: None if v is None else v / 1e8
    ca, tl = oku(d.get("cur_assets")), oku(d.get("tot_liab"))
    if ca is None or tl is None:
        return None
    sec = oku(d.get("sec")) or 0.0
    nc = ca + STOCK_HAIRCUT * sec - tl
    ratio = nc / mcap_oku
    ni = oku(d.get("ni"))
    per = mcap_oku / ni if ni and ni > 0 else None
    rper = (mcap_oku - nc) / ni if ni and ni > 0 else None
    r1 = lambda v: None if v is None else round(v, 1)
    return {"c": code, "n": u["name"], "m": u["market"], "s": u["sector"], "mc": mcap_oku,
            "r": round(ratio, 2), "nc": round(nc, 1), "ca": round(ca, 1), "cash": r1(oku(d.get("cash"))), "inv": r1(oku(d.get("inventory"))),
            "sec": round(sec, 1), "tl": round(tl, 1), "debt": r1(oku(d.get("debt"))), "land": r1(oku(d.get("land"))),
            "ni": r1(ni), "per": r1(per), "rper": r1(rper), "asof": d.get("asof")}


# -----------------------------------------
# HTML
# -----------------------------------------
def nav_html():
    """map.html のナビを読んで同じ並び・色で生成（active=netcash）。未挿入なら jukyu の後に入れる"""
    try:
        src = open(os.path.join(SCRIPT_DIR, "map.html"), encoding="utf-8", errors="ignore").read()
        links = re.findall(r'<a href="([a-z_0-9]+\.html)"[^>]*border-color:(#[0-9a-fA-F]{6})[^>]*>([^<]+)</a>', src)
    except Exception:
        links = []
    if not links:
        links = [("map.html", "#94a3b8", "デッキの見方"), ("netcash.html", "#db2777", "ネットキャッシュ")]
    if not any(h == "netcash.html" for h, _, _ in links):
        out = []
        for h, col, lab in links:
            out.append((h, col, lab))
            if h == "jukyu.html":
                out.append(("netcash.html", "#db2777", "ネットキャッシュ"))
        links = out
    out = []
    for h, col, lab in links:
        active = ' class="active"' if h == "netcash.html" else ""
        out.append(f'    <a href="{h}"{active} style="border-color:{col}">{lab}</a>')
    return "\n".join(out)


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>ネットキャッシュ - __DATE__</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; background: #0f172a; color: #e2e8f0; padding: 24px; }
  h1 { font-size: 1.5rem; margin-bottom: 4px; color: #f8fafc; }
  h2 { font-size: 1.1rem; margin: 24px 0 10px; color: #f1f5f9; }
  .subtitle { color: #94a3b8; font-size: 0.9rem; margin-bottom: 20px; }
  .nav { display: flex; gap: 12px; margin-bottom: 20px; font-size: 0.85rem; flex-wrap: wrap; }
  .nav a { color: #60a5fa; text-decoration: none; background: #1e293b; padding: 5px 14px; border-radius: 6px; border: 1px solid #334155; }
  .nav a:hover { background: #334155; }
  .nav a.active { background: #1e40af; border-color: #3b82f6; color: #bfdbfe; }
  .evidence { background: rgba(59,130,246,0.08); border: 1px solid rgba(59,130,246,0.3); border-radius: 8px; padding: 10px 14px; font-size: 0.8rem; line-height: 1.8; max-width: 1250px; margin-bottom: 16px; }
  .evidence b { color: #93c5fd; }
  .cards { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 18px; }
  .card { background: #1e293b; border: 1px solid #334155; border-radius: 10px; padding: 10px 16px; min-width: 200px; }
  .card .label { font-size: 0.75rem; color: #94a3b8; }
  .card .v { font-size: 1.5rem; margin-top: 2px; font-variant-numeric: tabular-nums; }
  .card .v small { font-size: 0.8rem; color: #94a3b8; margin-left: 6px; }
  .ctl { display: flex; gap: 14px; flex-wrap: wrap; align-items: center; font-size: 0.82rem; margin: 10px 0 12px; color: #cbd5e1; }
  .ctl select, .ctl input[type=text] { background: #1e293b; color: #e2e8f0; border: 1px solid #334155; border-radius: 6px; padding: 5px 8px; font-size: 0.82rem; }
  .wrap { overflow-x: auto; max-width: 100%; }
  /* 一覧: 枠の中で縦横にスクロール。見出しの行と、コード・銘柄名の2列は固定して常に見える */
  .wrap.main { max-height: 80vh; overflow: auto; border: 1px solid #1e293b; border-radius: 8px; }
  #t { border-collapse: separate; border-spacing: 0; }
  #t thead th { top: 0; z-index: 2; }
  #t th:nth-child(1), #t td:nth-child(1) { position: sticky; left: 0; min-width: 58px; max-width: 58px; }
  #t th:nth-child(2), #t td:nth-child(2) { position: sticky; left: 58px; border-right: 1px solid #334155; }
  #t td:nth-child(1), #t td:nth-child(2) { background: #0f172a; z-index: 1; }
  #t thead th:nth-child(1), #t thead th:nth-child(2) { z-index: 3; }
  #t tr:hover td { background: #16213a; }
  table { border-collapse: collapse; font-size: 0.8rem; }
  thead th { background: #1e293b; color: #94a3b8; padding: 7px 8px; text-align: right; font-weight: 600; white-space: nowrap; position: sticky; top: 0; cursor: pointer; }
  thead th small { display: block; font-weight: 400; color: #64748b; font-size: 0.68rem; }
  thead th.l, td.l { text-align: left; }
  td { padding: 6px 8px; border-bottom: 1px solid #1e293b; text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }
  tr:hover td { background: #16213a; }
  .nm { display: inline-block; max-width: 170px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; vertical-align: bottom; }
  .big { font-weight: 700; color: #86efac; }
  .mid { font-weight: 600; color: #e2e8f0; }
  .dim { color: #64748b; }
  .warn { color: #fbbf24; }
  .tag { font-size: 0.7rem; border: 1px solid #475569; border-radius: 4px; padding: 0 4px; color: #94a3b8; margin-left: 4px; }
  .sec td { padding: 4px 8px; }
  .note { font-size: 0.78rem; color: #64748b; margin-top: 16px; line-height: 1.9; max-width: 1250px; }
</style>
<script data-goatcounter="https://kabuchiwa.goatcounter.com/count" async src="//gc.zgo.at/count.js"></script>
</head>
<body>
  <div style="font-size:0.75rem; color:#94a3b8; margin-bottom:8px; font-weight:600;">かぶチワワの分析デッキ（<a href="https://x.com/kabuchiwa" style="color:#60a5fa; text-decoration:none;">@kabuchiwa</a>）</div>
  <nav class="nav">
__NAV__
  </nav>
  <h1>ネットキャッシュ — 財布の中身より安く売られている会社</h1>
  <p class="subtitle">最終更新: __UPDATED__ | 出所: JPX 上場銘柄一覧・Yahoo Finance の決算データ | ネットキャッシュ比率＝（流動資産＋保有株×0.7−負債の合計）÷時価総額</p>

  <div class="evidence">
    <b>用語（この3つだけ）:</b><br>
    <b>①ネットキャッシュ</b>＝流動資産 ＋ 保有株 × 0.7 − 負債の合計。1年以内に現金になる資産と保有株から、借金も買掛金も預り金も全部引いた残り（清原達郎『わが投資術』の式）。保有株は売ると税金がかかるので 0.7 倍で数える。不動産や工場は入れない。<br>
    <b>②ネットキャッシュ比率</b>＝① ÷ 時価総額。<b>1.0 以上</b>は「100万円入った財布が100万円以下で売られている」状態。<br>
    <b>③実質PER</b>＝（時価総額 − ①）÷ 純利益。会社を丸ごと買ったとき、手に入る①を差し引いて、利益の何年分で元が取れるか。①が時価総額より大きいと「現金超」と表示。<br>
    <b>注意:</b> 安いことには理由がある（小さすぎて誰も見ていない／現金を持っているが使わない・配らない）。このページは「安い」を並べるだけで、株価が上がるきっかけは示さない。流動資産には在庫も入っている（在庫が多い会社は「うち在庫」の列で確かめる）。
  </div>

  <div class="cards">
    <div class="card"><div class="label">②が 1.0 以上の会社</div><div class="v">__N1__<small>社 / __NALL__社</small></div></div>
    <div class="card"><div class="label">うち 時価総額 __SMALL__億円未満</div><div class="v">__N1S__<small>社</small></div></div>
    <div class="card"><div class="label">②が 0.5 以上 1.0 未満</div><div class="v">__N05__<small>社</small></div></div>
    <div class="card"><div class="label">②が 1.0 以上 かつ ③実質PER が出る（黒字）</div><div class="v">__N1P__<small>社</small></div></div>
  </div>

  <h2>業種別: ②が 1.0 以上の会社の数</h2>
  <div class="wrap"><table class="sec"><thead><tr><th class="l">東証33業種</th><th>②1.0以上</th><th>対象の会社数</th><th>割合</th></tr></thead><tbody>__SECTOR_ROWS__</tbody></table></div>

  <h2>一覧（②の高い順）</h2>
  <div class="ctl">
    <label>業種 <select id="fs"><option value="">すべて</option>__SECTOR_OPTS__</select></label>
    <label>市場 <select id="fm"><option value="">すべて</option><option>プライム</option><option>スタンダード</option><option>グロース</option></select></label>
    <label>②の下限 <select id="fr"><option value="1">1.0</option><option value="0.5" selected>0.5</option><option value="0.3">0.3</option><option value="-99">すべて</option></select></label>
    <label><input type="checkbox" id="fsm"> 時価総額 __SMALL__億円未満だけ</label>
    <label><input type="checkbox" id="fp"> 黒字だけ</label>
    <label>検索 <input type="text" id="fq" placeholder="コード・社名" size="12"></label>
    <span id="cnt" class="dim"></span>
  </div>
  <div class="wrap main"><table id="t"><thead><tr>
    <th class="l" data-k="c">コード</th><th class="l" data-k="n">銘柄名</th><th class="l" data-k="s">業種</th><th class="l" data-k="m">市場</th>
    <th data-k="mc">時価総額<small>億円</small></th>
    <th data-k="r">②比率<small>①÷時価総額</small></th>
    <th data-k="nc">①ネットキャッシュ<small>億円</small></th>
    <th data-k="ca">流動資産<small>億円</small></th><th data-k="cash">うち現金<small>億円</small></th><th data-k="inv">うち在庫<small>億円</small></th><th data-k="sec">保有株<small>億円（×0.7前）</small></th><th data-k="tl">負債の合計<small>億円</small></th>
    <th data-k="per">PER<small>時価総額÷純利益</small></th>
    <th data-k="rper">③実質PER<small>（時価総額−①）÷純利益</small></th>
    <th data-k="ni">純利益<small>億円</small></th>
    <th data-k="land">土地<small>簿価・億円（①に含めず）</small></th>
    <th class="l" data-k="asof">決算の基準日</th>
  </tr></thead><tbody></tbody></table></div>

  <div class="note">
    対象: 東証の内国株式（プライム・スタンダード・グロース）。銀行業・保険業・証券、商品先物取引業・その他金融業は除く（預金や顧客資産が現金に見えるため）。決算データが取れない会社は載らない（今回 __NMISS__社）。<br>
    流動資産と負債の合計は最新の四半期（無ければ年次）。保有株と土地は、四半期に行が無ければ直近の年次の値。<br>
    純利益は直近4四半期の合計（そろわなければ直近の年度）。赤字の会社は PER と実質PER を出さない。時価総額は、②が 0.5 以上の会社は更新時の株価、ほかは週1回更新の値。<br>
    土地は帳簿の値（買ったときの値段）。古くから持つ土地は時価がずっと高いことがあるが、ここでは分からない。<br>
    毎週土曜に更新。投資の勧めではありません。
  </div>
<script>
const D = __DATA__;
const SMALL = __SMALL__;
let sk = "r", sd = -1;
const f1 = v => v == null ? '<span class="dim">—</span>' : v.toLocaleString("ja-JP", {maximumFractionDigits: 1});
const f0 = v => v == null ? '<span class="dim">—</span>' : Math.round(v).toLocaleString("ja-JP");
function draw() {
  const s = fs.value, m = fm.value, r = parseFloat(fr.value), q = fq.value.trim().toLowerCase();
  let rows = D.filter(x => (!s || x.s === s) && (!m || x.m === m) && x.r >= r && (!fsm.checked || x.mc < SMALL) && (!fp.checked || (x.ni != null && x.ni > 0)) && (!q || x.c.toLowerCase().includes(q) || x.n.toLowerCase().includes(q)));
  rows.sort((a, b) => { let x = a[sk], y = b[sk]; if (x == null) return 1; if (y == null) return -1; return (typeof x === "string" ? x.localeCompare(y, "ja") : x - y) * sd; });
  cnt.textContent = rows.length + "社";
  document.querySelector("#t tbody").innerHTML = rows.slice(0, 600).map(x => `<tr>
    <td class="l">${x.c}</td><td class="l"><span class="nm" title="${x.n}">${x.n}</span></td><td class="l">${x.s}</td><td class="l">${x.m}${x.mc < SMALL ? '<span class="tag">小型</span>' : ''}</td>
    <td>${f0(x.mc)}</td><td class="${x.r >= 1 ? 'big' : (x.r >= 0.5 ? 'mid' : '')}">${x.r.toFixed(2)}</td><td>${f0(x.nc)}</td>
    <td>${f0(x.ca)}</td><td>${f0(x.cash)}</td><td>${f0(x.inv)}</td><td>${f0(x.sec)}</td><td>${f0(x.tl)}</td>
    <td>${f1(x.per)}</td><td>${x.per == null ? '<span class="dim">—</span>' : (x.rper <= 0 ? '<span class="big">現金超</span>' : f1(x.rper))}</td><td>${f1(x.ni)}</td><td>${f0(x.land)}</td><td class="l dim">${x.asof || ''}</td></tr>`).join("");
}
document.querySelectorAll("#t thead th").forEach(th => th.onclick = () => { const k = th.dataset.k; if (sk === k) sd = -sd; else { sk = k; sd = (k === "c" || k === "n" || k === "s" || k === "m") ? 1 : -1; } draw(); });
[fs, fm, fr, fsm, fp].forEach(e => e.onchange = draw); fq.oninput = draw;
draw();
</script>
</body>
</html>
"""


def generate_html(rows, n_all, n_miss):
    ok = rows
    n1 = [r for r in ok if r["r"] >= 1.0]
    n05 = [r for r in ok if 0.5 <= r["r"] < 1.0]
    n1p = [r for r in n1 if r["per"] is not None]
    secs = {}
    for r in ok:
        s = secs.setdefault(r["s"], [0, 0])
        s[1] += 1
        if r["r"] >= 1.0:
            s[0] += 1
    sec_rows = "".join(f'<tr><td class="l">{k}</td><td>{v[0]}</td><td>{v[1]}</td><td>{v[0] / v[1] * 100:.1f}%</td></tr>'
                       for k, v in sorted(secs.items(), key=lambda x: (-x[1][0], -x[1][0] / x[1][1])) if v[0] > 0)
    now = datetime.datetime.now()
    html = (HTML_TEMPLATE.replace("__DATE__", now.strftime("%Y-%m-%d")).replace("__UPDATED__", now.strftime("%Y-%m-%d %H:%M"))
            .replace("__NAV__", nav_html()).replace("__N1S__", str(sum(1 for r in n1 if r["mc"] < SMALL_OKU)))
            .replace("__N1__", str(len(n1))).replace("__NALL__", f"{n_all:,}").replace("__N05__", str(len(n05))).replace("__N1P__", str(len(n1p)))
            .replace("__SMALL__", str(SMALL_OKU)).replace("__NMISS__", str(n_miss)).replace("__SECTOR_ROWS__", sec_rows)
            .replace("__SECTOR_OPTS__", "".join(f"<option>{k}</option>" for k in sorted(secs)))
            .replace("__DATA__", json.dumps(rows, ensure_ascii=False, separators=(",", ":"))))
    with open(REPORT_HTML, "w", encoding="utf-8", newline="\n") as f:
        f.write(html)
    log(f"HTML 出力: 比率1.0以上 {len(n1)}社（小型 {sum(1 for r in n1 if r['mc'] < SMALL_OKU)}・黒字 {len(n1p)}）／0.5〜1.0 {len(n05)}社")


def save_history(rows):
    src = HISTORY_JSON if os.path.exists(HISTORY_JSON) else OLD_HISTORY_JSON   # 初回だけ旧名のファイルから引き継ぐ
    hist = json.load(open(src, encoding="utf-8")) if os.path.exists(src) else {}
    today = datetime.date.today().isoformat()
    hist[today] = [[r["c"], r["r"], r["mc"], r["rper"]] for r in rows if r["r"] >= LIST_MIN_RATIO]
    json.dump(hist, open(HISTORY_JSON, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))
    log(f"履歴保存: {len(hist)}回分（今回 {len(hist[today])}社）")


def push_to_github():
    try:
        from git_lock_helper import wait_for_git_lock
        wait_for_git_lock(SCRIPT_DIR)
    except Exception:
        pass
    log("GitHub Pages に公開中...")
    today = datetime.date.today().isoformat()
    subprocess.run(["git", "-C", SCRIPT_DIR, "add", REPORT_HTML, "netcash_screen.py", "netcash_cache.json", "netcash_rireki.json"], check=True)
    result = subprocess.run(["git", "-C", SCRIPT_DIR, "commit", "-m", "update netcash report " + today], capture_output=True)
    if result.returncode != 0:
        msg = result.stdout.decode(errors="ignore") + result.stderr.decode(errors="ignore")
        if "nothing to commit" in msg:
            log("  commit skip (already committed)")
        else:
            log("  commit failed: " + msg)
            return
    for attempt in range(1, 6):
        try:
            subprocess.run(["git", "-C", SCRIPT_DIR, "pull", "--rebase", "--autostash"], check=True)
            subprocess.run(["git", "-C", SCRIPT_DIR, "push"], check=True)
            log("  Done: https://ichikon77.github.io/minervini/netcash.html")
            return
        except subprocess.CalledProcessError as e:
            log(f"  push failed (attempt {attempt}/5): {e}")
            time.sleep(10)
    log("  push failed finally")


def main():
    log("ネットキャッシュ 開始")
    cache = json.load(open(CACHE_JSON, encoding="utf-8")) if os.path.exists(CACHE_JSON) else {}
    stocks = cache.get("stocks", {})
    uni = load_universe(cache)
    if not uni:
        log("エラー: 銘柄一覧がありません → 更新しません")
        sys.exit(1)
    codes = sorted(c for c, u in uni.items() if u["sector"] not in EXCLUDE_SECTORS)
    if "--test" in sys.argv:
        codes = codes[::max(1, len(codes) // 150)][:150]
    log(f"対象: {len(codes)}銘柄（金融4業種 {sum(1 for u in uni.values() if u['sector'] in EXCLUDE_SECTORS)}銘柄を除く）")

    today = datetime.date.today()
    def stale(c):
        f = stocks.get(c, {}).get("fetched")
        return (not f) or (today - datetime.date.fromisoformat(f)).days >= REFRESH_DAYS
    todo = [c for c in codes if stale(c)]
    if "--max" in sys.argv:
        todo = todo[:int(sys.argv[sys.argv.index("--max") + 1])]
    log(f"取得する銘柄: {len(todo)}（キャッシュ利用 {len(codes) - len(todo)}）")
    okn = 0
    t0 = time.time()
    if todo:
        def work(c):
            for attempt in range(2):
                try:
                    d = fetch_one(c)
                    if d:
                        return c, d
                except Exception:
                    pass
                time.sleep(1.5)
            return c, None
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for i, (c, d) in enumerate(ex.map(work, todo), 1):
                if d:
                    stocks[c] = d          # 失敗した銘柄は前回の値を残す
                    okn += 1
                if i % 300 == 0:
                    log(f"  {i}/{len(todo)} 取得 成功 {okn}（{time.time() - t0:.0f}秒）")
        rate = okn / len(todo)
        log(f"取得 成功 {okn}/{len(todo)}（{rate * 100:.0f}%、{time.time() - t0:.0f}秒）")
        if rate < 0.5 and len(todo) >= 50:
            log("  成功率が 50% 未満 → キャッシュを保存せず、ページも更新しません")
            sys.exit(1)
        if "--test" not in sys.argv:
            json.dump({"updated": today.isoformat(), "universe": uni, "stocks": stocks}, open(CACHE_JSON, "w", encoding="utf-8"), ensure_ascii=False, separators=(",", ":"))

    caps = json.load(open(MCAP_CACHE, encoding="utf-8")) if os.path.exists(MCAP_CACHE) else {}
    need = [c for c in codes if c in stocks and not caps.get(c)]
    if need:
        log(f"時価総額がキャッシュに無い {len(need)}銘柄を yfinance から取得")
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for c, mc in zip(need, ex.map(fetch_mcap_oku, need)):
                if mc:
                    caps[c] = mc
    rows, miss = [], 0
    for c in codes:
        d, mc = stocks.get(c), caps.get(c)
        if not d or not mc or mc <= 0:
            miss += 1
            continue
        row = compute(c, uni[c], d, mc)
        if row is None:
            miss += 1
            continue
        rows.append(row)
    # 上位に出る銘柄は時価総額を取り直す（週1のキャッシュが古い・ずれている銘柄で比率が化けるのを防ぐ）
    cand = [r["c"] for r in rows if r["r"] >= LIST_MIN_RATIO]
    if cand and "--nomcap" not in sys.argv:
        fresh = {}
        with ThreadPoolExecutor(max_workers=WORKERS) as ex:
            for c, mc in zip(cand, ex.map(fetch_mcap_oku, cand)):
                if mc:
                    fresh[c] = mc
        changed = sum(1 for c in fresh if abs(fresh[c] / caps[c] - 1) > 0.2)
        log(f"時価総額の取り直し: {len(fresh)}/{len(cand)}銘柄（キャッシュと 20% 以上ずれ {changed}）")
        if fresh:
            rows = [compute(r["c"], uni[r["c"]], stocks[r["c"]], fresh.get(r["c"], r["mc"])) if r["c"] in fresh else r for r in rows]
    rows.sort(key=lambda r: -r["r"])
    if len(rows) < 100 and "--test" not in sys.argv:
        log(f"エラー: 計算できた銘柄が {len(rows)} しかありません → 更新しません")
        sys.exit(1)
    log("  上位5: " + "、".join(f"{r['n']} {r['r']:.2f}" for r in rows[:5]))
    generate_html(rows, len(codes), miss)
    if "--test" not in sys.argv:
        save_history(rows)
    if "--nopush" in sys.argv or "--test" in sys.argv:
        log("push スキップ")
    else:
        push_to_github()
    log("完了")


if __name__ == "__main__":
    main()
