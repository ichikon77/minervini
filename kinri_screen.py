# -*- coding: utf-8 -*-
"""
金利と為替（答え合わせダッシュボード） → HTML出力 → GitHub Pages公開

日米の金利・イールドカーブ・ドル円を並べ、「理論通りに動いているか」を検証する。
  理論1: 日米10年金利差が拡大 → 円安（ドル円上昇）、縮小 → 円高
  理論2: US10Y-US02Y（米カーブ）拡大 → 米銀行株(KBE)上昇
  理論3: JP10Y-JP02Y（日カーブ）拡大 → 日本の銀行株(1615.T)上昇
理論通り=青、逆行=赤（逆行は「何かが起きている」アラート）、微動=判定なし。

データ源:
  - US10Y: yfinance ^TNX / US02Y: yfinance 2YY=F(2年利回り先物)
  - JP10Y/JP02Y: 財務省 国債金利情報CSV（公式・前営業日分）
  - ドル円/KBE/1615.T: yfinance
履歴保存は不要（毎回2年分を取得して計算）。
"""

import os
import re
import sys
import json
import time
import subprocess
import datetime

import requests
import pandas as pd
import yfinance as yf

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
REPORT_HTML = "kinri.html"

MOF_ALL_URL = "https://www.mof.go.jp/jgbs/reference/interest_rate/data/jgbcm_all.csv"
MOF_CUR_URL = "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
}

# 表示列: (ラベル, 営業日数)  年初来は別計算
PERIODS = [("3営業日", 3), ("5営業日", 5), ("15営業日", 15),
           ("1ヶ月", 21), ("3ヶ月", 63)]
COLS = ["3営業日", "5営業日", "15営業日", "1ヶ月", "3ヶ月", "年初来"]

# 判定の閾値（これ未満の微動はノイズ扱いで判定しない）
RATE_TH_BPS = 2.0   # 金利・スプレッドの変化
PX_TH_PCT = 0.3     # ドル円・銀行株の変化


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# -----------------------------------------
# データ取得
# -----------------------------------------
def wareki_to_date(s):
    """'R8.7.1' -> datetime.date(2026, 7, 1)"""
    m = re.match(r"([RHS])(\d+)\.(\d+)\.(\d+)", s.strip())
    if not m:
        return None
    base = {"R": 2018, "H": 1988, "S": 1925}[m.group(1)]
    try:
        return datetime.date(base + int(m.group(2)), int(m.group(3)), int(m.group(4)))
    except ValueError:
        return None


def fetch_jgb():
    """財務省CSVから JP02Y / JP10Y の日次系列を取得（全期間+当月分をマージ）"""
    recs = {}
    for url in [MOF_ALL_URL, MOF_CUR_URL]:
        r = requests.get(url, headers=HEADERS, timeout=30)
        r.raise_for_status()
        txt = r.content.decode("shift_jis", errors="replace")
        for line in txt.splitlines():
            cols = line.split(",")
            if len(cols) < 11:
                continue
            d = wareki_to_date(cols[0])
            if d is None or d.year < 2023:
                continue

            def num(x):
                x = x.strip()
                try:
                    return float(x)
                except ValueError:
                    return None
            v2, v10 = num(cols[2]), num(cols[10])
            if v2 is not None and v10 is not None:
                recs[d] = (v2, v10)
    if not recs:
        raise RuntimeError("財務省CSVから金利データを取得できませんでした")
    idx = sorted(recs)
    jp2 = pd.Series([recs[d][0] for d in idx], index=pd.to_datetime(idx))
    jp10 = pd.Series([recs[d][1] for d in idx], index=pd.to_datetime(idx))
    log(f"  JGB金利: {len(idx)}日分（最新 {idx[-1]}）")
    return jp2, jp10


def fetch_yf():
    """yfinanceから US10Y/US02Y/ドル円/KBE/1615.T/日経平均 を取得"""
    tickers = ["^TNX", "2YY=F", "USDJPY=X", "KBE", "1615.T", "^N225"]
    data = yf.download(tickers, period="2y", auto_adjust=True,
                       progress=False, group_by="ticker", threads=True)
    out = {}
    for t in tickers:
        close = data[t]["Close"].dropna()
        if len(close) < 100:
            raise RuntimeError(f"{t} のデータが不足（{len(close)}本）")
        close.index = close.index.tz_localize(None).normalize()
        out[t] = close
    log(f"  yfinance: {len(tickers)}銘柄（最新 {out['USDJPY=X'].index[-1].date()}）")
    return out


def build_frame():
    """全系列を日付でマージした DataFrame（前値埋め）"""
    jp2, jp10 = fetch_jgb()
    y = fetch_yf()
    df = pd.DataFrame({
        "US10Y": y["^TNX"],
        "US02Y": y["2YY=F"],
        "JP10Y": jp10,
        "JP02Y": jp2,
        "USDJPY": y["USDJPY=X"],
        "KBE": y["KBE"],
        "JPBANK": y["1615.T"],
        "NIKKEI": y["^N225"],
    }).sort_index()
    df = df.ffill().dropna()
    df["US_CURVE"] = df["US10Y"] - df["US02Y"]      # 米イールドカーブ
    df["JP_CURVE"] = df["JP10Y"] - df["JP02Y"]      # 日イールドカーブ
    df["USJP10"] = df["US10Y"] - df["JP10Y"]        # 日米10年金利差
    return df


# -----------------------------------------
# 変化量の計算
# -----------------------------------------
def changes(df, col, kind):
    """各期間の変化量を返す。kind='rate'ならbps、'px'なら%"""
    s = df[col]
    cur = float(s.iloc[-1])
    out = {"今日": cur}
    for label, n in PERIODS:
        if len(s) > n:
            base = float(s.iloc[-1 - n])
            out[label] = (cur - base) * 100 if kind == "rate" else (cur / base - 1) * 100
        else:
            out[label] = None
    # 年初来（前年末終値比）
    year = s.index[-1].year
    prev = s[s.index.year < year]
    if len(prev):
        base = float(prev.iloc[-1])
        out["年初来"] = (cur - base) * 100 if kind == "rate" else (cur / base - 1) * 100
    else:
        out["年初来"] = None
    return out


