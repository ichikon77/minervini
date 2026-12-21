# -*- coding: utf-8 -*-
"""
稼働状況のまとめ（status_screen.py → status.json）

このフォルダの *_log.txt は GitHub に上げていない（.gitignore の *.txt）。
自宅PC以外からは「どのスクリプトが最後にいつ成功したか」「何で失敗したか」が見えないので、
各ログの末尾だけを読んで、稼働の情報だけを status.json にまとめて push する。

  - 読むのは各ログの末尾 TAIL_BYTES バイトだけ
  - 数えるのは直近 WINDOW_HOURS 時間ぶん（時刻つきの行。時刻の無いログは最後の実行ぶん）
  - 公開リポジトリに載るので、出すのは 時刻・件数・エラーの行（パスは伏せる）だけ
  - 投稿文・銘柄・本人の情報は出さない（エラーに当たる行しか拾わない）

実行: status_run.bat（kanryu_run.bat・fx_corr_run.bat・push_changes.bat に相乗り）
  python status_screen.py            … status.json を作って push
  python status_screen.py --nopush   … 作るだけ（nightly の push_changes.bat はこちら）
検証用: 環境変数 STATUS_DIR（ログのあるフォルダ）・STATUS_OUT（出力先）。指定時は push しない
"""
import datetime
import glob
import json
import os
import re
import subprocess
import sys
import time

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.environ.get("STATUS_DIR") or SCRIPT_DIR
OUT_JSON = os.environ.get("STATUS_OUT") or os.path.join(SCRIPT_DIR, "status.json")

TAIL_BYTES = 600_000     # 各ログの末尾から読む量
WINDOW_HOURS = 26        # この時間ぶんの行を「直近」として数える
QUIET_HOURS = 80         # これ以上更新が無ければ quiet（週末をまたぐ平日専用ログは 74 時間まで空く）
IDLE_DAYS = 14           # これ以上更新が無ければ idle（使っていないログ）
MAX_ERR_LINES = 5
MAX_LINE_LEN = 220
SELF_LOG = "status_log.txt"

TS_RE = re.compile(r"^\s*\[(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2})\]")
DONE_RE = re.compile(r"Done: https?://|公開完了|main -> main")
POST_RE = re.compile(r"投稿完了: (https://x\.com/\S+)")
# 時刻の無いログの「実行の先頭」: log_v2 などの [1/5]、push_log の commit 行／変更なしの行
STEP_RE = re.compile(r"^\s*\[1/\d+\]|^\[main [0-9a-f]+\] |^On branch ")

# (キー, 正規表現, 重さ)  重さ: 2=error 1=warn 0=数えるだけ
PATTERNS = [
    ("push_failed", re.compile(r"push failed finally"), 2),
    ("auth", re.compile(r"wincredman|could not read Username"), 2),
    ("traceback", re.compile(r"^Traceback \(most recent call last\)"), 2),
    ("lock", re.compile(r"index\.lock|commit failed"), 1),
    ("fetch", re.compile(r"取得失敗|取得に失敗|エラー[:：]|\bERROR\b"), 1),
    ("push_retry", re.compile(r"push failed \(attempt"), 0),
]

