import datetime
import requests

# รหัสสินค้าในฐานข้อมูล CFTC Disaggregated (GC) และ Traders in Financial Futures (ES, NQ, YM)
CFTC_ENDPOINTS = {
    "GC": {
        "url": "https://publicreporting.cftc.gov/resource/72hh-3qpy.json",
        "code": "088691",
        "name": "GOLD - COMMODITY EXCHANGE INC.",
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
        "name": "E-MINI S&P 500 - CHICAGO MERCANTILE EXCHANGE",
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
        "name": "NASDAQ MINI - CHICAGO MERCANTILE EXCHANGE",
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
        "name": "DJIA Consolidated - CHICAGO BOARD OF TRADE",
        "group": "Leveraged Funds",
        "long_col": "lev_money_positions_long",
        "short_col": "lev_money_positions_short",
        "spread_col": "lev_money_positions_spread",
        "chg_long_col": "change_in_lev_money_long",
        "chg_short_col": "change_in_lev_money_short",
    },
}


def fetch_cot(symbol, cfg):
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
            return f"[{symbol}] COT Data: Not found\n"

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
            f"=== {symbol} ({cfg['name']}) ===\n"
            f"- COT Report Date: {report_date} | Total Futures OI: {oi_all:,}\n"
            f"- {cfg['group']} Long: {long_pos:,} ({chg_long:+,}) | Short: {short_pos:,} ({chg_short:+,})\n"
            f"- {cfg['group']} Net Position: {net_pos:+,} | Spread: {spread_pos:,}\n\n"
        )
    except Exception as e:
        return f"[{symbol}] Error fetching COT: {e}\n\n"


def main():
    bkk_tz = datetime.timezone(datetime.timedelta(hours=7))
    now_bkk = datetime.datetime.now(bkk_tz).strftime("%Y-%m-%d %H:%M:%S UTC+7")

    output = [
        "====================================================",
        "SMARTART INSTITUTIONAL DATA FEED (COT & MARKET DATA)",
        f"Last Updated: {now_bkk}",
        "====================================================\n",
    ]

    for symbol, cfg in CFTC_ENDPOINTS.items():
        output.append(fetch_cot(symbol, cfg))

    with open("latest_data.txt", "w", encoding="utf-8") as f:
        f.writelines(output)


if __name__ == "__main__":
    main()