# -----------------------------------------
# 判定（答え合わせ）
# -----------------------------------------
def judge(drv_bps, ans_pct, drv_name, ans_name, legs=None, soften=False):
    """
    drv_bps: 理論の起点（金利差の変化 bps）、ans_pct: 答え側（価格の変化 %）
    legs: (a_bps, b_bps, a_name, b_name) スプレッドの内訳（例: 10Yの変化, 2Yの変化）
    soften=True: 逆行でも短い側(b)主導＝政策金利の織り込み型なら黄色(j-mid)に緩和
    戻り値: (css_class, tooltip)
    """
    if drv_bps is None or ans_pct is None:
        return "", ""
    tip = f"{drv_name} {drv_bps:+.1f}bps / {ans_name} {ans_pct:+.2f}%"
    detail, short_led = "", False
    if legs and legs[0] is not None and legs[1] is not None:
        a, b, an, bn = legs
        short_led = abs(b) > abs(a)
        lead = f"{bn}主導" if short_led else f"{an}主導"
        detail = f"（内訳 {an}{a:+.1f} / {bn}{b:+.1f}bps → {lead}）"
    if abs(drv_bps) < RATE_TH_BPS or abs(ans_pct) < PX_TH_PCT:
        return "j-none", tip + detail + " → 微動のため判定なし"
    if (drv_bps > 0) == (ans_pct > 0):
        return "j-ok", tip + detail + " → 同方向（理論通り）"
    if soften and short_led:
        return "j-mid", tip + detail + " → 逆行だが2Y主導（利上げ/利下げの織り込み型）のため説明可能"
    return "j-ng", tip + detail + " → 逆行（要注意）"


# -----------------------------------------
# 日経×ドル円 トレンド4象限（ジグザグ方式: 実際の天井・底で区切る）
# -----------------------------------------
ZZ_TH_NIKKEI = 0.05   # 日経: 直近極値から5%逆行でトレンド転換と確定
ZZ_TH_FX = 0.025      # ドル円: 2.5%逆行で転換（ボラが小さいため閾値も小さく）
CORR_START = "2009-06-01"  # 履歴の開始日（riron等と揃える）

# 円キャリー燃料計: CFTC投機筋の円先物ネットポジション（vixデッキと同じCOT API）
# APIは1986年まで遡れる。2009-06以降（約890週）を全表示する
YEN_CFTC_URL = ("https://publicreporting.cftc.gov/resource/6dca-aqww.json"
                "?$where=starts_with(market_and_exchange_names,'JAPANESE%20YEN')"
                "%20AND%20report_date_as_yyyy_mm_dd%20>=%20'2009-06-01'"
                "&$select=report_date_as_yyyy_mm_dd,noncomm_positions_long_all,noncomm_positions_short_all"
                "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=1200")
YEN_SHORT_EXTREME = -150000  # ネットがこれ以下 = 燃料満タン（濃赤）
YEN_SHORT_HEAVY = -100000    # これ以下 = 燃料多め（薄赤）
YEN_UNWIND_PCT = 25          # 直近ピークショートから25%以上減 = 巻き戻し進行中サイン

QUAD_STYLE = {
    "円安×株高": "background:rgba(34,197,94,0.22); color:#86efac",    # 教科書通り（緑）
    "円高×株安": "background:rgba(239,68,68,0.25); color:#fca5a5",    # リスクオフ連動・暴落型（赤）
    "円安×株安": "background:rgba(251,146,60,0.28); color:#fdba74",   # 日本売り疑い（オレンジ）
    "円高×株高": "background:rgba(96,165,250,0.22); color:#93c5fd",   # 円と無関係の強さ（青）
}


def fetch_corr_long():
    """相関レジーム用の長期データ（2009年〜）。日経とドル円をmaxで取得"""
    n = yf.Ticker("^N225").history(period="max")["Close"]
    fx = yf.Ticker("JPY=X").history(period="max")["Close"]
    n.index = n.index.tz_localize(None).normalize()
    fx.index = fx.index.tz_localize(None).normalize()
    df = pd.DataFrame({"NIKKEI": n, "USDJPY": fx}).dropna()
    return df[df.index >= CORR_START]


def zigzag(s, th):
    """ジグザグ転換点検出（TradingViewのZigZagと同じ考え方）。
    直近の極値からth(%)逆行した時点で「トレンド転換・極値の日が天井/底」と確定する。
    戻り値: ([(極値日, 極値, 新方向)], 現在のトレンド)  新方向'下'=極値は天井, '上'=極値は底"""
    turns = []
    hi_v, hi_d = s.iloc[0], s.index[0]
    lo_v, lo_d = s.iloc[0], s.index[0]
    trend = None
    for d, v in s.items():
        if v > hi_v:
            hi_v, hi_d = v, d
        if v < lo_v:
            lo_v, lo_d = v, d
        if trend is None:
            if v <= hi_v * (1 - th):
                trend = "下"
                turns.append((hi_d, hi_v, "下"))
                lo_v, lo_d = v, d
            elif v >= lo_v * (1 + th):
                trend = "上"
                turns.append((lo_d, lo_v, "上"))
                hi_v, hi_d = v, d
        elif trend == "上":
            if v <= hi_v * (1 - th):
                turns.append((hi_d, hi_v, "下"))
                trend = "下"
                lo_v, lo_d = v, d
        else:
            if v >= lo_v * (1 + th):
                turns.append((lo_d, lo_v, "上"))
                trend = "上"
                hi_v, hi_d = v, d
    return turns, trend


def _dir_series(idx, turns):
    """転換点リスト → 各日のトレンド方向Series（転換点の翌日から新方向）"""
    ds = pd.Series(index=idx, dtype=object)
    for i, (d, v, nd) in enumerate(turns):
        end = turns[i + 1][0] if i + 1 < len(turns) else idx[-1]
        ds[(ds.index > d) & (ds.index <= end)] = nd
    return ds


