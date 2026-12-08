import datetime
import json
import math
import os
import requests
import pandas as pd
import yfinance as yf

HISTORY_FILE = "oi_history.json"
RISK_FREE_RATE = 0.045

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


def load_oi_history(today_str):
    if not os.path.exists(HISTORY_FILE):
        return {"date": today_str, "prev_date": None, "current": {}, "previous": {}}
    try:
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            hist = json.load(f)
        if hist.get("date") != today_str:
            return {
                "date": today_str,
                "prev_date": hist.get("date"),
                "current": {},
                "previous": hist.get("current", {}),
            }
        return hist
    except Exception:
        return {"date": today_str, "prev_date": None, "current": {}, "previous": {}}


def save_oi_history(hist):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(hist, f, indent=2)


def clean_zero(val, eps=0.005):
    return 0.0 if abs(val) < eps else val


def bs_gamma(spot, strike, t_years, iv, r=RISK_FREE_RATE):
    if spot <= 0 or strike <= 0 or t_years <= 0 or iv <= 0.005:
        return 0.0
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r + 0.5 * iv * iv) * t_years) / (iv * sqrt_t)
    nd1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2.0 * math.pi)
    return nd1 / (spot * iv * sqrt_t)


def compute_net_gex(spot, calls_df, puts_df, t_years, fallback_iv):
    """คำนวณ Dealer Net GEX ($ ต่อการขยับ 1% ของราคาอ้างอิง)"""
    total_gex = 0.0
    for _, row in calls_df.iterrows():
        oi = row.get("openInterest", 0)
        if pd.isna(oi) or oi <= 0:
            continue
        iv = row.get("impliedVolatility", fallback_iv)
        iv = float(iv) if (pd.notna(iv) and 0.05 <= float(iv) <= 3.0) else fallback_iv
        g = bs_gamma(spot, float(row["strike"]), t_years, iv)
        total_gex += g * float(oi) * 100.0 * spot * spot * 0.01

    for _, row in puts_df.iterrows():
        oi = row.get("openInterest", 0)
        if pd.isna(oi) or oi <= 0:
            continue
        iv = row.get("impliedVolatility", fallback_iv)
        iv = float(iv) if (pd.notna(iv) and 0.05 <= float(iv) <= 3.0) else fallback_iv
        g = bs_gamma(spot, float(row["strike"]), t_years, iv)
        total_gex -= g * float(oi) * 100.0 * spot * spot * 0.01

    return total_gex


def estimate_gex_and_flip(proxy_price, calls_df, puts_df, target_exp, fallback_iv, ratio):
    try:
        exp_date = datetime.datetime.strptime(target_exp, "%Y-%m-%d").date()
        today_utc = datetime.datetime.now(datetime.timezone.utc).date()
        dte_days = max((exp_date - today_utc).days, 0.5)
        t_years = dte_days / 365.0

        spot_gex = compute_net_gex(proxy_price, calls_df, puts_df, t_years, fallback_iv)

        steps = 64
        low_s, high_s = proxy_price * 0.92, proxy_price * 1.08
        step_size = (high_s - low_s) / steps
        grid_prices = [low_s + i * step_size for i in range(steps + 1)]
        grid_gex = [compute_net_gex(s, calls_df, puts_df, t_years, fallback_iv) for s in grid_prices]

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

        return spot_gex, flip_fut
    except Exception:
        return None, None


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
            chg = clean_zero(last_p - prev_p, 0.005)
            chg_pct = clean_zero((chg / prev_p) * 100 if prev_p else 0.0, 0.005)
            u = cfg["unit"]
            lines.append(f"  - {label}: {last_p:,.2f}{u} ({chg:+.2f}{u} / {chg_pct:+.2f}%)\n")
        except Exception as e:
            lines.append(f"  - {label}: Error ({e})\n")
    lines.append("\n")
    return "".join(lines)


