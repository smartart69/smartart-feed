import datetime
import json
import math
import os
import time
import requests
import pandas as pd
import yfinance as yf

HISTORY_FILE = "oi_history.json"
HISTORY_VERSION = 2
RISK_FREE_RATE = 0.045
N_EXPIRIES = 4  # จำนวน expiry แรกที่ใช้คำนวณ GEX / เก็บ snapshot OI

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
# OI HISTORY (v2)
# โครงสร้าง: {"version": 2, "data": {SYMBOL: {EXPIRY: {"current": snap, "previous": snap|None}}}}
# snapshot จะ "roll" (current -> previous) ก็ต่อเมื่อ OI ที่ provider ส่งมาเปลี่ยนจริง
# ไม่ผูกกับวันที่ปฏิทิน จึงไม่เพี้ยนเมื่อ yfinance ยังไม่อัปเดต OI หรือรันหลายรอบต่อวัน
# และเก็บแยกตาม expiry จึงไม่รีเซ็ต baseline เมื่อ expiry หลักเปลี่ยน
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
            return _empty_history()  # ไฟล์ format เก่า (v1) -> เริ่ม baseline ใหม่
        return hist
    except Exception:
        return _empty_history()


def save_oi_history(hist):
    tmp = HISTORY_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(hist, f, indent=2)
    os.replace(tmp, HISTORY_FILE)  # เขียนแบบ atomic กันไฟล์พังถ้าสคริปต์ล่มกลางทาง


def prune_history(hist, today_date):
    for symbol in list(hist["data"]):
        for exp in list(hist["data"][symbol]):
            try:
                if datetime.date.fromisoformat(exp) < today_date:
                    del hist["data"][symbol][exp]
            except ValueError:
                del hist["data"][symbol][exp]
        if not hist["data"][symbol]:
            del hist["data"][symbol]


def build_snapshot(chain, today_str):
    def to_map(df):
        return {
            str(float(row["strike"])): int(row["openInterest"])
            for _, row in df.iterrows()
            if pd.notna(row["openInterest"]) and row["openInterest"] > 0
        }

    calls = to_map(chain.calls)
    puts = to_map(chain.puts)
    return {
        "seen": today_str,
        "call_oi": sum(calls.values()),
        "put_oi": sum(puts.values()),
        "calls": calls,
        "puts": puts,
    }


def update_snapshot(hist, symbol, exp, snap):
    entry = hist["data"].setdefault(symbol, {}).setdefault(exp, {"current": None, "previous": None})
    cur = entry["current"]
    if cur is None:
        entry["current"] = snap
    elif cur["calls"] != snap["calls"] or cur["puts"] != snap["puts"]:
        entry["previous"] = cur
        entry["current"] = snap
    # ถ้า OI เหมือนเดิม -> คง snapshot เดิมไว้ (รักษาวันที่ "seen" แรกสุด)
    return entry


def build_oi_change_lines(entry, ratio, low_strike, high_strike, today_str):
    cur, prev = entry["current"], entry["previous"]
    if not prev:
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
        extras.append(f"Top Call Add: {tc[0] * ratio:,.1f} ({tc[1]:+,})")
    if tp:
        extras.append(f"Top Put Add: {tp[0] * ratio:,.1f} ({tp[1]:+,})")
    if cur["seen"] != today_str:
        extras.append(f"Note: provider OI unchanged since {cur['seen']}")

    extra_str = f" | {' | '.join(extras)}" if extras else ""
    return (
        f"  - Daily OI Change (snapshot {prev['seen']} -> {cur['seen']}): "
        f"Call {d_call:+,} | Put {d_put:+,}{extra_str}\n"
    )


# ----------------------------------------------------------------------------
# GEX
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
        iv = float(iv) if (pd.notna(iv) and 0.05 <= float(iv) <= 3.0) else fallback_iv
        g = bs_gamma(spot, float(row["strike"]), t_years, iv)
        total += g * float(oi) * 100.0 * spot * spot * 0.01
    return total