def corr_regime_data(df):
    """ジグザグで検出した実際の天井・底で4象限（円安/円高 × 株高/株安）区間を作る。
    区間の切れ目 = 日経またはドル円の天井/底の実日付（チャートの山谷と一致）。
    戻り値: (現在トレンドdict, 現在象限, 転換点リスト, 区間リスト)"""
    n_turns, n_trend = zigzag(df["NIKKEI"], ZZ_TH_NIKKEI)
    f_turns, f_trend = zigzag(df["USDJPY"], ZZ_TH_FX)
    ndir = _dir_series(df.index, n_turns)
    fdir = _dir_series(df.index, f_turns)

    def quad(f, s):
        if f == "上" and s == "上":
            return "円安×株高"
        if f == "下" and s == "下":
            return "円高×株安"
        if f == "上" and s == "下":
            return "円安×株安"
        if f == "下" and s == "上":
            return "円高×株高"
        return None

    labels = pd.Series([quad(f, s) for f, s in zip(fdir, ndir)],
                       index=df.index).dropna()

    # 区間化（ラベルが変わった日 = どちらかの天井/底の実日付）
    periods = []
    cur = None
    start = None
    for d, l in labels.items():
        if l != cur:
            if cur is not None:
                periods.append((start, d, cur))
            cur, start = l, d
    periods.append((start, labels.index[-1], cur))

    out = []
    for i, (s, e, l) in enumerate(periods):
        seg = df[(df.index >= s) & (df.index <= e)]
        if len(seg) < 2:
            continue
        out.append({
            "start": s, "end": e, "label": l, "days": len(seg),
            "nikkei": (seg["NIKKEI"].iloc[-1] / seg["NIKKEI"].iloc[0] - 1) * 100,
            "dd": (seg["NIKKEI"].min() / seg["NIKKEI"].iloc[0] - 1) * 100,
            "fx": (seg["USDJPY"].iloc[-1] / seg["USDJPY"].iloc[0] - 1) * 100,
            "ongoing": i + 1 >= len(periods),
        })

    # 直近の転換点（両系列マージ・新しい順8件）
    marked = ([(d, "日経", "天井" if nd == "下" else "底", v) for d, v, nd in n_turns]
              + [(d, "ドル円", "円安ピーク" if nd == "下" else "円高ピーク", v) for d, v, nd in f_turns])
    marked.sort(key=lambda x: x[0], reverse=True)
    cur_state = {"日経": n_trend, "ドル円": f_trend}
    return cur_state, (periods[-1][2] if periods else None), marked[:8], out


def fetch_yen_cot():
    """CFTC投機筋の円先物ネットポジション週次 [(date, net, long, short), ...] 新しい順"""
    import urllib.request
    req = urllib.request.Request(YEN_CFTC_URL, headers={"User-Agent": "Mozilla/5.0"})
    data = json.loads(urllib.request.urlopen(req, timeout=30).read())
    rows = []
    for d in data:
        try:
            lo = int(d["noncomm_positions_long_all"])
            sh = int(d["noncomm_positions_short_all"])
            rows.append((datetime.date.fromisoformat(d["report_date_as_yyyy_mm_dd"][:10]),
                         lo - sh, lo, sh))
        except (KeyError, ValueError):
            continue
    rows.sort(reverse=True)
    return rows