def fetch_usd_high_impact_news(bkk_tz):
    lines = ["=== USD HIGH-IMPACT NEWS (TODAY & TOMORROW, UTC+7) ===\n"]
    try:
        url = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(url, headers=headers, timeout=15)
        res.raise_for_status()
        events = res.json()

        now_bkk = datetime.datetime.now(bkk_tz)
        today_date = now_bkk.date()
        tomorrow_date = today_date + datetime.timedelta(days=1)

        found = []
        for ev in events:
            if ev.get("country") != "USD" or ev.get("impact") != "High":
                continue
            raw_date = ev.get("date")
            if not raw_date:
                continue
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


def select_best_weekly_expiry(proxy):
    """
    เลือกวันหมดอายุที่มี Open Interest จริง (ไม่เลือก expiry ที่ OI รวมเป็น 0)
    โดยพิจารณา 8 วันหมดอายุแรกที่ใกล้ที่สุด และเลือกตัวที่มี OI สูงสุด (ถ้าใกล้วันหมดอายุมาก ให้เลือกตัวที่ OI สูงเด่น)
    """
    expiries = list(getattr(proxy, "options", []) or [])[:8]
    if not expiries:
        return None, None

    best_exp = None
    best_chain = None
    best_score = -1.0

    for idx, exp in enumerate(expiries):
        try:
            ch = proxy.option_chain(exp)
            calls = getattr(ch, "calls", None)
            puts = getattr(ch, "puts", None)
            if calls is None or puts is None or calls.empty or puts.empty:
                continue

            c_oi = float(calls["openInterest"].fillna(0).sum())
            p_oi = float(puts["openInterest"].fillna(0).sum())
            total_oi = c_oi + p_oi
            if total_oi <= 0:
                continue

            # ให้คะแนนจาก OI รวมและถ่วงน้ำหนักเล็กน้อยให้ไม่ไกลเกินไป
            proximity_weight = 1.0 / (1.0 + 0.15 * idx)
            score = total_oi * proximity_weight
            if score > best_score:
                best_score = score
                best_exp = exp
                best_chain = ch
        except Exception:
            continue

    return best_exp, best_chain


def build_oi_change_lines(symbol, target_exp, total_call_oi, total_put_oi, calls_mp, puts_mp, ratio, hist):
    cur_calls = {
        str(float(row["strike"])): int(row["openInterest"])
        for _, row in calls_mp.iterrows()
        if pd.notna(row["openInterest"]) and row["openInterest"] > 0
    }
    cur_puts = {
        str(float(row["strike"])): int(row["openInterest"])
        for _, row in puts_mp.iterrows()
        if pd.notna(row["openInterest"]) and row["openInterest"] > 0
    }

    hist["current"][symbol] = {
        "expiry": target_exp,
        "call_oi": total_call_oi,
        "put_oi": total_put_oi,
        "calls": cur_calls,
        "puts": cur_puts,
    }

    prev_data = hist.get("previous", {}).get(symbol)
    prev_date = hist.get("prev_date")
    if not prev_data or prev_data.get("expiry") != target_exp:
        return "  - Daily OI Change: Baseline saved today (comparison active next trading day)\n"

    d_call = total_call_oi - prev_data.get("call_oi", 0)
    d_put = total_put_oi - prev_data.get("put_oi", 0)

    prev_calls = prev_data.get("calls", {})
    prev_puts = prev_data.get("puts", {})

    call_diffs = [(float(k), v - prev_calls.get(k, 0)) for k, v in cur_calls.items()]
    put_diffs = [(float(k), v - prev_puts.get(k, 0)) for k, v in cur_puts.items()]

    top_call_add = max(call_diffs, key=lambda x: x[1]) if call_diffs else None
    top_put_add = max(put_diffs, key=lambda x: x[1]) if put_diffs else None

    extras = []
    if top_call_add and top_call_add[1] > 0:
        extras.append(f"Top Call Add: {top_call_add[0]*ratio:,.1f} ({top_call_add[1]:+,})")
    if top_put_add and top_put_add[1] > 0:
        extras.append(f"Top Put Add: {top_put_add[0]*ratio:,.1f} ({top_put_add[1]:+,})")

    extra_str = f" | {' | '.join(extras)}" if extras else ""
    return f"  - Daily OI Change (vs {prev_date}): Call {d_call:+,} | Put {d_put:+,}{extra_str}\n"