def compute_net_gex(spot, calls_df, puts_df, t_years, fallback_iv):
    """Dealer Net GEX ($ ต่อการขยับ 1% ของราคาอ้างอิง) — สมมติ dealer long call / short put"""
    return _side_gex(spot, calls_df, t_years, fallback_iv) - _side_gex(spot, puts_df, t_years, fallback_iv)


def estimate_gex_and_flip(proxy_price, chains, fallback_iv, ratio, low_s, high_s):
    """รวม GEX จากหลาย expiry (แต่ละ expiry ใช้ T ของตัวเอง) แล้วสแกนหา Gamma Flip ในกรอบ low_s..high_s"""
    try:
        today_utc = datetime.datetime.now(datetime.timezone.utc).date()
        slices = []
        for exp, ch in chains.items():
            exp_date = datetime.datetime.strptime(exp, "%Y-%m-%d").date()
            dte_days = max((exp_date - today_utc).days, 0.5)
            calls = ch.calls[(ch.calls["strike"] >= low_s) & (ch.calls["strike"] <= high_s)]
            puts = ch.puts[(ch.puts["strike"] >= low_s) & (ch.puts["strike"] <= high_s)]
            if calls.empty and puts.empty:
                continue
            slices.append((dte_days / 365.0, calls, puts))
        if not slices:
            return None, None, 0

        def total_gex(s):
            return sum(compute_net_gex(s, c, p, t, fallback_iv) for t, c, p in slices)

        spot_gex = total_gex(proxy_price)

        steps = 64
        step_size = (high_s - low_s) / steps
        grid_prices = [low_s + i * step_size for i in range(steps + 1)]
        grid_gex = [total_gex(s) for s in grid_prices]

        crossings = []
        for i in range(len(grid_gex) - 1):
            g1, g2 = grid_gex[i], grid_gex[i + 1]
            if g1 == 0:
                crossings.append(grid_prices[i])
            elif (g1 < 0 < g2) or (g1 > 0 > g2):
                frac = abs(g1) / (abs(g1) + abs(g2))
                crossings.append(grid_prices[i] + frac * step_size)

        flip_fut = None
        if crossings:
            nearest_flip = min(crossings, key=lambda x: abs(x - proxy_price))
            flip_fut = nearest_flip * ratio

        return spot_gex, flip_fut, len(slices)
    except Exception:
        return None, None, 0


# ----------------------------------------------------------------------------
# MARKET DATA
# ----------------------------------------------------------------------------
def get_last_two_closes(ticker):
    df = yf.download(ticker, period="5d", interval="1d", progress=False)
    if df.empty:
        return None, None
    closes = df["Close"].squeeze().dropna()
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
            lines.append(f"  - {label}: {last_p:,.2f}{u} ({chg:+.2f}{u} / {chg_pct:+.2f}%)\n")
        except Exception as e:
            lines.append(f"  - {label}: Error ({e})\n")
    lines.append("\n")
    return "".join(lines)


def _get_json_with_retry(url, headers, timeout, retries):
    last_err = None
    for attempt in range(retries + 1):
        try:
            res = requests.get(url, headers=headers, timeout=timeout)
            res.raise_for_status()
            return res.json()
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise last_err


def fetch_usd_high_impact_news(bkk_tz):
    lines = ["=== USD HIGH-IMPACT NEWS (TODAY & TOMORROW, UTC+7) ===\n"]
    try:
        headers = {"User-Agent": "Mozilla/5.0"}
        events, errors = [], []
        for i, url in enumerate(NEWS_URLS):
            try:
                # thisweek: retry; nextweek: ลองครั้งเดียว (มักยังไม่ publish ช่วงต้นสัปดาห์)
                events.extend(_get_json_with_retry(url, headers, 15, retries=2 if i == 0 else 0))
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


def load_chains(proxy):
    chains = {}
    for exp in proxy.options[:N_EXPIRIES]:
        try:
            chains[exp] = proxy.option_chain(exp)
        except Exception:
            continue
    return chains


