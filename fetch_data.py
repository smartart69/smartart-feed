import datetime
import math
import requests
import yfinance as yf

# 1. ตั้งค่าดึงข้อมูล COT จาก CFTC API
CFTC_ENDPOINTS = {
    "GC": {
        "url": "https://publicreporting.cftc.gov/resource/72hh-3qpy.json",
        "code": "088691",
        "name": "GOLD - COMEX",
        "ticker": "GC=F",
        "group": "Managed Money",
        "long_col": "m_money_positions_long_all",
        "short_col": "m_money_positions_short_all",
        "spread_col": "m_money_positions_spread_all",
        "chg_long_col": "change_in_m_money_long_all",
        "chg_short_col": "change_in_m_money_short_all",
    },
    "ES": {
        "url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "code": "13874A",
        "name": "E-MINI S&P 500 - CME",
        "ticker": "ES=F",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
    "NQ": {
        "url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "code": "209742",
        "name": "NASDAQ MINI - CME",
        "ticker": "NQ=F",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
    "YM": {
        "url": "https://publicreporting.cftc.gov/resource/gpe5-46if.json",
        "code": "124603",
        "name": "DJIA MINI - CBOT",
        "ticker": "YM=F",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
}


def fetch_market_and_em(ticker):
    try:
        df = yf.download(ticker, period="30d", interval="1d", progress=False)
        if df.empty or len(df) < 5:
            return "  - Market Price & Expected Move: Data unavailable\n"

        close_series = df["Close"].squeeze().dropna()
        last_price = float(close_series.iloc[-1])
        prev_close = float(close_series.iloc[-2])
        chg = last_price - prev_close
        chg_pct = (chg / prev_close) * 100

        # คำนวณ Annualized Realized Volatility (20 วัน) เพื่อสร้างกรอบ Expected Move 1 วัน (1 DTE)
        returns = close_series.pct_change().dropna().tail(20)
        ann_vol = float(returns.std() * math.sqrt(252))
        daily_1sd = last_price * ann_vol * math.sqrt(1 / 252)

        em_1sd_low, em_1sd_high = last_price - daily_1sd, last_price + daily_1sd
        em_2sd_low, em_2sd_high = last_price - (2 * daily_1sd), last_price + (2 * daily_1sd)
        em_3sd_low, em_3sd_high = last_price - (3 * daily_1sd), last_price + (3 * daily_1sd)

        return (
            f"  - Last Futures Price: {last_price:,.2f} ({chg:+.2f} / {chg_pct:+.2f}%)\n"
            f"  - 20D Annualized Volatility: {ann_vol * 100:.2f}%\n"
            f"  - Daily Expected Move (1D):\n"
            f"    * 1SD (±{daily_1sd:,.2f}): {em_1sd_low:,.2f} — {em_1sd_high:,.2f}\n"
            f"    * 2SD (±{daily_1sd*2:,.2f}): {em_2sd_low:,.2f} — {em_2sd_high:,.2f}\n"
            f"    * 3SD (±{daily_1sd*3:,.2f}): {em_3sd_low:,.2f} — {em_3sd_high:,.2f}\n"
        )
    except Exception as e:
        return f"  - Market Price & Expected Move Error: {e}\n"


def fetch_cot(cfg):
    try:
        params = {
            "cftc_contract_market_code": cfg["code"],
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": 1,
        }
        res = requests.get(cfg["url"], params=params, timeout=20)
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
        "====================================================",
        "SMARTART INSTITUTIONAL DATA FEED (COT & EXPECTED MOVE)",
        f"Last Updated: {now_bkk}",
        "====================================================\n",
    ]

    for symbol, cfg in CFTC_ENDPOINTS.items():
        output.append(f"=== {symbol} ({cfg['name']}) ===\n")
        output.append(fetch_market_and_em(cfg["ticker"]))
        output.append(fetch_cot(cfg))
        output.append("\n")

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.writelines(output)


if __name__ == "__main__":
    main()
