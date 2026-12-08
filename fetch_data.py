import datetime
import math
import requests
import pandas as pd
import yfinance as yf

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


def fetch_futures_and_options(cfg):
    lines = []
    try:
        # 1. ดึงราคา Futures ล่าสุด
        fut_df = yf.download(cfg["futures_ticker"], period="5d", interval="1d", progress=False)
        if fut_df.empty:
            return "  - Futures Price: Data unavailable\n"
        fut_close = fut_df["Close"].squeeze().dropna()
        fut_price = float(fut_close.iloc[-1])
        prev_close = float(fut_close.iloc[-2]) if len(fut_close) >= 2 else fut_price
        chg = fut_price - prev_close
        chg_pct = (chg / prev_close) * 100 if prev_close else 0.0
        lines.append(f"  - Last Futures Price: {fut_price:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n")

        # 2. ดึงข้อมูล Options Chain จาก ETF ตัวแทน
        proxy = yf.Ticker(cfg["opt_proxy"])
        proxy_hist = proxy.history(period="5d")
        if proxy_hist.empty or not proxy.options:
            lines.append("  - Options Data: Unavailable\n")
            return "".join(lines)

        proxy_price = float(proxy_hist["Close"].dropna().iloc[-1])
        ratio = fut_price / proxy_price  # อัตราส่วนแปลงราคา ETF -> Futures

        # เลือกวันหมดอายุใกล้สุด (หรือถัดไปหากวันหมดอายุตรงกับวันนี้และตลาดปิดแล้ว)
        expiries = proxy.options
        target_exp = expiries[0]
        chain = proxy.option_chain(target_exp)
        calls = chain.calls.copy()
        puts = chain.puts.copy()

        # กรองเฉพาะ Strike รอบราคาปัจจุบัน ±15% เพื่อตัด Noise
        low_bound, high_bound = proxy_price * 0.85, proxy_price * 1.15
        calls_near = calls[(calls["strike"] >= low_bound) & (calls["strike"] <= high_bound)].copy()
        puts_near = puts[(puts["strike"] >= low_bound) & (puts["strike"] <= high_bound)].copy()

        # คำนวณ OI และ Volume รวม
        total_call_oi = int(calls["openInterest"].fillna(0).sum())
        total_put_oi = int(puts["openInterest"].fillna(0).sum())
        pc_oi_ratio = (total_put_oi / total_call_oi) if total_call_oi > 0 else 0.0

        total_call_vol = int(calls["volume"].fillna(0).sum())
        total_put_vol = int(puts["volume"].fillna(0).sum())
        pc_vol_ratio = (total_put_vol / total_call_vol) if total_call_vol > 0 else 0.0

        # คำนวณ Max Pain (แปลงเป็นระดับ Futures)
        mp_proxy = calculate_max_pain(calls_near, puts_near)
        mp_fut = (mp_proxy * ratio) if mp_proxy else None

        # Top 3 Call OI Strikes & Top 3 Put OI Strikes
        top_calls = calls_near.sort_values(by="openInterest", ascending=False).head(3)
        top_puts = puts_near.sort_values(by="openInterest", ascending=False).head(3)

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

        # คำนวณ ATM IV และ IV Skew (เทียบ OTM Put ~97% กับ OTM Call ~103%)
        calls_near["dist"] = (calls_near["strike"] - proxy_price).abs()
        puts_near["dist"] = (puts_near["strike"] - proxy_price).abs()
        atm_c_iv = float(calls_near.sort_values("dist").iloc[0]["impliedVolatility"]) if not calls_near.empty else 0.0
        atm_p_iv = float(puts_near.sort_values("dist").iloc[0]["impliedVolatility"]) if not puts_near.empty else 0.0
        atm_iv = (atm_c_iv + atm_p_iv) / 2 if (atm_c_iv > 0 and atm_p_iv > 0) else max(atm_c_iv, atm_p_iv)

        otm_put_df = puts_near[puts_near["strike"] <= proxy_price * 0.97].sort_values("strike", ascending=False)
        otm_call_df = calls_near[calls_near["strike"] >= proxy_price * 1.03].sort_values("strike", ascending=True)
        put_wing_iv = float(otm_put_df.iloc[0]["impliedVolatility"]) if not otm_put_df.empty else atm_p_iv
        call_wing_iv = float(otm_call_df.iloc[0]["impliedVolatility"]) if not otm_call_df.empty else atm_c_iv
        iv_skew = (put_wing_iv - call_wing_iv) * 100  # ค่าบวก = Put แพงกว่า Call (Bearish/Hedging skew)

        # คำนวณ Daily Expected Move (1D) จาก ATM Implied Volatility
        eff_iv = atm_iv if atm_iv > 0.01 else 0.20
        daily_1sd = fut_price * eff_iv * math.sqrt(1 / 252)

        lines.append(f"  - Options Proxy ({cfg['opt_proxy']} @ {proxy_price:.2f} | Ratio {ratio:.2f}x) | Expiry: {target_exp}\n")
        lines.append(f"  - ATM Implied Volatility (IV): {eff_iv * 100:.2f}% | Wing Skew (Put-Call): {iv_skew:+.2f}%\n")
        lines.append("  - Options Expected Move (1D from IV):\n")
        lines.append(f"    * 1SD (±{daily_1sd:,.2f}): {fut_price - daily_1sd:,.2f} — {fut_price + daily_1sd:,.2f}\n")
        lines.append(f"    * 2SD (±{daily_1sd*2:,.2f}): {fut_price - daily_1sd*2:,.2f} — {fut_price + daily_1sd*2:,.2f}\n")
        lines.append(f"    * 3SD (±{daily_1sd*3:,.2f}): {fut_price - daily_1sd*3:,.2f} — {fut_price + daily_1sd*3:,.2f}\n")
        lines.append(f"  - Options Open Interest: Call OI {total_call_oi:,} | Put OI {total_put_oi:,} | P/C OI Ratio: {pc_oi_ratio:.2f}\n")
        lines.append(f"  - Options Intraday Volume: Call Vol {total_call_vol:,} | Put Vol {total_put_vol:,} | P/C Vol Ratio: {pc_vol_ratio:.2f}\n")
        if mp_fut:
            lines.append(f"  - Options Max Pain (Price Magnet): {mp_fut:,.1f}\n")
        lines.append(f"  - Top Call OI Levels (Futures Eq.): {', '.join(call_walls) if call_walls else 'N/A'}\n")
        lines.append(f"  - Top Put OI Levels (Futures Eq.): {', '.join(put_walls) if put_walls else 'N/A'}\n")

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
        "=============================================================",
        "SMARTART INSTITUTIONAL DATA FEED (COT + OPTIONS + EXPECTED MOVE)",
        f"Last Updated: {now_bkk}",
        "=============================================================\n",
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
