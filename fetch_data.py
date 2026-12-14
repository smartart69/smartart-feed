import datetime
import json
import math
import os
import time
from zoneinfo import ZoneInfo
import requests
import pandas as pd
import yfinance as yf

HISTORY_FILE = "oi_history.json"
CACHE_FILE = "options_cache.json"
HISTORY_VERSION = 2
RISK_FREE_RATE = 0.045
NY_TZ = ZoneInfo("America/New_York")
N_EXPIRIES = 6                # จำนวน expiry ขั้นต่ำที่ดึงมาคำนวณ GEX / เก็บ snapshot OI
PRIMARY_WINDOW_DAYS = 8       # [FIX] Primary Expiry = expiry ที่ OI สูงสุดภายใน 8 วันข้างหน้า (ครอบคลุม OPEX วันศุกร์เสมอ)
MIN_IV_DTE_DAYS = 0.75        # [FIX] expiry ที่ใช้หา ATM IV / Skew ต้องเหลืออายุ >= ~1 วัน (ไม่ใช้ 0DTE)
MIN_T_YEARS = 1.0 / (365 * 24)  # อายุขั้นต่ำ 1 ชั่วโมง กัน gamma พุ่งเป็นอนันต์ใกล้หมดอายุ
CHAIN_DELAY_SEC = 0.1         # หน่วงสั้นๆ ลดโอกาสโดน Yahoo Finance rate limit
CACHE_MAX_AGE_HOURS = 72
IV_MIN, IV_MAX = 0.065, 3.0   # IV ที่ถือว่าใช้ได้ (กรอง NaN / 0.03125 / 0.0625 dummy IV ของ yfinance)
ATM_MAX_DIST = 0.03           # strike ที่ใช้หา ATM IV ต้องห่างราคาไม่เกิน ±3%

NEWS_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://nfs.faireconomy.media/ff_calendar_nextweek.json",  # อาจยังไม่ publish ช่วงต้นสัปดาห์
]

MACRO_TICKERS = {
    "DXY (US Dollar Index)": {"ticker": "DX-Y.NYB", "unit": ""},
    "US10Y (10Y Treasury Yield)": {"ticker": "^TNX", "unit": "%"},
    "VIX (Volatility Index)": {"ticker": "^VIX", "unit": ""},
}