def select_best_weekly_expiry(chains):
    best_exp, best_oi = None, -1
    for exp, ch in chains.items():
        try:
            total_oi = int(ch.calls["openInterest"].fillna(0).sum() + ch.puts["openInterest"].fillna(0).sum())
        except Exception:
            continue
        if total_oi > best_oi:
            best_oi = total_oi
            best_exp = exp
    return best_exp  # None ถ้าไม่มี chain ใดอ่าน OI ได้


def fetch_futures_and_options(symbol, cfg, hist, today_str):
    lines = []
    try:
        fut_price, prev_close = get_last_two_closes(cfg["futures_ticker"])
        if fut_price is None:
            return "  - Futures Price: Data unavailable\n"
        chg = fut_price - prev_close
        chg_pct = (chg / prev_close) * 100 if prev_close else 0.0
        lines.append(f"  - Last Futures Price: {fut_price:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n")

        proxy = yf.Ticker(cfg["opt_proxy"])
        proxy_hist = proxy.history(period="5d")
        if proxy_hist.empty or not proxy.options:
            lines.append("  - Options Data: Unavailable\n")
            return "".join(lines)

        proxy_price = float(proxy_hist["Close"].dropna().iloc[-1])
        ratio = fut_price / proxy_price

        chains = load_chains(proxy)
        if not chains:
            lines.append("  - Options Data: Unavailable (no option chains loaded)\n")
            return "".join(lines)

        target_exp = select_best_weekly_expiry(chains)
        if target_exp is None:
            lines.append("  - Options Data: Unavailable (no readable open interest in any expiry)\n")
            return "".join(lines)
        chain = chains[target_exp]
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        mp_low, mp_high = proxy_price * 0.92, proxy_price * 1.08
        calls_mp = calls[(calls["strike"] >= mp_low) & (calls["strike"] <= mp_high)].copy()
        puts_mp = puts[(puts["strike"] >= mp_low) & (puts["strike"] <= mp_high)].copy()

        calls_mp["dist"] = (calls_mp["strike"] - proxy_price).abs()
        puts_mp["dist"] = (puts_mp["strike"] - proxy_price).abs()
        atm_c_iv = float(calls_mp.sort_values("dist").iloc[0]["impliedVolatility"]) if not calls_mp.empty else 0.0
        atm_p_iv = float(puts_mp.sort_values("dist").iloc[0]["impliedVolatility"]) if not puts_mp.empty else 0.0
        atm_iv = (atm_c_iv + atm_p_iv) / 2 if (atm_c_iv > 0 and atm_p_iv > 0) else max(atm_c_iv, atm_p_iv)

        otm_put_df = puts_mp[puts_mp["strike"] <= proxy_price * 0.97].sort_values("strike", ascending=False)
        otm_call_df = calls_mp[calls_mp["strike"] >= proxy_price * 1.03].sort_values("strike", ascending=True)
        put_wing_iv = float(otm_put_df.iloc[0]["impliedVolatility"]) if not otm_put_df.empty else atm_p_iv
        call_wing_iv = float(otm_call_df.iloc[0]["impliedVolatility"]) if not otm_call_df.empty else atm_c_iv
        iv_skew = (put_wing_iv - call_wing_iv) * 100

        has_iv = atm_iv > 0.01
        eff_iv = atm_iv if has_iv else 0.20  # fallback ใช้เฉพาะ Expected Move และต้องติดป้าย Est.
        daily_1sd = fut_price * eff_iv * math.sqrt(1 / 252)

        band_pct = min(max((1.5 * daily_1sd) / fut_price, 0.025), 0.05)
        dt_low, dt_high = proxy_price * (1 - band_pct), proxy_price * (1 + band_pct)

        calls_res = calls[(calls["strike"] >= proxy_price) & (calls["strike"] <= dt_high)].copy()
        puts_sup = puts[(puts["strike"] <= proxy_price) & (puts["strike"] >= dt_low)].copy()
        if calls_res.empty:
            calls_res = calls[calls["strike"] >= proxy_price].copy()
        if puts_sup.empty:
            puts_sup = puts[puts["strike"] <= proxy_price].copy()

        total_call_oi = int(calls["openInterest"].fillna(0).sum())
        total_put_oi = int(puts["openInterest"].fillna(0).sum())
        pc_oi_ratio = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        total_call_vol = int(calls["volume"].fillna(0).sum())
        total_put_vol = int(puts["volume"].fillna(0).sum())
        pc_vol_ratio = (total_put_vol / total_call_vol) if total_call_vol > 0 else 0.0

        # ถ้า provider ส่ง OI = 0 ทั้ง chain (พบบ่อยกับ yfinance นอกเวลา) ข้ามทุกอย่างที่พึ่ง OI
        # เพื่อไม่ให้ได้ Max Pain / GEX / OI change ที่เป็นขยะ และไม่เซฟ snapshot ว่างลงประวัติ
        oi_ok = (total_call_oi + total_put_oi) > 0

        mp_fut = None
        mp_note = None
        net_gex, flip_fut, n_exp = None, None, 0
        entry = None
        if oi_ok:
            # Max Pain: ใช้ทั้ง chain ของ expiry หลัก (ไม่ตัดกรอบ ±8%) เพื่อให้ตรงกับนิยามมาตรฐาน
            mp_proxy = calculate_max_pain(calls, puts)
            mp_fut = (mp_proxy * ratio) if mp_proxy else None
            # Sanity check: ถ้า OI บาง/กระจุกที่ปีกสุดขอบ Max Pain จะหลุดไปไกลจากราคามาก -> ไม่น่าเชื่อถือ
            if mp_fut and abs(mp_fut / fut_price - 1) > 0.10:
                mp_note = f"N/A (computed {mp_fut:,.1f} is >10% from price - thin/skewed OI, unreliable)"
                mp_fut = None

            # Estimated GEX & Gamma Flip (รวมหลาย expiry) — ต้องมี IV จริง ไม่ใช้ fallback
            if has_iv:
                net_gex, flip_fut, n_exp = estimate_gex_and_flip(proxy_price, chains, eff_iv, ratio, mp_low, mp_high)

            # OI snapshots (เก็บทุก expiry ที่ดึงมา แยกตาม expiry)
            for exp, ch in chains.items():
                update_snapshot(hist, symbol, exp, build_snapshot(ch, today_str))
            entry = hist["data"][symbol][target_exp]

        top_calls = calls_res.sort_values(by="openInterest", ascending=False).head(3)
        top_puts = puts_sup.sort_values(by="openInterest", ascending=False).head(3)

        call_walls = [
            f"{row['strike']*ratio:,.1f} ({int(row['openInterest']):,})"
            for _, row in top_calls.iterrows()
            if pd.notna(row["openInterest"]) and row["openInterest"] > 0
        ]
        put_walls = [
            f"{row['strike']*ratio:,.1f} ({int(row['openInterest']):,})"
            for _, row in top_puts.iterrows()
            if pd.notna(row["openInterest"]) and row["openInterest"] > 0
        ]

        lines.append(f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x) | Primary Expiry: {target_exp}\n")
        if has_iv:
            lines.append(f"  - ATM Implied Volatility (IV): {eff_iv * 100:.2f}% | Wing Skew (Put-Call): {iv_skew:+.2f}%\n")
        else:
            lines.append(f"  - ATM Implied Volatility (IV): Unavailable | Wing Skew: N/A | Est. fallback IV {eff_iv * 100:.0f}% used for Expected Move only\n")

        if not oi_ok:
            lines.append("  - Options OI Unavailable (provider returned zero open interest): GEX / Max Pain / OI Change skipped\n")
        elif net_gex is not None:
            gex_m = net_gex / 1e6
            if abs(gex_m) < 0.005:
                gex_m = 0.0  # กัน "$-0.00M"
            if gex_m == 0.0:
                regime = "NEUTRAL (~0 GEX | Near Flip)"
            elif gex_m > 0:
                regime = "POSITIVE (+GEX | Mean Reversion / Pinning)"
            else:
                regime = "NEGATIVE (-GEX | High Volatility / Trend)"
            flip_str = f"{flip_fut:,.1f}" if flip_fut else "Outside ±8% range"
            lines.append(
                f"  - Est. Dealer GEX (BS model, ETF proxy, {n_exp} expiries aggregated; "
                f"assumes dealers long calls / short puts): ${gex_m:+,.2f}M per 1% | Regime: {regime}\n"
            )
            lines.append(f"  - Est. Gamma Flip Level (Futures Eq.): {flip_str}\n")
        elif not has_iv:
            lines.append("  - Est. Dealer GEX: Unavailable (no valid IV from provider)\n")
        move_tag = "1D from IV" if has_iv else "1D, Est. from fallback IV - no live IV"
        lines.append(f"  - Options Expected Move ({move_tag}):\n")
        lines.append(f"    * 1SD (±{daily_1sd:,.2f}): {fut_price - daily_1sd:,.2f} — {fut_price + daily_1sd:,.2f}\n")
        lines.append(f"    * 2SD (±{daily_1sd*2:,.2f}): {fut_price - daily_1sd*2:,.2f} — {fut_price + daily_1sd*2:,.2f}\n")
        lines.append(f"    * 3SD (±{daily_1sd*3:,.2f}): {fut_price - daily_1sd*3:,.2f} — {fut_price + daily_1sd*3:,.2f}\n")
        lines.append(f"  - Options Open Interest: Call OI {total_call_oi:,} | Put OI {total_put_oi:,} | P/C OI Ratio: {pc_oi_ratio:.2f}\n")
        if entry is not None:
            lines.append(build_oi_change_lines(entry, ratio, mp_low, mp_high, today_str))
        lines.append(f"  - Options Intraday Volume: Call Vol {total_call_vol:,} | Put Vol {total_put_vol:,} | P/C Vol Ratio: {pc_vol_ratio:.2f}\n")
        if mp_fut:
            lines.append(f"  - Options Max Pain (Price Magnet, full chain {target_exp}): {mp_fut:,.1f}\n")
        elif mp_note:
            lines.append(f"  - Options Max Pain (full chain {target_exp}): {mp_note}\n")
        lines.append(f"  - Call Walls / Resistance (+{band_pct*100:.1f}%): {', '.join(call_walls) if call_walls else 'N/A'}\n")
        lines.append(f"  - Put Walls / Support (-{band_pct*100:.1f}%): {', '.join(put_walls) if put_walls else 'N/A'}\n")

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
        res = requests.get(cfg["cftc_url"], params=params, timeout=20)
        res.raise_for_status()
        data = res.json()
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

        # COT เป็นตำแหน่ง ณ วันอังคาร ประกาศวันศุกร์ -> แสดงอายุข้อมูลให้เห็นชัด
        age_str = ""
        try:
            age = (datetime.datetime.now(datetime.timezone.utc).date()
                   - datetime.date.fromisoformat(report_date)).days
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
    today_str = now_bkk.strftime("%Y-%m-%d")

    hist = load_oi_history()
    prune_history(hist, datetime.datetime.now(datetime.timezone.utc).date())

    bar = "=" * 72
    output = [
        bar + "\n",
        "SMARTART INSTITUTIONAL DATA FEED v7 (MACRO + NEWS + GEX + OI CHG + COT)\n",
        f"Last Updated: {now_str}\n",
        bar + "\n\n",
        fetch_macro_context(),
        fetch_usd_high_impact_news(bkk_tz),
    ]

    for symbol, cfg in ASSETS.items():
        output.append(f"=== {symbol} ({cfg['name']}) ===\n")
        output.append(fetch_futures_and_options(symbol, cfg, hist, today_str))
        output.append(fetch_cot(cfg))
        output.append("\n")

    save_oi_history(hist)

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.write("".join(output))


if __name__ == "__main__":
    main()