def build_yen_cot_html():
    """円キャリー燃料計（CFTC円ネットポジション）のHTML"""
    try:
        rows = fetch_yen_cot()
        if len(rows) < 20:
            raise RuntimeError(f"データ不足（{len(rows)}週）")
        log(f"  円COT: {len(rows)}週分（最新 {rows[0][0]} ネット {rows[0][1]:+,}枚）")
    except Exception as e:
        log(f"  円COT取得をスキップ: {e}")
        return ""

    cur_d, cur_net, cur_l, cur_s = rows[0]
    # 直近1年のピークショート（最小ネット）と巻き戻し率
    yr = [r for r in rows if (cur_d - r[0]).days <= 365]
    peak_net = min(r[1] for r in yr)
    unwind = (1 - cur_net / peak_net) * 100 if peak_net < 0 else 0
    # 3年パーセンタイル（0=最ショート）
    yr3 = [r[1] for r in rows if (cur_d - r[0]).days <= 365 * 3]
    pctile = sum(1 for v in yr3 if v < cur_net) / len(yr3) * 100

    if cur_net <= YEN_SHORT_EXTREME:
        level = ('<span style="background:rgba(220,38,38,0.35); color:#fecaca; padding:1px 10px; '
                 'border-radius:9px; font-weight:700">燃料満タン（歴史的ショート）</span>')
    elif cur_net <= YEN_SHORT_HEAVY:
        level = ('<span style="background:rgba(220,38,38,0.18); color:#fca5a5; padding:1px 10px; '
                 'border-radius:9px; font-weight:700">燃料多め</span>')
    elif cur_net < 0:
        level = ('<span style="background:rgba(100,116,139,0.3); color:#cbd5e1; padding:1px 10px; '
                 'border-radius:9px; font-weight:700">燃料普通</span>')
    else:
        level = ('<span style="background:rgba(34,197,94,0.22); color:#86efac; padding:1px 10px; '
                 'border-radius:9px; font-weight:700">ネットロング（キャリーほぼ解消）</span>')
    unwind_note = ""
    if peak_net < 0 and unwind >= YEN_UNWIND_PCT:
        unwind_note = (f' <span style="background:rgba(251,191,36,0.25); color:#fde68a; padding:1px 10px; '
                       f'border-radius:9px; font-weight:700">⚠ 巻き戻し進行中（ピーク比-{unwind:.0f}%）</span>')

    def bar_html(net):
        w = min(int(abs(net) / 4000), 60)
        color = "#f87171" if net < 0 else "#4ade80"
        return (f'<div style="display:inline-block; width:{max(w, 2)}px; height:9px; '
                f'background:{color}; border-radius:2px"></div>')

    # 直近12週の詳細表
    trs = []
    for d, net, lo, sh in rows[:12]:
        style = ' style="background:rgba(220,38,38,0.15)"' if net <= YEN_SHORT_EXTREME else ""
        trs.append(f'<tr{style}><td style="padding:2px 10px">{d.strftime("%m/%d")}</td>'
                   f'<td style="padding:2px 10px; text-align:right" class="{"neg" if net < 0 else "pos"}">{net:+,}</td>'
                   f'<td style="padding:2px 10px; text-align:left">{bar_html(net)}</td></tr>')

    # 全期間の月次サマリー（各月の月末値=その月の最終報告週。2009年6月〜）
    monthly = {}
    for d, net, lo, sh in rows:  # rowsは新しい順なので、最初に出た週がその月の最終報告
        ym = d.strftime("%Y/%m")
        if ym not in monthly:
            monthly[ym] = (d, net)
    mtrs = []
    for ym in sorted(monthly, reverse=True):
        d, net = monthly[ym]
        style = ""
        if net <= YEN_SHORT_EXTREME:
            style = ' style="background:rgba(220,38,38,0.15)"'
        elif net >= 50000:
            style = ' style="background:rgba(34,197,94,0.10)"'
        mtrs.append(f'<tr{style}><td style="padding:2px 10px">{ym}</td>'
                    f'<td style="padding:2px 10px; text-align:right" class="{"neg" if net < 0 else "pos"}">{net:+,}</td>'
                    f'<td style="padding:2px 10px; text-align:left">{bar_html(net)}</td></tr>')

    return f"""
  <h2 style="font-size:1.05rem; color:#cbd5e1; margin:26px 0 8px;">円キャリー燃料計（CFTC投機筋の円ポジション）</h2>
  <p style="font-size:0.8rem; color:#94a3b8; margin-bottom:10px;">
    最新（{cur_d.strftime("%m/%d")}報告）: ネット <b style="font-size:1rem" class="{"neg" if cur_net < 0 else "pos"}">{cur_net:+,}枚</b>
    （ロング{cur_l:,} / ショート{cur_s:,}） {level}{unwind_note}<br>
    <span style="font-size:0.76rem; color:#64748b">3年レンジで下位{pctile:.0f}%タイル（0%に近いほど極端な円ショート） /
    直近1年のピークショート {peak_net:+,}枚 → 現在まで{unwind:.0f}%巻き戻し</span></p>
  <div style="display:flex; gap:28px; flex-wrap:wrap; align-items:flex-start;">
  <div>
  <p style="font-size:0.76rem; color:#94a3b8; margin-bottom:4px;">直近12週（週次）</p>
  <table style="font-size:0.78rem; border-collapse:collapse;">
    <tr><td style="padding:2px 10px; color:#64748b">報告日</td><td style="padding:2px 10px; color:#64748b">ネット枚数</td>
    <td style="padding:2px 10px; color:#64748b"></td></tr>
{chr(10).join(trs)}
  </table>
  </div>
  <div>
  <p style="font-size:0.76rem; color:#94a3b8; margin-bottom:4px;">2009年6月〜の全履歴（月末値・スクロール）</p>
  <div style="max-height:420px; overflow-y:auto; border:1px solid #1e293b; border-radius:6px;">
  <table style="font-size:0.78rem; border-collapse:collapse;">
    <tr><td style="padding:2px 10px; color:#64748b">年月</td><td style="padding:2px 10px; color:#64748b">ネット枚数</td>
    <td style="padding:2px 10px; color:#64748b"></td></tr>
{chr(10).join(mtrs)}
  </table>
  </div>
  </div>
  </div>
  <p style="font-size:0.78rem; color:#64748b; margin-top:10px; line-height:1.8; max-width:980px;">
    ・投機筋の円ショート = 円を借りて売り高利回り資産を買う<b>円キャリー取引の積み上がり</b>の近似。
    ショートが深いほど、円高反転時の巻き戻し（円買い戻し+株投げ売り）の燃料が大きい。<br>
    ・<b>{YEN_SHORT_EXTREME/10000:+.0f}万枚以下 = 燃料満タン</b>（2024/8植田ショック直前は-18万枚前後の歴史的ショートだった）。
    ネットの<b>急減（ピーク比-{YEN_UNWIND_PCT}%以上）は巻き戻し開始のサイン</b>で、上のジグザグの「円安ピーク確定」より早く出ることがある先行指標。<br>
    ・シカゴ円先物のCOT（毎週金曜公表・火曜時点）。<a href="vix.html" style="color:#60a5fa">VIX温度計</a>のCFTCだまし判定と同じデータ源の円版。
  </p>"""


