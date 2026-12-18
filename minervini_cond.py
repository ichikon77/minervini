# -*- coding: utf-8 -*-
"""
Minervini デッキ「買い条件チェック」— 6条件の判定（minervini_screen_v2.py から呼ぶ）

  ① 目印の高値（Pivot）を終値で抜ける
  ② 抜けた日の出来高が、その前50日平均の 1.5 倍以上
  ③ 押しを2回以上くり返し、そのたびに値幅が縮む
  ④ 押しのあいだ出来高が減る
  ⑤ 今の値が目印の上 5% 以内
  ⑥ 相場全体（S&P500）が上向き＝50日線と200日線の上

印: ○（達成日つき）／△（もうすぐ・一部だけ）／×／−（①が未達のため判定前）
並び: ○の数 → △の数 → RS の順

・判定は「その日までのデータだけ」で決まる純粋な関数にしてある（evaluate）。
  過去の日付で同じ関数を回せば、そのまま検証に使える（デッキと検証でロジックをずらさないため）。
・検証結果（2026-12-19、outputs\yend\bt.py・bt_an.py）: 6条件がそろっても、その後の成績はデッキ掲載銘柄全体と変わらなかった。
  チェック表であって売買の合図ではない（表の下の注記に数字を書いてある）。

2026-12-19 作成。
"""
import json
import datetime as _dt

import numpy as np
import pandas as pd

VOL_MULT = 1.5        # ② 出来高の基準（倍）
VOL_NEAR = 1.2        # ② △にする下限
BUY_ZONE = 0.05       # ⑤ 目印の上 5% まで
BUY_ZONE_NEAR = 0.08  # ⑤ △にする上限
PIVOT_NEAR = 0.03     # ① 目印の下 3% 以内は△
VOL_AVG_DAYS = 50

COND_KEYS = ["c1", "c2", "c3", "c4", "c5", "c6"]
COND_HEAD = ["①目印の高値を抜ける", "②出来高が1.5倍以上", "③押し2回以上で縮む",
             "④押しで出来高が減る", "⑤目印の上5%以内", "⑥相場全体が上向き"]


def _md(ts):
    try:
        t = pd.Timestamp(ts)
        return f"{t.month}/{t.day}"
    except Exception:
        return ""


def is_witching(ts):
    """米国の清算日（3・6・9・12月の第3金曜）。引けに機械的な売買が集まり、出来高がふくらむ"""
    t = pd.Timestamp(ts)
    return t.month in (3, 6, 9, 12) and t.weekday() == 4 and 15 <= t.day <= 21


def market_state(spx_close):
    """⑥ S&P500 の終値系列（古い順）→ 印。50日線と200日線の両方の上なら○、片方だけなら△"""
    try:
        c = pd.Series(spx_close).dropna()
        if len(c) < 200:
            return {"mark": "-", "date": "", "note": "S&P500 のデータ不足"}
        m50, m200 = c.rolling(50).mean(), c.rolling(200).mean()
        above = (c > m50) & (c > m200)
        a50, a200 = bool(c.iloc[-1] > m50.iloc[-1]), bool(c.iloc[-1] > m200.iloc[-1])
        note = f"S&P500 {c.iloc[-1]:,.0f}／50日線 {m50.iloc[-1]:,.0f}・200日線 {m200.iloc[-1]:,.0f}"
        if a50 and a200:
            i = len(c) - 1
            while i - 1 >= 0 and bool(above.iloc[i - 1]):
                i -= 1
            return {"mark": "o", "date": _md(c.index[i]), "note": note}
        if a50 or a200:
            return {"mark": "t", "date": "", "note": note + "（片方だけ上）"}
        return {"mark": "x", "date": "", "note": note + "（両方の下）"}
    except Exception as e:
        return {"mark": "-", "date": "", "note": "S&P500 判定不可: " + str(e)}