ASSETS = {
    "GC": {
        "name": "GOLD - COMEX",
        "futures_ticker": "GC=F",
        "opt_proxy": "GLD",
        "cftc_url": "https://publicreporting.cftc.gov/resource/72hh-3qpy.json",
        "cftc_code": "088691",
        "group": "Managed Money",
        "long_col": "m_money_positions_long_all",
        "short_col": "m_money_positions_short_all",
        "spread_col": "m_money_positions_spread_all",
        "chg_long_col": "change_in_m_money_long_all",
        "chg_short_col": "change_in_m_money_short_all",
    },
    "ES": {
        "name": "E-MINI S&P 500 - CME",
        "futures_ticker": "ES=F",
        "opt_proxy": "SPY",
        "cftc_url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "cftc_code": "13874A",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
    "NQ": {
        "name": "NASDAQ MINI - CME",
        "futures_ticker": "NQ=F",
        "opt_proxy": "QQQ",
        "cftc_url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "cftc_code": "209742",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
    "YM": {
        "name": "DJIA MINI - CBOT",
        "futures_ticker": "YM=F",
        "opt_proxy": "DIA",
        "cftc_url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "cftc_code": "124603",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
}


# ----------------------------------------------------------------------------
# EXPIRY TIME HELPERS [FIX]
# ----------------------------------------------------------------------------
def expiry_close_utc(exp_str):
    """เวลาหมดอายุ Options สหรัฐฯ = 16:00 New York ของวัน expiry (คิด DST ให้อัตโนมัติ)"""
    d = datetime.date.fromisoformat(exp_str)
    return datetime.datetime(d.year, d.month, d.day, 16, 0, tzinfo=NY_TZ).astimezone(datetime.timezone.utc)


def years_to_expiry(exp_str, now_utc):
    return (expiry_close_utc(exp_str) - now_utc).total_seconds() / (365.0 * 86400.0)


def days_to_expiry(exp_str, now_utc):
    return years_to_expiry(exp_str, now_utc) * 365.0


# ----------------------------------------------------------------------------
# OI HISTORY (v2)
# ----------------------------------------------------------------------------
def _empty_history():
    return {"version": HISTORY_VERSION, "data": {}}


def load_oi_history():
    if not os.path.exists(HISTORY_FILE):
        return _empty_history()
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            hist = json.load(f)
        if hist.get("version") != HISTORY_VERSION or not isinstance(hist.get("data"), dict):
            return _empty_history()
        return hist
    except Exception:
        return _empty_history()


def save_oi_history(hist):
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(hist, f, separators=(",", ":"))
    os.replace(tmp, HISTORY_FILE)


def prune_history(hist, today_utc_date):
    """ลบ expiry ที่หมดอายุแล้วตามวัน UTC (สอดคล้องกับเวลาตัดรอบ Options สหรัฐฯ)"""
    for symbol in list(hist["data"]):
        for exp in list(hist["data"][symbol]):
            try:
                if datetime.date.fromisoformat(exp) < today_utc_date:
                    del hist["data"][symbol][exp]
            except ValueError:
                del hist["data"][symbol][exp]
        if not hist["data"][symbol]:
            del hist["data"][symbol]


# ----------------------------------------------------------------------------
# OPTIONS CACHE: แยกไฟล์ options_cache.json พร้อมอายุแคชสูงสุด 72 ชั่วโมง
# ----------------------------------------------------------------------------
def load_cache():
    try:
        with open(CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cache(cache_store):
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache_store, f, indent=2, ensure_ascii=False)
    os.replace(tmp, CACHE_FILE)


def get_fresh_cache(cache_store, symbol, now_dt):
    c = cache_store.get(symbol)
    if not c:
        return None
    try:
        age_h = (now_dt - datetime.datetime.fromisoformat(c["ts"])).total_seconds() / 3600.0
        expired = years_to_expiry(c["expiry"], now_dt.astimezone(datetime.timezone.utc)) <= 0
        if age_h < 0 or age_h > CACHE_MAX_AGE_HOURS or expired or float(c.get("atm_iv", 0)) < IV_MIN:
            return None
        return {**c, "age_h": age_h}
    except Exception:
        return None


def cache_tag(c):
    ts = datetime.datetime.fromisoformat(c["ts"]).strftime("%Y-%m-%d %H:%M")
    return f"[CACHED @ {ts} UTC+7 | age {c['age_h']:.1f}h | expiry {c['expiry']}]"


def cached_lines(c, keys):
    out = [f"  - {cache_tag(c)} last valid options snapshot (live data unavailable):\n"]
    for k in keys:
        v = c.get(k)
        if not v:
            continue
        for item in (v if isinstance(v, list) else [v]):
            out.append("  " + item)
    return out


def build_snapshot(chain, today_str):
    def to_map(df):
        if df is None or df.empty or "openInterest" not in df.columns or "strike" not in df.columns:
            return {}
        return {
            str(float(row["strike"])): int(row["openInterest"])
            for _, row in df.iterrows()
            if pd.notna(row["openInterest"]) and row["openInterest"] > 0
        }

    calls = to_map(getattr(chain, "calls", None))
    puts = to_map(getattr(chain, "puts", None))
    return {
        "seen": today_str,
        "call_oi": sum(calls.values()),
        "put_oi": sum(puts.values()),
        "calls": calls,
        "puts": puts,
    }


def update_snapshot(hist, symbol, exp, snap):
    if snap["call_oi"] == 0 and snap["put_oi"] == 0:
        return hist["data"].get(symbol, {}).get(exp)
    entry = hist["data"].setdefault(symbol, {}).setdefault(exp, {"current": None, "previous": None})
    cur = entry["current"]
    if cur is None:
        entry["current"] = snap
    elif cur["calls"] != snap["calls"] or cur["puts"] != snap["puts"]:
        # [FIX] เลื่อน baseline (previous) เฉพาะเมื่อเป็นวันใหม่เท่านั้น
        # เดิม: OI ที่ขยับระหว่างวัน (หลายรอบรันในวันเดียว) ทำให้ previous กลายเป็น snapshot ของวันเดียวกัน
        #       -> ได้ "snapshot 2026-12-14 -> 2026-12-14" และเสีย baseline ของวันก่อนหน้า
        # [FIX2] ใช้ ">" (วันที่ ISO เทียบเป็น string ได้) กันกรณี seen ในไฟล์เดิมเป็นวันที่ไทยซึ่งล้ำหน้าวันที่ NY
        if snap["seen"] > (cur.get("seen") or ""):
            entry["previous"] = cur
        entry["current"] = snap
    return entry


def build_oi_change_lines(entry, ratio, low_strike, high_strike, today_str):
    if not entry or not entry.get("current"):
        return "  - Daily OI Change: N/A (no valid OI snapshot)\n"
    cur, prev = entry["current"], entry["previous"]
    # [FIX] กันข้อมูลเสียที่ค้างในไฟล์ history เดิม (previous กับ current เป็นวันเดียวกัน)
    if not prev or prev.get("seen") == cur.get("seen"):
        return "  - Daily OI Change: Baseline saved (comparison active once provider OI refreshes)\n"

    d_call = cur["call_oi"] - prev["call_oi"]
    d_put = cur["put_oi"] - prev["put_oi"]

    def top_add(cur_map, prev_map):
        diffs = [
            (float(k), v - prev_map.get(k, 0))
            for k, v in cur_map.items()
            if low_strike <= float(k) <= high_strike
        ]
        best = max(diffs, key=lambda x: x[1]) if diffs else None
        return best if best and best[1] > 0 else None

    extras = []
    tc = top_add(cur["calls"], prev["calls"])
    tp = top_add(cur["puts"], prev["puts"])
    if tc:
        extras.append(f"Top Call Add: {tc[0] * ratio:.1f} ({tc[1]:+,})")
    if tp:
        extras.append(f"Top Put Add: {tp[0] * ratio:.1f} ({tp[1]:+,})")
    if cur["seen"] != today_str:
        extras.append(f"Note: provider OI unchanged since {cur['seen']}")

    extra_str = f" | {' | '.join(extras)}" if extras else ""
    return (
        f"  - Daily OI Change (snapshot {prev['seen']} -> {cur['seen']}): "
        f"Call {d_call:+,} | Put {d_put:+,}{extra_str}\n"
    )


# ----------------------------------------------------------------------------
# GEX & IV HELPERS
# ----------------------------------------------------------------------------
def bs_gamma(spot, strike, t_years, iv, r=RISK_FREE_RATE):
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.005:
        return 0.0
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * sqrt_t)
    nd1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    return nd1 / (spot * iv * sqrt_t)


def _side_gex(spot, df, t_years, fallback_iv):
    total = 0.0
    for _, row in df.iterrows():
        oi = row.get("openInterest", 0)
        if pd.isna(oi) or oi <= 0:
            continue
        iv = row.get("impliedVolatility", fallback_iv)
        iv = float(iv) if (pd.notna(iv) and IV_MIN <= float(iv) <= IV_MAX) else fallback_iv
        g = bs_gamma(spot, float(row["strike"]), t_years, iv)
        total += g * float(oi) * 100.0 * spot * spot * 0.01
    return total


def compute_net_gex(spot, calls_df, puts_df, t_years, fallback_iv):
    return _side_gex(spot, calls_df, t_years, fallback_iv) - _side_gex(spot, puts_df, t_years, fallback_iv)


def estimate_gex_and_flip(proxy_price, chains, fallback_iv, ratio, low_s, high_s, now_utc):
    try:
        slices = []
        for exp, ch in chains.items():
            # [FIX] อายุคงเหลือจริงถึง 16:00 NY (เดิมปัดเป็นจำนวนวันเต็ม และ 0DTE ถูกตั้งเป็น 0.5 วันตายตัว)
            t_years = years_to_expiry(exp, now_utc)
            if t_years <= 0:
                continue  # หมดอายุแล้ว (เช่น หลัง 16:00 NY แต่ยังไม่ข้ามวัน UTC)
            t_years = max(t_years, MIN_T_YEARS)
            calls = ch.calls[(ch.calls["strike"] >= low_s) & (ch.calls["strike"] <= high_s)]
            puts = ch.puts[(ch.puts["strike"] >= low_s) & (ch.puts["strike"] <= high_s)]
            c_oi = float(calls["openInterest"].fillna(0).sum()) if (not calls.empty and "openInterest" in calls) else 0.0
            p_oi = float(puts["openInterest"].fillna(0).sum()) if (not puts.empty and "openInterest" in puts) else 0.0
            if (c_oi + p_oi) <= 0:
                continue
            slices.append((t_years, calls, puts))

        if not slices:
            return None, None, 0

        def total_gex(s):
            return sum(compute_net_gex(s, c, p, t, fallback_iv) for t, c, p in slices)

        spot_gex = total_gex(proxy_price)

        steps = 64
        step_size = (high_s - low_s) / steps
        grid_prices = [low_s + i * step_size for i in range(steps + 1)]
        grid_gex = [total_gex(s) for s in grid_prices]

        if not any(abs(g) > 1e-6 for g in grid_gex):
            return None, None, 0

        crossings = []
        for i in range(len(grid_gex) - 1):
            g1, g2 = grid_gex[i], grid_gex[i + 1]
            if (g1 < 0 < g2) or (g1 > 0 > g2):
                frac = abs(g1) / (abs(g1) + abs(g2))
                crossings.append(grid_prices[i] + frac * step_size)
            elif i > 0 and g1 == 0 and ((grid_gex[i - 1] < 0 < g2) or (grid_gex[i - 1] > 0 > g2)):
                crossings.append(grid_prices[i])

        flip_fut = None
        if crossings:
            nearest_flip = min(crossings, key=lambda x: abs(x - proxy_price))
            flip_fut = nearest_flip * ratio

        return spot_gex, flip_fut, len(slices)
    except Exception:
        return None, None, 0


# ----------------------------------------------------------------------------
# MARKET DATA & HTTP HELPERS
# ----------------------------------------------------------------------------
def _get_json_with_retry(url, headers=None, timeout=15, retries=2, params=None):
    last_err = None
    for attempt in range(retries + 1):
        try:
            res = requests.get(url, headers=headers, params=params, timeout=timeout)
            res.raise_for_status()
            return res.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def get_last_two_closes(ticker):
    df = yf.download(ticker, period="5d", interval="1d", progress=False)
    if df is None or df.empty or "Close" not in df:
        return None, None
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    closes = pd.Series(close).dropna()
    if len(closes) == 0:
        return None, None
    last_p = float(closes.iloc[-1])
    prev_p = float(closes.iloc[-2]) if len(closes) >= 2 else last_p
    return last_p, prev_p


def fetch_macro_context():
    lines = ["=== MACRO INTERMARKET CONTEXT (DXY / US10Y / VIX) ===\n"]
    for label, cfg in MACRO_TICKERS.items():
        try:
            last_p, prev_p = get_last_two_closes(cfg["ticker"])
            if last_p is None:
                lines.append(f"  - {label}: Unavailable\n")
                continue
            chg = last_p - prev_p
            chg_pct = (chg / prev_p) * 100 if prev_p else 0.0
            u = cfg["unit"]
            if u == "%":
                # [FIX] yield เปลี่ยนแปลงแสดงเป็น basis point (เดิม "+0.01%" อ่านสับสนกับ % change)
                lines.append(f"  - {label}: {last_p:.2f}% ({chg * 100:+.1f}bp / {chg_pct:+.2f}%)\n")
            else:
                lines.append(f"  - {label}: {last_p:.2f}{u} ({chg:+.2f}{u} / {chg_pct:+.2f}%)\n")
        except Exception as e:
            lines.append(f"  - {label}: Error ({e})\n")
    lines.append("\n")
    return "".join(lines)


def fetch_usd_high_impact_news(bkk_tz):
    lines = ["=== USD HIGH-IMPACT NEWS (TODAY & TOMORROW, UTC+7) ===\n"]
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        events, errors = [], []
        for i, url in enumerate(NEWS_URLS):
            try:
                events.extend(_get_json_with_retry(url, headers=headers, timeout=15, retries=2 if i == 0 else 0))
            except Exception as e:
                if i == 0:
                    errors.append(str(e))

        if not events:
            raise RuntimeError("; ".join(errors) or "no data returned")

        now_bkk = datetime.datetime.now(bkk_tz)
        today_date = now_bkk.date()
        tomorrow_date = today_date + datetime.timedelta(days=1)

        found = []
        seen = set()
        for ev in events:
            if ev.get("country") != "USD" or ev.get("impact") != "High":
                continue
            raw_date = ev.get("date")
            if not raw_date:
                continue
            key = (raw_date, ev.get("title"))
            if key in seen:
                continue
            seen.add(key)
            try:
                dt_bkk = datetime.datetime.fromisoformat(raw_date).astimezone(bkk_tz)
            except Exception:
                continue

            if dt_bkk.date() in (today_date, tomorrow_date):
                day_tag = "TODAY" if dt_bkk.date() == today_date else "TOMORROW"
                time_str = dt_bkk.strftime("%Y-%m-%d %H:%M")
                title = ev.get("title", "N/A")
                fc = ev.get("forecast") or "-"
                prev = ev.get("previous") or "-"
                found.append((dt_bkk, f"  - [{day_tag} {time_str}] {title} | Forecast: {fc} | Prev: {prev}\n"))

        if not found:
            lines.append("  - No USD High-Impact News scheduled for today or tomorrow.\n")
        else:
            found.sort(key=lambda x: x[0])
            for _, line in found:
                lines.append(line)
    except Exception as e:
        lines.append(f"  - News Feed Temporarily Unavailable ({e})\n")

    lines.append("\n")
    return "".join(lines)


def calculate_max_pain(calls_df, puts_df):
    strikes = sorted(set(calls_df["strike"]).union(set(puts_df["strike"])))
    if not strikes:
        return None
    call_oi = calls_df.set_index("strike")["openInterest"].fillna(0).to_dict()
    put_oi = puts_df.set_index("strike")["openInterest"].fillna(0).to_dict()

    min_pain = float("inf")
    max_pain_strike = strikes[0]
    for s in strikes:
        c_loss = sum(max(0.0, s - k) * oi for k, oi in call_oi.items())
        p_loss = sum(max(0.0, k - s) * oi for k, oi in put_oi.items())
        total = c_loss + p_loss
        if total < min_pain:
            min_pain = total
            max_pain_strike = s
    return max_pain_strike


def load_chains(proxy, now_utc):
    # [FIX] ตัด expiry ที่หมดอายุแล้วออก และโหลดให้ครอบคลุมทุก expiry ภายใน PRIMARY_WINDOW_DAYS
    # เดิม: SPY/QQQ มี expiry ทุกวัน 4-6 ตัวแรกจึงเป็นแค่ daily ของสัปดาห์นี้ และพลาด OPEX ใหญ่วันศุกร์
    live = []
    for e in list(getattr(proxy, "options", []) or []):
        try:
            if years_to_expiry(e, now_utc) > 0:
                live.append(e)
        except ValueError:
            continue
    in_window = [e for e in live if days_to_expiry(e, now_utc) <= PRIMARY_WINDOW_DAYS]
    expiries = live[:max(N_EXPIRIES, len(in_window))]
    chains = {}
    for idx, exp in enumerate(expiries):
        try:
            chains[exp] = proxy.option_chain(exp)
            if CHAIN_DELAY_SEC > 0 and idx < len(expiries) - 1:
                time.sleep(CHAIN_DELAY_SEC)
        except Exception:
            continue
    return chains


def _chain_total_oi(ch):
    try:
        c_oi = int(ch.calls["openInterest"].fillna(0).sum()) if "openInterest" in ch.calls else 0
        p_oi = int(ch.puts["openInterest"].fillna(0).sum()) if "openInterest" in ch.puts else 0
        return c_oi + p_oi
    except Exception:
        return 0


def select_primary_expiry(chains, now_utc):
    """[FIX] เลือก expiry ที่ OI สูงสุดภายใน PRIMARY_WINDOW_DAYS (ปกติคือ OPEX รายสัปดาห์/รายเดือน)
    ถ้าในช่วงนั้นไม่มี OI เลย จึงดู expiry ที่ไกลกว่า"""
    near = [e for e in chains if days_to_expiry(e, now_utc) <= PRIMARY_WINDOW_DAYS]
    far = [e for e in chains if e not in near]
    for group in (near, far):
        best = max(group, key=lambda e: _chain_total_oi(chains[e]), default=None)
        if best is not None and _chain_total_oi(chains[best]) > 0:
            return best
    return None


def select_iv_expiry(chains, now_utc):
    """[FIX] expiry สำหรับ ATM IV / Skew / Expected Move: ตัวใกล้สุดที่เหลืออายุ >= MIN_IV_DTE_DAYS
    (IV ของ 0DTE แกว่งแรงระหว่างวันและไม่สะท้อนความผันผวน 1 วันเต็ม)"""
    for e in chains:
        if days_to_expiry(e, now_utc) >= MIN_IV_DTE_DAYS:
            return e
    return next(iter(chains), None)


def synced_ratio(fut_ticker, proxy, fallback_fut, fallback_proxy):
    """[FIX] อัตราส่วน Futures/ETF จากราคา ณ เวลาเดียวกัน
    เดิม: ใช้ Futures ล่าสุด / ETF ปิดล่าสุด ช่วงเอเชีย-ลอนดอน ETF ปิดแต่ Futures ยังวิ่ง
          -> ratio ไหลตามราคา Futures และ Walls / Max Pain / Flip ทุกระดับเลื่อนตามไปด้วย"""
    try:
        p = proxy.history(period="5d", interval="5m")["Close"].dropna()
        f = yf.Ticker(fut_ticker).history(period="5d", interval="5m")["Close"].dropna()
        if p.empty or f.empty:
            raise ValueError("no intraday bars")
        ts = p.index[-1]
        f_at = f[f.index <= ts]
        if f_at.empty:
            raise ValueError("no futures bar at proxy timestamp")
        return float(f_at.iloc[-1]) / float(p.iloc[-1]), ts
    except Exception:
        return fallback_fut / fallback_proxy, None


def valid_iv_rows(df):
    """เก็บเฉพาะแถวที่ IV สมเหตุผลและมี bid/ask จริง (ตัด dummy IV 3.13% / 6.25% / 12.50% นอกเวลาตลาดออก 100%)"""
    if df is None or df.empty or "impliedVolatility" not in df.columns:
        return pd.DataFrame(columns=df.columns if df is not None else [])
    iv = pd.to_numeric(df["impliedVolatility"], errors="coerce")
    mask = iv.notna() & (iv >= IV_MIN) & (iv <= IV_MAX)
    if "bid" in df.columns and "ask" in df.columns:
        bid = pd.to_numeric(df["bid"], errors="coerce").fillna(0)
        ask = pd.to_numeric(df["ask"], errors="coerce").fillna(0)
        mask = mask & ((bid > 0) | (ask > 0))
    out = df.loc[mask].copy()
    out["impliedVolatility"] = iv.loc[mask]
    return out


def nearest_valid_iv(df, price, max_dist_pct):
    if df.empty:
        return None
    dist = (df["strike"] - price).abs()
    idx = dist.idxmin()
    if dist[idx] / price > max_dist_pct:
        return None
    return float(df.loc[idx, "impliedVolatility"])


def fetch_futures_and_options(symbol, cfg, hist, cache_store, today_str, now_dt):
    lines = []
    try:
        fut_price, prev_close = get_last_two_closes(cfg["futures_ticker"])
        if fut_price is None:
            return "  - Futures Price: Data unavailable\n"
        chg = fut_price - prev_close
        chg_pct = (chg / prev_close) * 100 if prev_close else 0.0
        lines.append(f"  - Last Futures Price: {fut_price:.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n")

        proxy = yf.Ticker(cfg["opt_proxy"])
        proxy_hist = proxy.history(period="5d")
        if proxy_hist is None or proxy_hist.empty or not getattr(proxy, "options", None):
            lines.append("  - Options Data: Unavailable\n")
            return "".join(lines)

        now_utc = now_dt.astimezone(datetime.timezone.utc)
        proxy_price = float(proxy_hist["Close"].dropna().iloc[-1])
        ratio, ratio_ts = synced_ratio(cfg["futures_ticker"], proxy, fut_price, proxy_price)

        chains = load_chains(proxy, now_utc)
        if not chains:
            lines.append("  - Options Data: Unavailable (no option chains loaded)\n")
            return "".join(lines)

        target_exp = select_primary_expiry(chains, now_utc)
        if target_exp is None:
            lines.append("  - Options Data: Unavailable (no readable open interest in any expiry)\n")
            return "".join(lines)
        iv_exp = select_iv_expiry(chains, now_utc) or target_exp

        chain = chains[target_exp]
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        mp_low, mp_high = proxy_price * 0.92, proxy_price * 1.08

        iv_chain = chains[iv_exp]
        iv_calls, iv_puts = iv_chain.calls, iv_chain.puts
        calls_mp = iv_calls[(iv_calls["strike"] >= mp_low) & (iv_calls["strike"] <= mp_high)].copy()
        puts_mp = iv_puts[(iv_puts["strike"] >= mp_low) & (iv_puts["strike"] <= mp_high)].copy()

        calls_iv = valid_iv_rows(calls_mp)
        puts_iv = valid_iv_rows(puts_mp)
        atm_c_iv = nearest_valid_iv(calls_iv, proxy_price, ATM_MAX_DIST)
        atm_p_iv = nearest_valid_iv(puts_iv, proxy_price, ATM_MAX_DIST)
        ivs = [x for x in (atm_c_iv, atm_p_iv) if x is not None]
        atm_iv = sum(ivs) / len(ivs) if ivs else 0.0
        has_iv = bool(ivs)

        otm_put_df = puts_iv[puts_iv["strike"] <= proxy_price * 0.97].sort_values("strike", ascending=False)
        otm_call_df = calls_iv[calls_iv["strike"] >= proxy_price * 1.03].sort_values("strike", ascending=True)
        put_wing_iv = float(otm_put_df.iloc[0]["impliedVolatility"]) if not otm_put_df.empty else atm_p_iv
        call_wing_iv = float(otm_call_df.iloc[0]["impliedVolatility"]) if not otm_call_df.empty else atm_c_iv
        iv_skew = (put_wing_iv - call_wing_iv) * 100 if (put_wing_iv is not None and call_wing_iv is not None) else None

        cache = get_fresh_cache(cache_store, symbol, now_dt)
        if has_iv:
            eff_iv, iv_source = atm_iv, "live"
        elif cache and cache.get("atm_iv"):
            eff_iv, iv_source = float(cache["atm_iv"]), "cached"
        else:
            eff_iv, iv_source = 0.20, "fallback"
        daily_1sd = fut_price * eff_iv * math.sqrt(1 / 252)

        band_pct = min(max((1.5 * daily_1sd) / fut_price, 0.025), 0.05)
        dt_low, dt_high = proxy_price * (1 - band_pct), proxy_price * (1 + band_pct)

        calls_res = calls[(calls["strike"] >= proxy_price) & (calls["strike"] <= dt_high)].copy()
        puts_sup = puts[(puts["strike"] <= proxy_price) & (puts["strike"] >= dt_low)].copy()
        if calls_res.empty:
            calls_res = calls[calls["strike"] >= proxy_price].copy()
        if puts_sup.empty:
            puts_sup = puts[puts["strike"] <= proxy_price].copy()

        total_call_oi = int(calls["openInterest"].fillna(0).sum()) if "openInterest" in calls else 0
        total_put_oi = int(puts["openInterest"].fillna(0).sum()) if "openInterest" in puts else 0
        pc_oi_ratio = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        total_call_vol = int(calls["volume"].fillna(0).sum()) if "volume" in calls else 0
        total_put_vol = int(puts["volume"].fillna(0).sum()) if "volume" in puts else 0
        pc_vol_ratio = (total_put_vol / total_call_vol) if total_call_vol > 0 else 0.0

        oi_ok = (total_call_oi + total_put_oi) > 0

        mp_fut = None
        mp_note = None
        net_gex, flip_fut, n_exp = None, None, 0
        entry = None
        if oi_ok:
            mp_proxy = calculate_max_pain(calls, puts)
            mp_fut = (mp_proxy * ratio) if mp_proxy else None
            if mp_fut and abs(mp_fut / fut_price - 1) > 0.10:
                mp_note = f"N/A (computed {mp_fut:.1f} is >10% from price - thin/skewed OI, unreliable)"
                mp_fut = None

            if has_iv:
                net_gex, flip_fut, n_exp = estimate_gex_and_flip(proxy_price, chains, eff_iv, ratio, mp_low, mp_high, now_utc)

            for exp, ch in chains.items():
                update_snapshot(hist, symbol, exp, build_snapshot(ch, today_str))
            entry = hist["data"].get(symbol, {}).get(target_exp)

        call_walls, put_walls = [], []
        if "openInterest" in calls_res.columns:
            top_calls = calls_res.sort_values(by="openInterest", ascending=False).head(3)
            call_walls = [
                f"{row['strike']*ratio:.1f} ({int(row['openInterest']):,})"
                for _, row in top_calls.iterrows()
                if pd.notna(row["openInterest"]) and row["openInterest"] > 0
            ]
        if "openInterest" in puts_sup.columns:
            top_puts = puts_sup.sort_values(by="openInterest", ascending=False).head(3)
            put_walls = [
                f"{row['strike']*ratio:.1f} ({int(row['openInterest']):,})"
                for _, row in top_puts.iterrows()
                if pd.notna(row["openInterest"]) and row["openInterest"] > 0
            ]

        if ratio_ts is not None:
            ratio_tag = f"synced @ {ratio_ts.astimezone(NY_TZ).strftime('%m-%d %H:%M')} NY"
        else:
            ratio_tag = "unsynced: live futures / last ETF close"
        lines.append(
            f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x, {ratio_tag}) "
            f"| Primary Expiry (max OI <= {PRIMARY_WINDOW_DAYS}d): {target_exp}\n"
        )

        iv_line = None
        if has_iv:
            skew_str = f"{iv_skew:+.2f}%" if iv_skew is not None else "N/A"
            iv_line = f"  - ATM Implied Volatility (IV, expiry {iv_exp}): {eff_iv * 100:.2f}% | Wing Skew (Put-Call): {skew_str}\n"
            lines.append(iv_line)
        elif iv_source == "cached":
            lines.append(
                f"  - ATM Implied Volatility (IV): Unavailable | Wing Skew: N/A | "
                f"Using cached IV {eff_iv * 100:.2f}% for Expected Move only {cache_tag(cache)}\n"
            )
        else:
            lines.append(
                f"  - ATM Implied Volatility (IV): Unavailable | Wing Skew: N/A | "
                f"Est. fallback IV {eff_iv * 100:.0f}% used for Expected Move only\n"
            )

        gex_line = flip_line = None
        if oi_ok and net_gex is not None:
            gex_m = net_gex / 1e6
            if abs(gex_m) < 0.005:
                gex_m = 0.0
            if gex_m == 0.0:
                regime = "NEUTRAL (~0 GEX | Near Flip)"
            elif gex_m > 0:
                regime = "POSITIVE (+GEX | Mean Reversion / Pinning)"
            else:
                regime = "NEGATIVE (-GEX | High Volatility / Trend)"
            flip_str = f"{flip_fut:.1f}" if flip_fut is not None else "Outside ±8% range"
            exp_lbl = "expiry" if n_exp == 1 else "expiries"
            gex_line = (
                f"  - Est. Dealer GEX (BS model, ETF proxy, {n_exp} {exp_lbl} aggregated; "
                f"assumes dealers long calls / short puts): ${gex_m:+.2f}M per 1% | Regime: {regime}\n"
            )
            flip_line = f"  - Est. Gamma Flip Level (Futures Eq.): {flip_str}\n"
            lines.append(gex_line)
            lines.append(flip_line)
        elif not oi_ok:
            lines.append("  - Options OI Unavailable (provider returned zero open interest): live GEX / Max Pain / OI Change skipped\n")
            if cache:
                lines.extend(cached_lines(cache, ["gex", "flip", "oi"]))
        elif not has_iv:
            lines.append("  - Est. Dealer GEX: Unavailable (no valid IV from provider)\n")
            if cache:
                lines.extend(cached_lines(cache, ["gex", "flip"]))
        else:
            lines.append("  - Est. Dealer GEX: Unavailable (no open interest within ±8% of price)\n")

        if iv_source == "live":
            move_tag = "1D from IV"
        elif iv_source == "cached":
            move_tag = "1D, Est. from cached IV"
        else:
            move_tag = "1D, Est. from fallback IV - no live IV"
        lines.append(f"  - Options Expected Move ({move_tag}):\n")
        lines.append(f"    * 1SD (±{daily_1sd:.2f}): {fut_price - daily_1sd:.2f} — {fut_price + daily_1sd:.2f}\n")
        lines.append(f"    * 2SD (±{daily_1sd*2:.2f}): {fut_price - daily_1sd*2:.2f} — {fut_price + daily_1sd*2:.2f}\n")
        lines.append(f"    * 3SD (±{daily_1sd*3:.2f}): {fut_price - daily_1sd*3:.2f} — {fut_price + daily_1sd*3:.2f}\n")

        oi_line = maxpain_line = call_walls_line = put_walls_line = None
        if oi_ok:
            oi_line = f"  - Options Open Interest (expiry {target_exp} only): Call OI {total_call_oi:,} | Put OI {total_put_oi:,} | P/C OI Ratio: {pc_oi_ratio:.2f}\n"
            lines.append(oi_line)
        if entry is not None:
            lines.append(build_oi_change_lines(entry, ratio, mp_low, mp_high, today_str))
        lines.append(f"  - Options Volume (expiry {target_exp} only, latest session): Call Vol {total_call_vol:,} | Put Vol {total_put_vol:,} | P/C Vol Ratio: {pc_vol_ratio:.2f}\n")
        if oi_ok:
            if mp_fut is not None:
                maxpain_line = f"  - Options Max Pain (Price Magnet, full chain {target_exp}): {mp_fut:.1f}\n"
            elif mp_note:
                maxpain_line = f"  - Options Max Pain (full chain {target_exp}): {mp_note}\n"
            if maxpain_line:
                lines.append(maxpain_line)
            call_walls_line = f"  - Call Walls / Resistance (+{band_pct*100:.1f}%): {', '.join(call_walls) if call_walls else 'N/A'}\n"
            put_walls_line = f"  - Put Walls / Support (-{band_pct*100:.1f}%): {', '.join(put_walls) if put_walls else 'N/A'}\n"
            lines.append(call_walls_line)
            lines.append(put_walls_line)

        if oi_ok and has_iv and net_gex is not None:
            cache_store[symbol] = {
                "ts": now_dt.isoformat(),
                "expiry": target_exp,
                "atm_iv": eff_iv,
                "iv": iv_line,
                "gex": gex_line,
                "flip": flip_line,
                "oi": [x for x in (oi_line, maxpain_line, call_walls_line, put_walls_line) if x],
            }

    except Exception as e:
        lines.append(f"  - Futures/Options Error: {e}\n")

    return "".join(lines)


def fetch_cot(cfg):
    try:
        params = {
            "cftc_contract_market_code": cfg["cftc_code"],
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": 1,
        }
        data = _get_json_with_retry(cfg["cftc_url"], None, 20, retries=2, params=params)
        if not data:
            return "  - COT Data: Not found\n"

        row = data[0]
        report_date = row.get("report_date_as_yyyy_mm_dd", "N/A")[:10]
        long_pos = int(float(row.get(cfg["long_col"], 0)))
        short_pos = int(float(row.get(cfg["short_col"], 0)))
        spread_pos = int(float(row.get(cfg["spread_col"], 0)))
        net_pos = long_pos - short_pos
        chg_long = int(float(row.get(cfg["chg_long_col"], 0)))
        chg_short = int(float(row.get(cfg["chg_short_col"], 0)))
        oi_all = int(float(row.get("open_interest_all", 0)))

        age_str = ""
        try:
            age = (
                datetime.datetime.now(datetime.timezone.utc).date()
                - datetime.date.fromisoformat(report_date)
            ).days
            age_str = f" | Data Age: {age}d (positions as of Tuesday, released Friday)"
        except ValueError:
            pass

        return (
            f"  - COT Report Date: {report_date} | Total Futures OI: {oi_all:,}{age_str}\n"
            f"  - {cfg['group']} Long: {long_pos:,} ({chg_long:+,}) | Short: {short_pos:,} ({chg_short:+,})\n"
            f"  - {cfg['group']} Net Position: {net_pos:+,} | Spread: {spread_pos:,}\n"
        )
    except Exception as e:
        return f"  - COT Error: {e}\n"


def main():
    bkk_tz = datetime.timezone(datetime.timedelta(hours=7))
    now_bkk = datetime.datetime.now(bkk_tz)
    now_str = now_bkk.strftime("%Y-%m-%d %H:%M:%S UTC+7")
    # [FIX2] วันของ snapshot OI ใช้วันที่ New York (วันเทรดสหรัฐฯ) ไม่ใช่วันที่ไทย
    # เดิม: เที่ยงคืนไทย (= เที่ยงวัน NY) วันที่เปลี่ยนกลาง session -> OI ที่ขยับเล็กน้อยระหว่างวันถูกนับเป็น "วันใหม่"
    #       และ baseline ของวันก่อนหายไป (เห็นใน NQ: snapshot 2026-12-14 -> 2026-12-15, Call -81)
    today_str = datetime.datetime.now(NY_TZ).strftime("%Y-%m-%d")

    hist = load_oi_history()
    prune_history(hist, datetime.datetime.now(datetime.timezone.utc).date())
    cache_store = load_cache()

    bar = "=" * 72
    output = [
        bar + "\n",
        "SMARTART INSTITUTIONAL DATA FEED v8.3 (MACRO + NEWS + GEX + OI CHG + COT)\n",
        f"Last Updated: {now_str}\n",
        bar + "\n\n",
        fetch_macro_context(),
        fetch_usd_high_impact_news(bkk_tz),
    ]

    for symbol, cfg in ASSETS.items():
        output.append(f"=== {symbol} ({cfg['name']}) ===\n")
        output.append(fetch_futures_and_options(symbol, cfg, hist, cache_store, today_str, now_bkk))
        output.append(fetch_cot(cfg))
        output.append("\n")

    save_oi_history(hist)
    save_cache(cache_store)

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.write("".join(output))


if __name__ == "__main__":
    main()
