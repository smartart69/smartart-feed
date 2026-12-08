import datetime
import math
import requests
import pandas as pd
import yfinance as yf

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


def fetch_usd_high_impact_news(bkk_tz):
    """ดึงปฏิทินข่าวกล่องแดงสหรัฐฯ (High Impact) ของวันนี้และพรุ่งนี้ (เวลาไทย UTC+7)"""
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
    """เลือกวันหมดอายุภายใน 4 รอบแรกที่มี Total OI สูงสุด (มักเป็นสัญญา Weekly วันศุกร์)"""
    expiries = proxy.options[:4]
    best_exp = expiries[0]
    best_chain = None
    best_oi = -1

    for exp in expiries:
        try:
            ch = proxy.option_chain(exp)
            total_oi = int(ch.calls["openInterest"].fillna(0).sum() + ch.puts["openInterest"].fillna(0).sum())
            if total_oi > best_oi:
                best_oi = total_oi
                best_exp = exp
                best_chain = ch
        except Exception:
            continue

    if best_chain is None:
        best_chain = proxy.option_chain(best_exp)
    return best_exp, best_chain


def fetch_futures_and_options(cfg):
    lines = []
    try:
        # 1. ราคา Futures ล่าสุด
        fut_price, prev_close = get_last_two_closes(cfg["futures_ticker"])
        if fut_price is None:
            return "  - Futures Price: Data unavailable\n"
        chg = fut_price - prev_close
        chg_pct = (chg / prev_close) * 100 if prev_close else 0.0
        lines.append(f"  - Last Futures Price: {fut_price:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n")

        # 2. ดึง Options Chain จาก ETF ตัวแทน
        proxy = yf.Ticker(cfg["opt_proxy"])
        proxy_hist = proxy.history(period="5d")
        if proxy_hist.empty or not proxy.options:
            lines.append("  - Options Data: Unavailable\n")
            return "".join(lines)

        proxy_price = float(proxy_hist["Close"].dropna().iloc[-1])
        ratio = fut_price / proxy_price

        target_exp, chain = select_best_weekly_expiry(proxy)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        # กรองช่วง ±8% สำหรับคำนวณ Max Pain และ IV
        mp_low, mp_high = proxy_price * 0.92, proxy_price * 1.08
        calls_mp = calls[(calls["strike"] >= mp_low) & (calls["strike"] <= mp_high)].copy()
        puts_mp = puts[(puts["strike"] >= mp_low) & (puts["strike"] <= mp_high)].copy()

        # คำนวณ ATM IV และ Wing Skew (OTM Put ~97% vs OTM Call ~103%)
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

        # คำนวณ Daily Expected Move (1D) จาก ATM IV
        eff_iv = atm_iv if atm_iv > 0.01 else 0.20
        daily_1sd = fut_price * eff_iv * math.sqrt(1 / 252)

        # กรอง Call Walls (เฉพาะแนวต้าน >= ราคาปัจจุบัน) และ Put Walls (เฉพาะแนวรับ <= ราคาปัจจุบัน)
        band_pct = min(max((1.5 * daily_1sd) / fut_price, 0.025), 0.05)
        dt_low, dt_high = proxy_price * (1 - band_pct), proxy_price * (1 + band_pct)

        calls_res = calls[(calls["strike"] >= proxy_price) & (calls["strike"] <= dt_high)].copy()
        puts_sup = puts[(puts["strike"] <= proxy_price) & (puts["strike"] >= dt_low)].copy()

        # Fallback หากในกรอบแคบไม่มี Strike
        if calls_res.empty:
            calls_res = calls[calls["strike"] >= proxy_price].copy()
        if puts_sup.empty:
            puts_sup = puts[puts["strike"] <= proxy_price].copy()

        # OI & Volume รวมทั้ง Expiry
        total_call_oi = int(calls["openInterest"].fillna(0).sum())
        total_put_oi = int(puts["openInterest"].fillna(0).sum())
        pc_oi_ratio = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        total_call_vol = int(calls["volume"].fillna(0).sum())
        total_put_vol = int(puts["volume"].fillna(0).sum())
        pc_vol_ratio = (total_put_vol / total_call_vol) if total_call_vol > 0 else 0.0

        # Max Pain (Price Magnet)
        mp_proxy = calculate_max_pain(calls_mp, puts_mp)
        mp_fut = (mp_proxy * ratio) if mp_proxy else None

        # Top 3 Call Resistance & Put Support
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
        lines.append(f"  - ATM Implied Volatility (IV): {eff_iv * 100:.2f}% | Wing Skew (Put-Call): {iv_skew:+.2f}%\n")
        lines.append("  - Options Expected Move (1D from IV):\n")
        lines.append(f"    * 1SD (±{daily_1sd:,.2f}): {fut_price - daily_1sd:,.2f} — {fut_price + daily_1sd:,.2f}\n")
        lines.append(f"    * 2SD (±{daily_1sd*2:,.2f}): {fut_price - daily_1sd*2:,.2f} — {fut_price + daily_1sd*2:,.2f}\n")
        lines.append(f"    * 3SD (±{daily_1sd*3:,.2f}): {fut_price - daily_1sd*3:,.2f} — {fut_price + daily_1sd*3:,.2f}\n")
        lines.append(f"  - Options Open Interest: Call OI {total_call_oi:,} | Put OI {total_put_oi:,} | P/C OI Ratio: {pc_oi_ratio:.2f}\n")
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
    now_bkk = datetime.datetime.now(bkk_tz).strftime("%Y-%m-%d %H:%M:%S UTC+7")

    output = [
        "======================================================================",
        "SMARTART INSTITUTIONAL DATA FEED v5 (MACRO + NEWS + OPTIONS + COT)",
        f"Last Updated: {now_bkk}",
        "======================================================================\n",
        fetch_macro_context(),
        fetch_usd_high_impact_news(bkk_tz),
    ]

    for symbol, cfg in ASSETS.items():
        output.append(f"=== {symbol} ({cfg['name']}) ===\n")
        output.append(fetch_futures_and_options(cfg))
        output.append(fetch_cot(cfg))
        output.append("\n")

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.writelines(output)


if __name__ == "__main__":
    main()