def evaluate(df, vcp, mkt):
    """1銘柄の6条件。df はその日までの日足（Close/High/Volume）、vcp は detect_vcp の戻り、mkt は market_state の戻り"""
    out = {k: {"mark": "-", "date": "", "note": ""} for k in COND_KEYS}
    out["c6"] = dict(mkt) if mkt else {"mark": "-", "date": "", "note": ""}
    piv = vcp.get("pivot_price")
    res = {"cond": out, "pivot": piv, "ext_pct": None, "bo_date": "", "bo_vol_ratio": None}
    if not piv or not vcp.get("vcp_pattern"):
        _count(res)
        return res

    close = df["Close"].values.astype(float)
    high = (df["High"] if "High" in df.columns else df["Close"]).values.astype(float)
    vol = df["Volume"].values.astype(float)
    idx = df.index
    n = len(close)
    c_now = close[-1]
    ext = c_now / piv - 1
    res["ext_pct"] = round(ext * 100, 1)
    trough = vcp.get("last_trough_iso") or ""
    forming = bool(vcp.get("last_contraction_forming"))
    tr_md = _md(trough) if trough else ""

    # ① 目印の高値を終値で抜ける（最後の押しの底より後で、終値が目印の上にい続けている最初の日が達成日）
    bo = None
    if c_now > piv:
        i = n - 1
        while i - 1 >= 0 and close[i - 1] > piv and (not trough or str(idx[i - 1])[:10] > trough):
            i -= 1
        bo = i
        res["bo_date"] = str(idx[bo])[:10]
        out["c1"] = {"mark": "o", "date": _md(idx[bo]), "note": f"終値 {c_now:,.2f} > 目印 {piv:,.2f}"}
    elif high[-1] > piv:
        out["c1"] = {"mark": "t", "date": "", "note": "場中に超えたが終値は下"}
    elif ext >= -PIVOT_NEAR:
        out["c1"] = {"mark": "t", "date": "", "note": f"あと {abs(ext) * 100:.1f}%"}
    else:
        out["c1"] = {"mark": "x", "date": "", "note": f"あと {abs(ext) * 100:.1f}%"}

    # ② 抜けた日の出来高（その前50日平均比）
    if bo is not None and bo >= 10:
        base = vol[max(0, bo - VOL_AVG_DAYS):bo]
        ratio = vol[bo] / base.mean() if base.mean() > 0 else np.nan
        res["bo_vol_ratio"] = round(float(ratio), 2) if np.isfinite(ratio) else None
        w = "※清算日" if is_witching(idx[bo]) else ""
        if np.isfinite(ratio) and ratio >= VOL_MULT:
            out["c2"] = {"mark": "o", "date": _md(idx[bo]), "note": f"{ratio:.1f}倍{w}"}
        elif np.isfinite(ratio) and ratio >= VOL_NEAR:
            out["c2"] = {"mark": "t", "date": "", "note": f"{ratio:.1f}倍{w}"}
        else:
            out["c2"] = {"mark": "x", "date": "", "note": (f"{ratio:.1f}倍" if np.isfinite(ratio) else "") + w}

    # ③ 押しを2回以上、値幅が縮む（detect_vcp は「縮小が続いている押し」だけを数えるので、T2 以上＝縮小中）
    try:
        stage = int(str(vcp.get("vcp_stage", "T0"))[1:])
    except Exception:
        stage = 0
    cont = vcp.get("vcp_contractions", "")
    if stage >= 2 and not forming:
        out["c3"] = {"mark": "o", "date": tr_md, "note": cont}
    elif stage >= 2:
        out["c3"] = {"mark": "t", "date": "", "note": cont + "（最後の押しが進行中）"}
    else:
        out["c3"] = {"mark": "x", "date": "", "note": (cont + "の1回だけ") if cont else ""}

    # ④ 押しのあいだ出来高が減る（detect_vcp の Vol Cont）
    if vcp.get("vol_contraction") and not forming:
        out["c4"] = {"mark": "o", "date": tr_md, "note": ""}
    elif vcp.get("vol_contraction"):
        out["c4"] = {"mark": "t", "date": "", "note": "最後の押しが進行中"}
    else:
        out["c4"] = {"mark": "x", "date": "", "note": ""}

    # ⑤ 今の値が目印の上 5% 以内（①が未達なら判定前）
    if bo is not None:
        if ext <= BUY_ZONE:
            out["c5"] = {"mark": "o", "date": _md(idx[bo]), "note": f"+{ext * 100:.1f}%"}
        elif ext <= BUY_ZONE_NEAR:
            out["c5"] = {"mark": "t", "date": "", "note": f"+{ext * 100:.1f}%"}
        else:
            out["c5"] = {"mark": "x", "date": "", "note": f"+{ext * 100:.1f}%（行き過ぎ）"}

    _count(res)
    return res