def build_corr_html(df):
    try:
        long_df = fetch_corr_long()
        cur_state, cur_quad, turns, periods = corr_regime_data(long_df)
        log(f"  トレンド4象限(ジグザグ): {long_df.index[0].date()}〜 区間{len(periods)}")
    except Exception as e:
        log(f"  トレンド4象限生成をスキップ: {e}")
        return ""

    def badge(l):
        return (f'<span style="{QUAD_STYLE[l]}; padding:1px 9px; border-radius:9px; '
                f'font-size:0.76rem; font-weight:700">{l}</span>')

    # 転換履歴（新しい順・2009年からの全区間、スクロール表示）
    hist_rows = []
    for p in reversed(periods):
        end_s = "継続中" if p["ongoing"] else p["end"].strftime("%Y/%m/%d")
        row_style = ' style="background:rgba(30,64,175,0.15)"' if p["ongoing"] else ""
        hist_rows.append(
            f'      <tr{row_style}><td>{p["start"].strftime("%Y/%m/%d")}</td>'
            f'<td>{end_s}</td>'
            f'<td>{badge(p["label"])}</td>'
            f'<td>{p["days"]}日</td>'
            f'<td class="{"pos" if p["nikkei"] > 0 else "neg"}">{p["nikkei"]:+.1f}%</td>'
            f'<td class="neg">{p["dd"]:+.1f}%</td>'
            f'<td class="{"pos" if p["fx"] > 0 else "neg"}">{p["fx"]:+.1f}%</td></tr>')

    # 直近の天井・底（両系列マージ）
    spark = []
    for d, series, kind, v in turns:
        color = "#f87171" if kind in ("天井", "円安ピーク") else "#4ade80"
        val = f"{v:,.0f}円" if series == "日経" else f"{v:.1f}円"
        spark.append(f'<tr><td style="padding:2px 10px">{d.strftime("%Y/%m/%d")}</td>'
                     f'<td style="padding:2px 10px">{series}</td>'
                     f'<td style="padding:2px 10px; color:{color}; font-weight:700">{kind}</td>'
                     f'<td style="padding:2px 10px; text-align:right">{val}</td></tr>')

    n_tr = cur_state.get("日経")
    f_tr = cur_state.get("ドル円")
    return f"""
  <h2 style="font-size:1.05rem; color:#cbd5e1; margin:26px 0 8px;">日経平均 × ドル円のトレンド4象限（天井・底で区切る転換の記録）</h2>
  <p style="font-size:0.8rem; color:#94a3b8; margin-bottom:10px;">
    ジグザグ方式: 日経は直近極値から{ZZ_TH_NIKKEI*100:.0f}%・ドル円は{ZZ_TH_FX*100:.1f}%逆行した時点でトレンド転換と確定し、
    <b>実際の天井・底の日付</b>で区間を区切る（TradingViewのZigZagと同じ考え方）。
    現在: 日経<b>{"上昇" if n_tr == "上" else "下降"}</b> × ドル円<b>{"円安" if f_tr == "上" else "円高"}</b>トレンド → {badge(cur_quad)}</p>
  <p style="font-size:0.78rem; color:#94a3b8; margin-bottom:10px;">
    {badge("円安×株高")} 教科書通りの円安ドリブン相場
    {badge("円高×株高")} 円と無関係の強さ（業績・テーマ主導）
    {badge("円安×株安")} 円安が効かない=<b>日本売り疑い</b>（JP10Y急騰併発なら最警戒）
    {badge("円高×株安")} リスクオフ連動（キャリー巻き戻し・<b>歴代の暴落はこの型</b>）</p>
  <div style="display:flex; gap:28px; flex-wrap:wrap; align-items:flex-start;">
  <div class="table-wrap" style="max-width:700px; max-height:520px; overflow-y:auto;">
  <table>
    <thead><tr><th style="text-align:left">開始</th><th style="text-align:left">終了</th><th style="text-align:left">型</th>
    <th>期間</th><th>日経騰落</th><th>日経最大沈み</th><th>ドル円騰落</th></tr></thead>
    <tbody>
{chr(10).join(hist_rows)}
    </tbody>
  </table>
  </div>
  <div>
  <p style="font-size:0.76rem; color:#94a3b8; margin-bottom:4px;">直近の天井・底（確定済みの転換点）</p>
  <table style="font-size:0.78rem; border-collapse:collapse;">
    <tr><td style="padding:2px 10px; color:#64748b">日付</td><td style="padding:2px 10px; color:#64748b">系列</td>
    <td style="padding:2px 10px; color:#64748b">種別</td><td style="padding:2px 10px; color:#64748b">値</td></tr>
{chr(10).join(spark)}
  </table>
  </div>
  </div>
  <p style="font-size:0.78rem; color:#64748b; margin-top:10px; line-height:1.8; max-width:980px;">
    ・区間の切れ目 = 日経またはドル円の<b>天井・底の実日付</b>。転換の確定はそこから逆行{ZZ_TH_NIKKEI*100:.0f}%/{ZZ_TH_FX*100:.1f}%が
    出た時点なので、直近数日の山谷はまだ表に出ていないことがある（ダマシ防止のコスト）。<br>
    ・「日経最大沈み」= 期間の開始値から期間中の最安終値までの下落率（途中の深掘りを捕まえる）。<br>
    ・<b>バックテスト（2009年〜、20日前比方式）</b>: 円安×株安の局面から暴落に直結した例はほぼない（60日内-10%超 0/12回）。
    <b>歴代の暴落（2024/8植田ショック、2020/3コロナ等）はすべて円高×株安の型で発生</b> —
    円安×株安は「じわ下げ」、本当に危険なのは<b>ドル円の天井（円高転換）が確定した後の下げ</b>。<br>
    ・円高×株安に転換して下げが加速する場合は
    <a href="riron.html" style="color:#60a5fa">日経理論株価</a>のPERライン（買い下がりラダー・前月最安値）で下値目処を確認 →
    <a href="vix.html" style="color:#60a5fa">VIX温度計</a>で接近の型（パニック型79% vs 静か52%）を判定。<br>
    ・データはyfinance日次終値（2009年6月〜の全期間）。表はスクロールで過去まで遡れる。
  </p>"""


# -----------------------------------------
# FRB/日銀の織り込み差コメント
# -----------------------------------------
def orikomi_comment():
    try:
        fed = json.load(open(os.path.join(SCRIPT_DIR, "fedwatch_history.json"), encoding="utf-8"))
        boj = json.load(open(os.path.join(SCRIPT_DIR, "totan_history.json"), encoding="utf-8"))
        fed_latest = fed[sorted(fed)[-1]]
        boj_latest = boj[sorted(boj)[-1]]
        # 今後6ヶ月以内の会合の確率を合算（積み上げ利上げ幅の期待値の proxy）
        today = datetime.date.today()
        lim = today + datetime.timedelta(days=185)

        def within(meetings):
            tot, items = 0.0, []
            for k in sorted(meetings):
                y, m = int(k[:4]), int(k[5:7])
                d = datetime.date(y, m, 28)
                if today <= d <= lim:
                    tot += meetings[k]
                    items.append(f"{m}月{meetings[k]:+.0f}%")
            return tot, items
        f_tot, f_items = within(fed_latest)
        b_tot, b_items = within(boj_latest)
        diff = f_tot - b_tot
        if diff > 15:
            concl = "米側の利上げ観測が強く、日米金利差は<b>拡大方向 → 円安バイアス</b>"
        elif diff < -15:
            concl = "日本側の利上げ観測が強く、日米金利差は<b>縮小方向 → 円高バイアス</b>"
        else:
            concl = "日米の利上げ観測は拮抗しており、金利差の方向感は<b>中立</b>"
        return (f"今後6ヶ月の織り込み: FRB {'/'.join(f_items)}（計{f_tot:+.0f}%） vs "
                f"日銀 {'/'.join(b_items)}（計{b_tot:+.0f}%） → {concl}")
    except Exception as e:
        log(f"  織り込みコメント生成をスキップ: {e}")
        return ""