PATH_RES = [
    (re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/ '\"]+[\\/]+Documents[\\/]+minervini[\\/]*"), ""),
    (re.compile(r"[A-Za-z]:[\\/]+Users[\\/]+[^\\/ '\"]+"), "~"),
]


def log(msg):
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def read_tail(path):
    """末尾 TAIL_BYTES を文字列で返す。UTF-16（saitei/totan の古い行）も読む"""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        if size > TAIL_BYTES:
            start = size - TAIL_BYTES
            start -= start % 2            # UTF-16 の2バイト境界に合わせる
            f.seek(start)
        raw = f.read()
    if raw and raw.count(b"\x00") > len(raw) * 0.2:
        text = raw.decode("utf-16-le", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")
    lines = text.replace("\r", "").split("\n")
    if size > TAIL_BYTES and lines:
        lines = lines[1:]                 # 途中から始まった1行目は捨てる
    return lines


def clean(line):
    s = line.strip()
    for rx, rep in PATH_RES:
        s = rx.sub(rep, s)
    return s[:MAX_LINE_LEN]


def analyze(path, now):
    name = os.path.basename(path)
    mtime = datetime.datetime.fromtimestamp(os.path.getmtime(path))
    age_h = (now - mtime).total_seconds() / 3600
    rec = {"log": name, "updated": mtime.strftime("%Y-%m-%d %H:%M"), "age_hours": round(age_h, 1)}
    if age_h > IDLE_DAYS * 24:
        rec["state"] = "idle"
        return rec

    lines = read_tail(path)
    # 各行に「その行の時刻」を付ける（時刻の無い行は直前の時刻を引き継ぐ）
    stamped, cur, has_ts = [], None, False
    for ln in lines:
        m = TS_RE.match(ln)
        if m:
            try:
                cur = datetime.datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M:%S")
                has_ts = True
            except ValueError:
                pass
        stamped.append((cur, ln))

    last_done = last_post = last_ts = None
    for ts, ln in stamped:
        if ts:
            last_ts = ts
        if DONE_RE.search(ln):
            last_done = ts or last_done
        m = POST_RE.search(ln)
        if m:
            last_post = (ts, m.group(1))

    if has_ts:
        since = now - datetime.timedelta(hours=WINDOW_HOURS)
        window = [ln for ts, ln in stamped if ts and ts >= since]
    else:
        # 時刻の無いログ: 最後の実行ぶん（[1/5] の行から）。目印が無ければ末尾60行
        idx = max((i for i, (_, ln) in enumerate(stamped) if STEP_RE.match(ln)), default=None)
        window = [ln for _, ln in (stamped[idx:] if idx is not None else stamped[-60:])]
        if age_h > WINDOW_HOURS:
            window = []

    counts, errs, level = {}, [], 0
    for i, ln in enumerate(window):
        for key, rx, weight in PATTERNS:
            if not rx.search(ln):
                continue
            counts[key] = counts.get(key, 0) + 1
            level = max(level, weight)
            if weight > 0:
                errs.append(clean(ln))
            if key == "traceback":
                # 例外の本文＝Traceback のあと最初に出てくる、字下げも時刻も無い行
                for nxt in window[i + 1:i + 60]:
                    if nxt and not nxt[0].isspace() and not TS_RE.match(nxt) and not nxt.startswith("Traceback"):
                        errs.append(clean(nxt))
                        break
            break

    done_in_window = any(DONE_RE.search(ln) for ln in window)
    rec["last_line_time"] = last_ts.strftime("%Y-%m-%d %H:%M:%S") if last_ts else None
    rec["last_done"] = last_done.strftime("%Y-%m-%d %H:%M:%S") if last_done else None
    if not has_ts and done_in_window:
        rec["last_done"] = rec["updated"] + "（ログ更新時刻）"
    if last_post:
        rec["last_post"] = {"time": last_post[0].strftime("%Y-%m-%d %H:%M:%S") if last_post[0] else None,
                            "url": last_post[1]}
    rec["window_lines"] = len(window)
    rec["done_in_window"] = done_in_window
    if counts:
        rec["counts"] = counts
    if errs:
        rec["errors"] = errs[-MAX_ERR_LINES:]

    if level == 2:
        rec["state"] = "error"
    elif level == 1:
        rec["state"] = "warn"
    elif age_h > QUIET_HOURS:
        rec["state"] = "quiet"
    else:
        rec["state"] = "ok"
    return rec


def build():
    now = datetime.datetime.now()
    paths = sorted(p for p in glob.glob(os.path.join(LOG_DIR, "*log*.txt"))
                   if os.path.basename(p) != SELF_LOG)
    recs = []
    for p in paths:
        try:
            recs.append(analyze(p, now))
        except Exception as e:      # 1本読めなくても全体は出す
            recs.append({"log": os.path.basename(p), "state": "error",
                         "errors": [clean(f"status_screen が読めなかった: {type(e).__name__}: {e}")]})
    order = {"error": 0, "warn": 1, "quiet": 2, "ok": 3, "idle": 4}
    recs.sort(key=lambda r: (order.get(r.get("state"), 9), r["log"]))
    summary = {s: sum(1 for r in recs if r.get("state") == s) for s in order}
    summary["updated_within_26h"] = sum(1 for r in recs if r.get("age_hours", 1e9) <= WINDOW_HOURS)
    return {
        "generated": now.strftime("%Y-%m-%d %H:%M:%S"),
        "note": ("自宅PCの各ログの末尾から作った稼働状況。state: error=push最終失敗・認証・異常終了 / "
                 f"warn=ロック・取得失敗 / quiet={QUIET_HOURS}時間以上更新なし / ok / idle={IDLE_DAYS}日以上更新なし。"
                 f"counts と errors は直近{WINDOW_HOURS}時間ぶん（時刻の無いログは最後の実行ぶん）。"
                 "updated_within_26h が極端に少ない日は、PCが止まっていた疑い。"),
        "summary": summary,
        "attention": [r["log"] for r in recs if r.get("state") in ("error", "warn")],
        "logs": recs,
    }


def push_to_github():
    from git_lock_helper import wait_for_git_lock
    wait_for_git_lock(SCRIPT_DIR)
    log("GitHub に公開中...")
    today = datetime.date.today().isoformat()
    subprocess.run(["git", "-C", SCRIPT_DIR, "add", "status.json", "status_screen.py", "status_run.bat"], check=True)
    result = subprocess.run(["git", "-C", SCRIPT_DIR, "commit", "-m", "update status " + today], capture_output=True)
    if result.returncode != 0:
        msg = result.stdout.decode(errors="ignore") + result.stderr.decode(errors="ignore")
        if "nothing to commit" in msg or "nothing added" in msg:
            log("  commit skip (already committed)")
        else:
            log("  commit failed: " + msg)
            return
    for attempt in range(1, 6):
        try:
            subprocess.run(["git", "-C", SCRIPT_DIR, "pull", "--rebase", "--autostash"], check=True)
            subprocess.run(["git", "-C", SCRIPT_DIR, "push"], check=True)
            log("  Done: https://ichikon77.github.io/minervini/status.json")
            return
        except subprocess.CalledProcessError as e:
            log(f"  push failed (attempt {attempt}/5): {e}")
            time.sleep(10)
    log("  push failed finally")


def main():
    log("稼働状況のまとめ 開始")
    data = build()
    with open(OUT_JSON, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.write("\n")
    s = data["summary"]
    log(f"  ログ {len(data['logs'])}本: error {s['error']}・warn {s['warn']}・quiet {s['quiet']}・ok {s['ok']}・idle {s['idle']}"
        f"／26時間以内に更新 {s['updated_within_26h']}本")
    if data["attention"]:
        log("  要確認: " + "、".join(data["attention"]))
    log(f"  出力: {os.path.basename(OUT_JSON)}")
    # VM（Linux）では git を打たない。検証用の出力先・フォルダ指定のときも push しない
    if os.name != "nt" or "--nopush" in sys.argv or os.environ.get("STATUS_OUT") or os.environ.get("STATUS_DIR"):
        log("  push はスキップ")
    else:
        push_to_github()
    log("完了")


if __name__ == "__main__":
    main()