def _count(res):
    marks = [res["cond"][k]["mark"] for k in COND_KEYS]
    res["n_ok"] = marks.count("o")
    res["n_near"] = marks.count("t")


def rank(results):
    """○の数 → △の数 → RS の順"""
    return sorted([r for r in results if r.get("buy_cond")],
                  key=lambda r: (-r["buy_cond"]["n_ok"], -r["buy_cond"]["n_near"], -r.get("rs_rating", 0)))


# ---------------- 表示 ----------------
_STYLE = {"o": ("○", "#4ade80", "rgba(34,197,94,0.14)"), "t": ("△", "#fbbf24", "rgba(245,158,11,0.14)"),
          "x": ("×", "#64748b", "transparent"), "-": ("−", "#475569", "transparent")}


def _cell(c):
    sym, col, bg = _STYLE.get(c["mark"], _STYLE["-"])
    main = sym + ((" " + c["date"]) if c.get("date") else "")
    sub = f'<span style="display:block;font-size:0.68rem;color:#94a3b8;font-weight:400">{c["note"]}</span>' if c.get("note") else ""
    return f'<td style="text-align:center;color:{col};background:{bg};font-weight:700;white-space:nowrap">{main}{sub}</td>'


# ---------------- 検証（毎日つぎ足して計算し直す） ----------------
# minervini_cond_hist.csv.gz = デッキに載っていた銘柄×日の判定と、その後の騰落（1行=1銘柄1日）。
#   t,d,marks(①〜⑥の印6文字),n_ok,r20,r60(翌日寄り→20/60営業日後の終値),mn20(20営業日以内の安値),x20,x60(同日の全銘柄中央値との差)
#   2017-03-01〜2026-12-17 分は過去検証（drafts\minervini_cond_bt\ のスクリプト、S&P500 現構成銘柄）で作った種。
#   以後は毎日の実行で当日分を足し、騰落がまだ出ていない行を手元の価格（約1年分）で埋める。大きいので git には上げない。
HIST_NAME = "minervini_cond_hist.csv.gz"
HZ = (20, 60)
STOP_TH = -0.08