# -----------------------------------------
# HTML出力
# -----------------------------------------
HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>金利と為替 - {updated_date}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    background: #0f172a; color: #e2e8f0; padding: 24px;
  }}
  h1 {{ font-size: 1.5rem; margin-bottom: 4px; color: #f8fafc; }}
  .subtitle {{ color: #94a3b8; font-size: 0.9rem; margin-bottom: 20px; }}
  .nav {{ display: flex; gap: 12px; margin-bottom: 20px; font-size: 0.85rem; flex-wrap: wrap; }}
  .nav a {{
    color: #60a5fa; text-decoration: none; background: #1e293b;
    padding: 5px 14px; border-radius: 6px; border: 1px solid #334155;
  }}
  .nav a:hover {{ background: #334155; }}
  .nav a.active {{ background: #1e40af; border-color: #3b82f6; color: #bfdbfe; }}
  .legend {{ display: flex; gap: 16px; margin-bottom: 14px; font-size: 0.8rem; color: #94a3b8; flex-wrap: wrap; }}
  .legend span {{ display: flex; align-items: center; gap: 5px; }}
  .sw {{ width: 12px; height: 12px; border-radius: 3px; display: inline-block; }}
  .table-wrap {{ overflow-x: auto; max-width: 980px; }}
  table {{ border-collapse: collapse; font-size: 0.87rem; }}
  thead th {{
    background: #1e293b; color: #94a3b8; padding: 9px 13px;
    text-align: right; font-weight: 600; white-space: nowrap;
    position: sticky; top: 0; z-index: 2;
  }}
  thead th:first-child, thead th:nth-child(2) {{ text-align: left; }}
  td {{
    padding: 8px 13px; border-bottom: 1px solid #1e293b;
    text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums;
  }}
  td:first-child {{ text-align: left; font-weight: 700; }}
  td.desc {{ color: #64748b; font-size: 0.76rem; text-align: left; }}
  td.now {{ font-weight: 700; color: #f8fafc; }}
  tr:hover td {{ filter: brightness(1.2); }}
  tr.ghead td {{
    background: #1e293b; color: #fbbf24; font-weight: 700;
    font-size: 0.82rem; padding: 7px 13px; text-align: left;
    border-top: 2px solid #334155;
  }}
  tr.ghead:hover td {{ filter: none; }}
  .pos {{ color: #4ade80; }}
  .neg {{ color: #f87171; }}
  td.j-ok {{ background: rgba(59,130,246,0.28); }}
  td.j-mid {{ background: rgba(251,191,36,0.22); }}
  td.j-ng {{ background: rgba(239,68,68,0.34); font-weight: 700; }}
  td.j-none {{ color: #64748b; }}
  td[title] {{ cursor: help; }}
  .orikomi {{
    max-width: 980px; margin-top: 16px; background: #1e293b;
    border: 1px solid #334155; border-radius: 8px; padding: 12px 16px;
    font-size: 0.85rem; line-height: 1.7; color: #cbd5e1;
  }}
  .orikomi b {{ color: #fbbf24; }}
  .note {{ font-size: 0.78rem; color: #64748b; margin-top: 14px; line-height: 1.8; max-width: 980px; }}
  .updated {{ text-align: left; font-size: 0.78rem; color: #475569; margin-top: 12px; }}
</style>
<script data-goatcounter="https://kabuchiwa.goatcounter.com/count" async src="//gc.zgo.at/count.js"></script>
</head>
<body>
  <div style="font-size:0.75rem; color:#94a3b8; margin-bottom:8px; font-weight:600;"><svg width="16" height="18" viewBox="0 0 32 36" style="vertical-align:-4px; margin-right:3px"><polygon points="3,1 13,9 2,15" fill="#262626"/><polygon points="29,1 19,9 30,15" fill="#262626"/><polygon points="5,4 11,9 4.5,12.5" fill="#c98f52"/><polygon points="27,4 21,9 27.5,12.5" fill="#c98f52"/><ellipse cx="6.5" cy="21" rx="3.2" ry="5" fill="#e8d5b7"/><ellipse cx="25.5" cy="21" rx="3.2" ry="5" fill="#e8d5b7"/><circle cx="16" cy="17" r="11" fill="#262626"/><circle cx="10.5" cy="12.5" r="1.7" fill="#c98f52"/><circle cx="21.5" cy="12.5" r="1.7" fill="#c98f52"/><circle cx="11" cy="16" r="1.6" fill="#0a0a0a"/><circle cx="21" cy="16" r="1.6" fill="#0a0a0a"/><circle cx="11.5" cy="15.4" r="0.55" fill="#e2e8f0"/><circle cx="21.5" cy="15.4" r="0.55" fill="#e2e8f0"/><ellipse cx="16" cy="23" rx="6" ry="4.5" fill="#c98f52"/><ellipse cx="16" cy="21" rx="2.1" ry="1.5" fill="#1a1a1a"/><path d="M12.8,25.5 Q12.3,33 16,35 Q19.7,33 19.2,25.5 Z" fill="#f06292"/><path d="M16,27 L16,33" stroke="#d81b60" stroke-width="0.9" fill="none"/></svg>かぶチワワの分析デッキ（<a href="https://x.com/kabuchiwa" style="color:#60a5fa; text-decoration:none;">@kabuchiwa</a>）</div>
  <nav class="nav">
    <a href="map.html" style="border-color:#94a3b8">デッキの見方</a>
    <a href="calendar.html" style="border-color:#94a3b8">イベント予定</a>
    <a href="yorimae.html" style="border-color:#94a3b8">寄り前</a>
    <a href="cpi.html" style="border-color:#7c3aed">米インフレと雇用</a>
    <a href="fedwatch.html" style="border-color:#7c3aed">FRB利上げ確率</a>
    <a href="totan.html" style="border-color:#7c3aed">日銀利上げ確率</a>
    <a href="kinri.html" class="active" style="border-color:#7c3aed">金利と為替</a>
    <a href="kanryu.html" style="border-color:#7c3aed">還流ウォッチ</a>
    <a href="spriron.html" style="border-color:#7c3aed">SP500理論株価</a>
    <a href="riron.html" style="border-color:#7c3aed">日経理論株価</a>
    <a href="gaikoku.html" style="border-color:#2563eb">海外投資家</a>
    <a href="saitei.html" style="border-color:#2563eb">裁定取引</a>
    <a href="shutai.html" style="border-color:#2563eb">投資主体別</a>
    <a href="shinyou.html" style="border-color:#d97706">信用評価率</a>
    <a href="touraku.html" style="border-color:#d97706">騰落レシオ</a>
    <a href="karauri.html" style="border-color:#d97706">空売り比率</a>
    <a href="vix.html" style="border-color:#d97706">VIX温度計</a>
    <a href="sns.html" style="border-color:#d97706">SNS恐怖温度計</a>
    <a href="flow.html" style="border-color:#059669">資金フロー</a>
    <a href="daikin.html" style="border-color:#059669">売買代金</a>
    <a href="minervini_report_v2.html" style="border-color:#db2777">米国株 (Minervini)</a>
    <a href="jpminervini.html" style="border-color:#db2777">日本株 (Minervini)</a>
    <a href="haitou.html" style="border-color:#db2777">日本株 (配当)</a>
    <a href="tenkan.html" style="border-color:#db2777">並び転換</a>
    <a href="jukyu.html" style="border-color:#db2777">需給×並び</a>
    <a href="netcash.html" style="border-color:#db2777">ネットキャッシュ</a>
    <a href="insider.html" style="border-color:#db2777">インサイダー売買</a>
    <a href="margin.html" style="border-color:#db2777">銘柄チェッカー</a>
    <a href="buffett.html" style="border-color:#db2777">バフェット</a>
    <a href="cramer.html" style="border-color:#db2777">クレイマー</a>
    <a href="kijitsu.html" style="border-color:#db2777">信用期日</a>
    <a href="kijitsu_us.html" style="border-color:#db2777">下落日数(US)</a>
    <a href="fx_corr.html" style="border-color:#db2777">円安/円高相関</a>
    <a href="kazami.html" style="border-color:#db2777">風見表</a>
    <a href="roei.html" style="border-color:#db2777">情報漏洩銘柄検証</a>
    <a href="semi.html" style="border-color:#db2777">半導体ゾンビ</a>
    <a href="kasetsu.html" style="border-color:#94a3b8">仮説検証</a>
  </nav>
  <h1>金利と為替（答え合わせダッシュボード）</h1>
  <p class="subtitle">最終更新: {updated} | 出所: 財務省・Yahoo Finance | 金利=bps変化（1bp=0.01%）、ドル円=%変化</p>
  <div class="legend">
    <span><span class="sw" style="background:rgba(59,130,246,0.6)"></span>理論通り（同方向）</span>
    <span><span class="sw" style="background:rgba(251,191,36,0.55)"></span>逆行だが2Y主導（利上げ/利下げ織り込み型で説明可能）</span>
    <span><span class="sw" style="background:rgba(239,68,68,0.7)"></span>逆行かつ10Y主導（真のアラート）</span>
    <span><span class="sw" style="background:#334155"></span>微動のため判定なし</span>
    <span style="color:#64748b">※判定セルにマウスを乗せると根拠の数値を表示</span>
  </div>
  <div class="table-wrap">
  <table>
    <thead><tr><th>系列</th><th>説明</th><th>今日</th>{period_headers}</tr></thead>
    <tbody>
{rows}
    </tbody>
  </table>
  </div>
{orikomi}
  <p class="note">
    ・<b>理論1</b>: 日米10年金利差が拡大→円安（ドル円上昇）、縮小→円高。ドル円の行は日米10Y差の変化と突き合わせて判定。<br>
    ・<b>理論2</b>: US10Y−US02Y（米イールドカーブ）拡大→米銀行株(KBE)上昇。米カーブの行はKBEと突き合わせ。<br>
    ・<b>理論3</b>: JP10Y−JP02Y（日カーブ）拡大→日本の銀行株(1615 東証銀行ETF)上昇。日カーブの行は1615.Tと突き合わせ。<br>
    ・銀行株の逆行は<b>カーブの潰れ方</b>で質が分かれる: <span style="color:#fbbf24">2Y主導（ベアフラット）</span>=利上げ織り込みで潰れただけ（銀行に悪くない）→黄。<span style="color:#f87171">10Y主導（ブルフラット）</span>=景気不安で潰れているのに銀行株上昇→真の逆行アラート（赤）。<br>
    ・<span style="color:#f87171">赤（逆行）が続く場合</span>は、金利以外の要因（介入観測・リスクオフ・信用不安・決算など）が支配しているサイン。<br>
    ・US02YはCBOT 2年利回り先物(2YY=F)の値。日本国債金利は財務省公表値（前営業日分）。閾値: 金利±{rate_th}bps未満・価格±{px_th}%未満は判定なし。
  </p>
{corr}
{yen_cot}
  <p class="updated">最終更新: {updated}</p>
</body>
</html>
"""


def fmt_chg(v, kind):
    if v is None:
        return "-"
    return f"{v:+.1f}bps" if kind == "rate" else f"{v:+.2f}%"


def dir_style(v, kind):
    """判定なし行の方向色（ごく薄い緑/赤）"""
    if v is None:
        return ""
    th = RATE_TH_BPS if kind == "rate" else PX_TH_PCT
    if abs(v) < th:
        return ""
    c = "34,197,94" if v > 0 else "239,68,68"
    return f' style="background:rgba({c},0.10)"'


def generate_html(df):
    us10 = changes(df, "US10Y", "rate")
    us02 = changes(df, "US02Y", "rate")
    jp10 = changes(df, "JP10Y", "rate")
    jp02 = changes(df, "JP02Y", "rate")
    fx = changes(df, "USDJPY", "px")
    usc = changes(df, "US_CURVE", "rate")
    jpc = changes(df, "JP_CURVE", "rate")
    usjp = changes(df, "USJP10", "rate")
    kbe = changes(df, "KBE", "px")
    jpb = changes(df, "JPBANK", "px")

    rows_html = []
    ncols = len(COLS) + 3  # 系列 + 説明 + 今日

    def group_row(title):
        rows_html.append(f'      <tr class="ghead"><td colspan="{ncols}">{title}</td></tr>')

    def plain_row(name, desc, ch, kind, fmt_now, legs_ch=None):
        """legs_ch: (長い側ch, 短い側ch, 長い側名, 短い側名) スプレッド行の内訳ツールチップ用"""
        tds = [f'<td>{name}</td><td class="desc">{desc}</td><td class="now">{fmt_now}</td>']
        for c in COLS:
            v = ch.get(c)
            attr = dir_style(v, kind)
            if legs_ch and v is not None:
                a, b = legs_ch[0].get(c), legs_ch[1].get(c)
                if a is not None and b is not None:
                    lead = f"{legs_ch[3]}主導" if abs(b) > abs(a) else f"{legs_ch[2]}主導"
                    attr += f' title="内訳 {legs_ch[2]}{a:+.1f} / {legs_ch[3]}{b:+.1f}bps → {lead}"'
            tds.append(f"<td{attr}>{fmt_chg(v, kind)}</td>")
        rows_html.append("      <tr>" + "".join(tds) + "</tr>")

    def answer_row(name, desc, ch, fmt_now, drv_ch, drv_name, legs_ch=None, soften=False):
        """答え合わせ行: 自身(価格%)を理論の起点(金利差bps)と突き合わせて青赤判定"""
        tds = [f'<td>{name}</td><td class="desc">{desc}</td><td class="now">{fmt_now}</td>']
        for c in COLS:
            v = ch.get(c)
            legs = None
            if legs_ch:
                legs = (legs_ch[0].get(c), legs_ch[1].get(c), legs_ch[2], legs_ch[3])
            cls, tip = judge(drv_ch.get(c), v, drv_name, name, legs=legs, soften=soften)
            attr = f' class="{cls}"' if cls else ""
            attr += f' title="{tip}"' if tip else ""
            tds.append(f"<td{attr}>{fmt_chg(v, 'px')}</td>")
        rows_html.append("      <tr>" + "".join(tds) + "</tr>")

    group_row("【金利】")
    plain_row("US10Y", "米10年金利", us10, "rate", f'{us10["今日"]:.3f}%')
    plain_row("US02Y", "米2年金利", us02, "rate", f'{us02["今日"]:.3f}%')
    plain_row("JP10Y", "日10年金利", jp10, "rate", f'{jp10["今日"]:.3f}%')
    plain_row("JP02Y", "日2年金利", jp02, "rate", f'{jp02["今日"]:.3f}%')
    plain_row("日米10Y差", "US10Y − JP10Y", usjp, "rate", f'{usjp["今日"] * 100:+.1f}bps',
              legs_ch=(us10, jp10, "US10Y", "JP10Y"))
    plain_row("US10Y-US02Y", "米イールドカーブ", usc, "rate", f'{usc["今日"] * 100:+.1f}bps',
              legs_ch=(us10, us02, "10Y", "2Y"))
    plain_row("JP10Y-JP02Y", "日イールドカーブ", jpc, "rate", f'{jpc["今日"] * 100:+.1f}bps',
              legs_ch=(jp10, jp02, "10Y", "2Y"))
    group_row("【答え合わせ】")
    answer_row("ドル円", "理論1: 日米10Y差と同方向なら青", fx, f'{fx["今日"]:.2f}円',
               usjp, "日米10Y差")
    answer_row("米銀行株(KBE)", "理論2: US10Y-US02Yと同方向なら青", kbe, f'{kbe["今日"]:.2f}$',
               usc, "米カーブ", legs_ch=(us10, us02, "10Y", "2Y"), soften=True)
    answer_row("日本銀行株(1615)", "理論3: JP10Y-JP02Yと同方向なら青", jpb, f'{jpb["今日"]:.0f}円',
               jpc, "日カーブ", legs_ch=(jp10, jp02, "10Y", "2Y"), soften=True)

    period_headers = "".join(f"<th>{c}</th>" for c in COLS)
    ori = orikomi_comment()
    ori_html = f'  <div class="orikomi">{ori}</div>' if ori else ""

    html = HTML_TEMPLATE.format(
        updated_date=datetime.date.today().isoformat(),
        updated=datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
        period_headers=period_headers,
        rows="\n".join(rows_html),
        orikomi=ori_html,
        corr=build_corr_html(df),
        yen_cot=build_yen_cot_html(),
        rate_th=f"{RATE_TH_BPS:.0f}",
        px_th=f"{PX_TH_PCT:.1f}",
    )
    path = os.path.join(SCRIPT_DIR, REPORT_HTML)
    with open(path, "w", encoding="utf-8") as f:
        f.write(html)
    log(f"HTML出力: {path}")

    # コンソールにも要約表示
    log(f"  US10Y {us10['今日']:.3f}% / JP10Y {jp10['今日']:.3f}% / "
        f"日米差 {usjp['今日'] * 100:.0f}bps / ドル円 {fx['今日']:.2f}円")


# -----------------------------------------
# GitHub Pages 自動 push
# -----------------------------------------
def push_to_github():
    from git_lock_helper import wait_for_git_lock
    wait_for_git_lock(SCRIPT_DIR)  # 他スクリプトとのgit競合・放置ロック対策
    log("GitHub Pages に公開中...")
    today = datetime.date.today().isoformat()
    subprocess.run(["git", "-C", SCRIPT_DIR, "add", REPORT_HTML,
                    "kinri_screen.py", "kinri_run.bat"], check=True)
    result = subprocess.run(
        ["git", "-C", SCRIPT_DIR, "commit", "-m", "update kinri report " + today],
        capture_output=True,
    )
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
            log("  Done: https://ichikon77.github.io/minervini/kinri.html")
            return
        except subprocess.CalledProcessError as e:
            log(f"  push failed (attempt {attempt}/5): {e}")
            time.sleep(10)
    log("  push failed finally")


# -----------------------------------------
# main
# -----------------------------------------
def main():
    log("金利と為替 チェック開始")

    try:
        df = build_frame()
    except Exception as e:
        log(f"エラー: データの取得に失敗しました: {e}")
        sys.exit(1)

    log(f"マージ後: {len(df)}日分（最新 {df.index[-1].date()}）")

    generate_html(df)

    if "--nopush" in sys.argv:
        log("--nopush 指定のため git push はスキップ")
    else:
        push_to_github()

    log("完了")


if __name__ == "__main__":
    main()