def fetch_futures_and_options(symbol, cfg, hist):
    lines = []
    try:
        fut_price, prev_close = get_last_two_closes(cfg["futures_ticker"])
        if fut_price is None:
            return "  - Futures Price: Data unavailable\n"
        chg = clean_zero(fut_price - prev_close, 0.005)
        chg_pct = clean_zero((chg / prev_close) * 100 if prev_close else 0.0, 0.005)
        lines.append(f"  - Last Futures Price: {fut_price:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n")

        proxy = yf.Ticker(cfg["opt_proxy"])
        proxy_hist = proxy.history(period="5d")
        if proxy_hist.empty or not getattr(proxy, "options", None):
            lines.append("  - Options Data: Unavailable\n")
            return "".join(lines)

        proxy_price = float(proxy_hist["Close"].dropna().iloc[-1])
        ratio = fut_price / proxy_price

        target_exp, chain = select_best_weekly_expiry(proxy)
        if not target_exp or chain is None:
            lines.append(f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x) | Primary Expiry: N/A\n")
            lines.append("  - Options Chain Status: Unavailable / Zero OI across expiries (skipped synthetic IV/GEX)\n")
            return "".join(lines)

        calls = chain.calls.copy()
        puts = chain.puts.copy()

        total_call_oi = int(calls["openInterest"].fillna(0).sum())
        total_put_oi = int(puts["openInterest"].fillna(0).sum())
        if (total_call_oi + total_put_oi) <= 0:
            lines.append(f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x) | Primary Expiry: {target_exp}\n")
            lines.append("  - Options Chain Status: Zero Open Interest (skipped synthetic IV/GEX)\n")
            return "".join(lines)

        mp_low, mp_high = proxy_price * 0.92, proxy_price * 1.08
        calls_mp = calls[(calls["strike"] >= mp_low) & (calls["strike"] <= mp_high)].copy()
        puts_mp = puts[(puts["strike"] >= mp_low) & (puts["strike"] <= mp_high)].copy()

        calls_mp["dist"] = (calls_mp["strike"] - proxy_price).abs()
        puts_mp["dist"] = (puts_mp["strike"] - proxy_price).abs()

        valid_c = calls_mp[calls_mp["impliedVolatility"].fillna(0) > 0.01].sort_values("dist")
        valid_p = puts_mp[puts_mp["impliedVolatility"].fillna(0) > 0.01].sort_values("dist")

        atm_c_iv = float(valid_c.iloc[0]["impliedVolatility"]) if not valid_c.empty else 0.0
        atm_p_iv = float(valid_p.iloc[0]["impliedVolatility"]) if not valid_p.empty else 0.0
        atm_iv = (atm_c_iv + atm_p_iv) / 2 if (atm_c_iv > 0 and atm_p_iv > 0) else max(atm_c_iv, atm_p_iv)

        otm_put_df = puts_mp[(puts_mp["strike"] <= proxy_price * 0.97) & (puts_mp["impliedVolatility"].fillna(0) > 0.01)].sort_values("strike", ascending=False)
        otm_call_df = calls_mp[(calls_mp["strike"] >= proxy_price * 1.03) & (calls_mp["impliedVolatility"].fillna(0) > 0.01)].sort_values("strike", ascending=True)
        put_wing_iv = float(otm_put_df.iloc[0]["impliedVolatility"]) if not otm_put_df.empty else atm_p_iv
        call_wing_iv = float(otm_call_df.iloc[0]["impliedVolatility"]) if not otm_call_df.empty else atm_c_iv
        iv_skew = clean_zero((put_wing_iv - call_wing_iv) * 100, 0.005) if (atm_iv > 0) else 0.0

        has_real_iv = atm_iv > 0.01
        eff_iv = atm_iv if has_real_iv else 0.25
        daily_1sd = fut_price * eff_iv * math.sqrt(1 / 252)

        band_pct = min(max((1.5 * daily_1sd) / fut_price, 0.025), 0.05)
        dt_low, dt_high = proxy_price * (1 - band_pct), proxy_price * (1 + band_pct)

        calls_res = calls[(calls["strike"] >= proxy_price) & (calls["strike"] <= dt_high)].copy()
        puts_sup = puts[(puts["strike"] <= proxy_price) & (puts["strike"] >= dt_low)].copy()
        if calls_res.empty:
            calls_res = calls[calls["strike"] >= proxy_price].copy()
        if puts_sup.empty:
            puts_sup = puts[puts["strike"] <= proxy_price].copy()

        pc_oi_ratio = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        total_call_vol = int(calls["volume"].fillna(0).sum())
        total_put_vol = int(puts["volume"].fillna(0).sum())
        pc_vol_ratio = (total_put_vol / total_call_vol) if total_call_vol > 0 else 0.0

        mp_proxy = calculate_max_pain(calls_mp, puts_mp)
        mp_fut = (mp_proxy * ratio) if mp_proxy else None

        net_gex, flip_fut = estimate_gex_and_flip(proxy_price, calls_mp, puts_mp, target_exp, eff_iv, ratio)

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

        iv_label = f"{eff_iv * 100:.2f}%" if has_real_iv else f"~{eff_iv * 100:.2f}% (Est.)"
        lines.append(f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x) | Primary Expiry: {target_exp}\n")
        lines.append(f"  - ATM Implied Volatility (IV): {iv_label} | Wing Skew (Put-Call): {iv_skew:+.2f}%\n")
        if net_gex is not None:
            gex_m = clean_zero(net_gex / 1e6, 0.005)
            if gex_m > 0:
                regime = "POSITIVE (+GEX | Mean Reversion / Pinning)"
            elif gex_m < 0:
                regime = "NEGATIVE (-GEX | High Volatility / Trend)"
            else:
                regime = "NEUTRAL (0.00M / Flat GEX)"
            flip_str = f"{flip_fut:,.1f}" if flip_fut else "Outside ±8% range"
            lines.append(f"  - Est. Dealer GEX (BS Model): ${gex_m:+,.2f}M per 1% | Regime: {regime}\n")
            lines.append(f"  - Est. Gamma Flip Level (Futures Eq.): {flip_str}\n")
        lines.append("  - Options Expected Move (1D from IV):\n")
        lines.append(f"    * 1SD (±{daily_1sd:,.2f}): {fut_price - daily_1sd:,.2f} — {fut_price + daily_1sd:,.2f}\n")
        lines.append(f"    * 2SD (±{daily_1sd*2:,.2f}): {fut_price - daily_1sd*2:,.2f} — {fut_price + daily_1sd*2:,.2f}\n")
        lines.append(f"    * 3SD (±{daily_1sd*3:,.2f}): {fut_price - daily_1sd*3:,.2f} — {fut_price + daily_1sd*3:,.2f}\n")
        lines.append(f"  - Options Open Interest: Call OI {total_call_oi:,} | Put OI {total_put_oi:,} | P/C OI Ratio: {pc_oi_ratio:.2f}\n")
        lines.append(build_oi_change_lines(symbol, target_exp, total_call_oi, total_put_oi, calls_mp, puts_mp, ratio, hist))
        lines.append(f"  - Options Intraday Volume: Call Vol {total_call_vol:,} | Put Vol {total_put_vol:,} | P/C Vol Ratio: {pc_vol_ratio:.2f}\n")
        if mp_fut:
            lines.append(f"  - Options Max Pain (Price Magnet): {mp_fut:,.1f}\n")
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

        return (
            f"  - COT Report Date: {report_date} | Total Futures OI: {oi_all:,}\n"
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

    hist = load_oi_history(today_str)

    output = [
        "========================================================================",
        "SMARTART INSTITUTIONAL DATA FEED v6 (MACRO + NEWS + GEX + OI CHG + COT)",
        f"Last Updated: {now_str}",
        "========================================================================\n",
        fetch_macro_context(),
        fetch_usd_high_impact_news(bkk_tz),
    ]

    for symbol, cfg in ASSETS.items():
        output.append(f"=== {symbol} ({cfg['name']}) ===\n")
        output.append(fetch_futures_and_options(symbol, cfg, hist))
        output.append(fetch_cot(cfg))
        output.append("\n")

    save_oi_history(hist)

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.writelines(output)


if __name__ == "__main__":
    main()