def update_history(results, all_data, data_date, path):
    """当日分を足し、未確定の騰落を埋めて保存。返り値 = 履歴 DataFrame（無ければ None）"""
    import os
    if not os.path.exists(path):
        return None
    H = pd.read_csv(path, dtype={"t": str, "d": str, "marks": str})
    if data_date:
        today = pd.DataFrame([{"t": r["ticker"], "d": data_date,
                               "marks": "".join(r["buy_cond"]["cond"][k]["mark"] for k in COND_KEYS),
                               "n_ok": r["buy_cond"]["n_ok"]} for r in results if r.get("buy_cond")])
        if len(today):
            H = pd.concat([H[H.d != data_date], today], ignore_index=True)   # 同じ日の再実行は置き換え
    # 未確定の行を埋める（手元の価格の範囲だけ）
    try:
        C = pd.DataFrame({t: df["Close"] for t, df in all_data.items()})
        O = pd.DataFrame({t: df["Open"] for t, df in all_data.items()})
        L = pd.DataFrame({t: df["Low"] for t, df in all_data.items()})
        for X in (C, O, L):
            X.index = pd.to_datetime(X.index).tz_localize(None)
        E = O.shift(-1)                                        # 翌日の寄り付き
        R = {h: C.shift(-h) / E - 1 for h in HZ}
        UM = {h: R[h].median(axis=1) for h in HZ}              # 同じ日の全銘柄の真ん中
        MN = L[::-1].rolling(20, min_periods=20).min()[::-1].shift(-1) / E - 1   # 翌日から20営業日の安値
        first = C.index[0].strftime("%Y-%m-%d")
        pend = H.index[(H.d >= first) & (H.r60.isna())]
        for i in pend:
            t, d = H.at[i, "t"], pd.Timestamp(H.at[i, "d"])
            if t not in C.columns or d not in C.index:
                continue
            for h in HZ:
                v = R[h].at[d, t]
                if np.isfinite(v):
                    H.at[i, f"r{h}"] = round(float(v), 4)
                    H.at[i, f"x{h}"] = round(float(v - UM[h].at[d]), 4)
            m = MN.at[d, t]
            if np.isfinite(m) and np.isfinite(H.at[i, "r20"]):
                H.at[i, "mn20"] = round(float(m), 4)
    except Exception as e:
        print("  検証の騰落を埋められません: " + str(e))
    H = H.sort_values(["d", "t"]).reset_index(drop=True)
    H.to_csv(path, index=False, compression="gzip")
    return H


def _stat(x):
    a = x[x.r20.notna()]
    b = x[x.r60.notna()]
    if len(a) < 30:
        return None
    return {"n": len(a), "w20": (a.r20 > 0).mean() * 100, "b20": (a.x20 > 0).mean() * 100,
            "w60": (b.r60 > 0).mean() * 100 if len(b) >= 30 else float("nan"),
            "b60": (b.x60 > 0).mean() * 100 if len(b) >= 30 else float("nan"),
            "s8": (a.mn20 <= STOP_TH).mean() * 100}


def stats_html(H):
    """表の上に出す検証ブロック（毎日、履歴の全期間で計算し直す）"""
    if H is None or not len(H):
        return ""
    H = H.sort_values(["t", "d"]).copy()
    dts = pd.to_datetime(H.d)
    prev_ok = H.groupby("t")["n_ok"].shift(1)
    gap = (dts - dts.groupby(H.t).shift(1)).dt.days
    new6 = (H.n_ok == 6) & ((prev_ok != 6) | (gap > 7))
    done = H[H.r20.notna()]
    if not len(done):
        return ""

    def row(label, x, dim=False, base=None):
        s = _stat(x)
        st = ' style="color:#94a3b8"' if dim else ""
        if not s:
            return f'<tr><td{st}>{label}</td><td style="text-align:right">{int(x.r20.notna().sum()):,}</td>' + '<td style="text-align:center;color:#64748b">件数不足</td>' * 5 + '</tr>'

        def c(k, lower_better=False):
            v = s[k]
            if not np.isfinite(v):
                return '<td style="text-align:right">-</td>'
            col = "#e2e8f0"
            if base and np.isfinite(base[k]) and abs(v - base[k]) >= 5:
                good = (v < base[k]) if lower_better else (v > base[k])
                col = "#4ade80" if good else "#f87171"
            return f'<td style="text-align:right;color:{col};font-weight:700">{v:.0f}%</td>'
        return (f'<tr><td{st}>{label}</td><td style="text-align:right">{s["n"]:,}</td>'
                + c("w20") + c("b20") + c("w60") + c("b60") + c("s8", True) + '</tr>')

    base = _stat(H)
    head = ('<thead><tr><th>買った日</th><th>件数</th><th>20営業日後<br>勝率</th><th>20営業日後<br>全銘柄超え</th>'
            '<th>60営業日後<br>勝率</th><th>60営業日後<br>全銘柄超え</th><th>20営業日以内に<br>−8%以下</th></tr></thead>')
    t1 = (row("新しく6つ全部○になった日", H[new6], base=base) + row("6つ全部○だった日（延べ）", H[H.n_ok == 6], base=base)
          + row("○が5個だった日（延べ）", H[H.n_ok == 5], base=base)
          + row("（対照）この表に載っていた全部の日", H, dim=True))
    t2 = ""
    for i, hname in enumerate(COND_HEAD):
        m = H.marks.str[i]
        t2 += row(hname + " が○の日", H[m == "o"], base=base) + row("　" + hname[0] + " が×の日", H[m == "x"], dim=True, base=base)
    period = f'{done.d.min()}〜{done.d.max()}'
    # 冒頭の1行は数字だけを並べる（解釈の文を固定で書くと、数字が変わったときに事実とずれる）
    s6, m6 = _stat(H[new6]), H.marks.str[5]
    so, sx = _stat(H[m6 == "o"]), _stat(H[m6 == "x"])
    lead = ""
    if s6 and base:
        lead += (f'新しく6つ全部○になった日の20営業日後は 勝率 {s6["w20"]:.0f}%・全銘柄超え {s6["b20"]:.0f}%'
                 f'（この表の全部の日は {base["w20"]:.0f}%・{base["b20"]:.0f}%）。')
    if so and sx:
        lead += f'20営業日以内に −8% 以下になった割合は、⑥相場全体が○の時期 {so["s8"]:.0f}%・×の時期 {sx["s8"]:.0f}%。'
    return f"""
  <div style="border:1px solid #f59e0b;border-radius:8px;padding:12px 16px;margin:10px 0 14px;background:rgba(245,158,11,0.06);max-width:1100px">
    <div style="font-weight:700;color:#fbbf24;margin-bottom:6px">検証中 — 条件がそろった銘柄は、そのあと上がったか（毎日、全期間で計算し直す）</div>
    <div style="font-size:0.8rem;color:#cbd5e1;line-height:1.7;margin-bottom:8px">
      {lead}<br>
      対象 {period}・{done.t.nunique()} 銘柄。買いは条件が出た翌日の寄り付き、売りは20／60営業日後の終値。「全銘柄超え」は同じ日の対象全銘柄の真ん中を上回った割合。対照より5ポイント以上良い数字は緑、悪い数字は赤。
    </div>
    <table style="margin-bottom:10px">{head}<tbody>{t1}</tbody></table>
    <div style="font-size:0.8rem;color:#cbd5e1;margin:4px 0">条件ごと — どの条件が効いているか（その条件が○の日と×の日を、延べで比べる）</div>
    <table>{head}<tbody>{t2}</tbody></table>
    <div style="font-size:0.72rem;color:#94a3b8;margin-top:6px">2026-12-17 までは過去にさかのぼって計算した分（S&amp;P500 の今の構成銘柄）、以後は毎日の掲載分を足している。押しや目印の高値は機械的に決めたもので、業績などの条件は入っていない。</div>
  </div>"""


def table_html(results, data_date="", stats=""):
    rows = rank(results)
    if not rows:
        return ""
    mk = rows[0]["buy_cond"]["cond"]["c6"]
    n_all = sum(1 for r in rows if r["buy_cond"]["n_ok"] == 6)
    head = "".join(f'<th style="text-align:center">{h}</th>' for h in COND_HEAD)
    body = ""
    for r in rows:
        b = r["buy_cond"]
        full = b["n_ok"] == 6
        ncol = "#4ade80" if b["n_ok"] >= 5 else ("#fbbf24" if b["n_ok"] >= 3 else "#94a3b8")
        piv = ("$" + "{:,.2f}".format(b["pivot"])) if b.get("pivot") else "-"
        ext = ("{:+.1f}%".format(b["ext_pct"])) if b.get("ext_pct") is not None else "-"
        body += ('<tr' + (' style="outline:2px solid #22c55e"' if full else '') + '>'
                 + f'<td style="font-weight:700;color:#60a5fa">{r["ticker"]}</td>'
                 + f'<td style="color:#cbd5e1;max-width:170px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{r.get("name", "")}</td>'
                 + f'<td style="text-align:center;font-weight:800;color:{ncol}">{b["n_ok"]}'
                 + (f'<span style="font-size:0.7rem;color:#fbbf24;font-weight:400"> +△{b["n_near"]}</span>' if b["n_near"] else '') + '</td>'
                 + "".join(_cell(b["cond"][k]) for k in COND_KEYS)
                 + f'<td style="text-align:right">${r.get("price", 0):,.2f}</td>'
                 + f'<td style="text-align:right;color:#cbd5e1">{piv}</td>'
                 + f'<td style="text-align:right;color:#cbd5e1">{ext}</td>'
                 + f'<td style="text-align:right;color:#94a3b8">{r.get("rs_rating", "")}</td></tr>')
    sym = _STYLE.get(mk["mark"], _STYLE["-"])[0]
    return f"""
  <h2 style="font-size:1.15rem;color:#f8fafc;margin:34px 0 4px">買い条件チェック（6条件）<span style="font-size:0.75rem;color:#fbbf24;border:1px solid #f59e0b;border-radius:10px;padding:1px 8px;margin-left:8px;vertical-align:2px">検証中</span></h2>
  <p style="font-size:0.85rem;color:#94a3b8;margin-bottom:10px">上の表の {len(rows)} 銘柄を、○の数が多い順に並べたもの{("（" + data_date + " の終値）") if data_date else ""}。6つ全部○は {n_all} 銘柄。⑥相場全体は {sym}（{mk.get("note", "")}）</p>
  {stats}
  <div class="table-wrap" style="max-height:none">
  <table>
    <thead><tr><th>Ticker</th><th>銘柄名</th><th style="text-align:center">○の数</th>{head}<th>終値</th><th>目印（Pivot）</th><th>目印から</th><th>RS</th></tr></thead>
    <tbody>{body}</tbody>
  </table>
  </div>
  <div class="cond-legend">
    ○＝達成（右の日付は達成日）／△＝もうすぐ・一部だけ／×＝未達／−＝①が未達なので判定前。<br>
    ① 終値が目印（最後の押しが始まった高値）を上回る。△＝目印の下 {PIVOT_NEAR * 100:.0f}% 以内、または場中だけ超えた<br>
    ② 目印を抜けた日の出来高 ÷ その前{VOL_AVG_DAYS}日の平均が {VOL_MULT} 倍以上。△＝{VOL_NEAR}〜{VOL_MULT} 倍。「※清算日」は米国の先物・オプション清算日（引けに機械的な売買が集まる日）<br>
    ③ 値幅が縮みながら続いている押しが2回以上。△＝最後の押しがまだ進行中　④ 押しの期間の出来高が減っている（上の表の Vol Cont）<br>
    ⑤ 終値が目印の上 {BUY_ZONE * 100:.0f}% 以内。△＝{BUY_ZONE * 100:.0f}〜{BUY_ZONE_NEAR * 100:.0f}%　⑥ S&amp;P500 が50日線と200日線の両方の上。△＝片方だけ<br>
    条件に当てはまるかを並べたチェック表で、売買を勧めるものではない。その後の成績は、表の上の「検証中」の枠で毎日計算し直している。
  </div>"""


def save_json(results, path, data_date=""):
    rows = rank(results)
    out = {"date": data_date, "generated": _dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "rows": [
        {"ticker": r["ticker"], "name": r.get("name", ""), "rs": r.get("rs_rating"), "price": r.get("price"),
         "pivot": r["buy_cond"].get("pivot"), "ext_pct": r["buy_cond"].get("ext_pct"),
         "n_ok": r["buy_cond"]["n_ok"], "n_near": r["buy_cond"]["n_near"], "cond": r["buy_cond"]["cond"]}
        for r in rows]}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
