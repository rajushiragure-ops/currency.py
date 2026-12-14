import calendar
import datetime
import hashlib
import hmac
import json
import os
import time
import pytz
import requests
import yfinance as yf
import mplfinance as mpf
import pandas as pd

IST = pytz.timezone("Asia/Kolkata")

TIMEFRAMES = ["3m", "5m", "15m", "1h"]

SYMBOLS = [
    "BTC-USD",
    "ETH-USD",
    "SOL-USD",
    "BNB-USD",
    "XRP-USD",
]

DELTA_SYMBOL_MAP = {
    "BTC-USD": "BTCUSD",
    "ETH-USD": "ETHUSD",
    "SOL-USD": "SOLUSD",
    "BNB-USD": "BNBUSD",
    "XRP-USD": "XRPUSD",
}

YFINANCE_PERIOD_MAP = {
    "3m": "5d",
    "5m": "5d",
    "15m": "10d",
    "1h": "1mo",
}

JOURNAL_DIR = "journals"
CHART_DIR = os.path.join(JOURNAL_DIR, "charts")
STATE_FILE = os.path.join(JOURNAL_DIR, "report_state.json")
DRY_RUN_LOG = os.path.join(JOURNAL_DIR, "dry_run_orders.json")

# 1–2 ದಿನ Dry Run ಮಾಡಲು ಇವುಗಳನ್ನು ಹೀಗೆಯೇ ಇಡಿ:
DRY_RUN_MODE = True          # True = ಡ್ರೈ ರನ್ ಮಾತ್ರ
ENABLE_LIVE_TRADING = False  # ಲೈವ್ ಆರ್ಡರ್ ಹಾಕಲು ಮಾತ್ರ True ಮಾಡಿ

DELTA_BASE_URL = os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange").strip()
DELTA_API_KEY = os.getenv("DELTA_API_KEY", "").strip()
DELTA_API_SECRET = os.getenv("DELTA_API_SECRET", "").strip()
ORDER_SIZE = int(os.getenv("DELTA_ORDER_SIZE", "1"))

CANDLE_COUNT = 18

SL_PCT = 0.005       # 0.50% Stop Loss
TP1_PCT = 0.010      # 1.00% Target 1
TP2_PCT = 0.015      # 1.50% Target 2

FIB_RATIOS = [0.0, 0.236, 0.382, 0.5, 0.618, 0.786, 1.0]


def now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def is_last_friday_of_month(dt: datetime.datetime) -> bool:
    if dt.weekday() != 4:
        return False
    last_day = calendar.monthrange(dt.year, dt.month)[1]
    return (dt.day + 7) > last_day


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("daily", "")
            data.setdefault("weekly", "")
            data.setdefault("monthly", "")
            data.setdefault("sent_signals", [])
            return data
    return {"daily": "", "weekly": "", "monthly": "", "sent_signals": []}


def save_state(state: dict) -> None:
    os.makedirs(JOURNAL_DIR, exist_ok=True)
    state["sent_signals"] = state.get("sent_signals", [])[-300:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def log_dry_run_order(dt: datetime.datetime, signal_info: dict, status_note: str) -> None:
    os.makedirs(JOURNAL_DIR, exist_ok=True)
    item = {
        "timestamp_ist": dt.strftime("%Y-%m-%d %H:%M:%S IST"),
        "mode": "DRY_RUN" if DRY_RUN_MODE else "LIVE_SIMULATION",
        "symbol": signal_info["symbol"],
        "timeframe": signal_info["timeframe"],
        "signal": signal_info["signal"],
        "entry": signal_info["entry"],
        "sl": signal_info["sl"],
        "tp1": signal_info["tp1"],
        "tp2": signal_info["tp2"],
        "fib_618": signal_info["fib_618"],
        "note": status_note,
    }
    existing = []
    if os.path.exists(DRY_RUN_LOG):
        with open(DRY_RUN_LOG, "r", encoding="utf-8") as f:
            existing = json.load(f)
    existing.append(item)
    with open(DRY_RUN_LOG, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2)


def _delta_signature(method: str, path: str, query_string: str, payload_str: str, timestamp: str) -> str:
    message = method.upper() + timestamp + path + query_string + payload_str
    return hmac.new(
        DELTA_API_SECRET.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def delta_request(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    query_string = ""
    if params:
        query_string = "?" + "&".join(f"{k}={v}" for k, v in params.items())
    payload_str = json.dumps(body, separators=(",", ":")) if body else ""
    timestamp = str(int(time.time()))

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "currency-scanner/1.0",
    }
    if DELTA_API_KEY and DELTA_API_SECRET:
        headers["api-key"] = DELTA_API_KEY
        headers["timestamp"] = timestamp
        headers["signature"] = _delta_signature(method, path, query_string, payload_str, timestamp)

    url = f"{DELTA_BASE_URL}{path}{query_string}"
    resp = requests.request(
        method=method.upper(),
        url=url,
        data=payload_str if body else None,
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def get_delta_product_id(delta_symbol: str) -> int | None:
    try:
        data = delta_request("GET", "/v2/products")
        for prod in data.get("result", []):
            if prod.get("symbol") == delta_symbol:
                return int(prod["id"])
    except Exception as e:
        print(f"Delta product lookup error ({delta_symbol}): {e}")
    return None


def execute_delta_order(dt: datetime.datetime, signal_info: dict) -> str:
    delta_sym = DELTA_SYMBOL_MAP.get(signal_info["symbol"])
    if not delta_sym:
        return "Delta symbol mapping ಇಲ್ಲ"

    if DRY_RUN_MODE or not ENABLE_LIVE_TRADING:
        msg = f"Dry Run ({delta_sym}, size={ORDER_SIZE}) — ಆರ್ಡರ್ ಕಳುಹಿಸಲಾಗಿಲ್ಲ"
        log_dry_run_order(dt, signal_info, msg)
        return msg

    if not DELTA_API_KEY or not DELTA_API_SECRET:
        return "DELTA_API_KEY ಅಥವಾ DELTA_API_SECRET ಸೆಟ್ ಆಗಿಲ್ಲ"

    product_id = get_delta_product_id(delta_sym)
    if not product_id:
        return f"Delta product_id ಸಿಕ್ಕಿಲ್ಲ ({delta_sym})"

    side = "buy" if signal_info["signal"] == "BUY" else "sell"
    order_body = {
        "product_id": product_id,
        "size": ORDER_SIZE,
        "side": side,
        "order_type": "market_order",
    }
    try:
        res = delta_request("POST", "/v2/orders", body=order_body)
        return f"Delta Order Placed: {res.get('result', {}).get('id', 'OK')}"
    except Exception as e:
        return f"Delta Order Error: {e}"


def send_telegram_text(message: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN ಅಥವಾ TELEGRAM_CHAT_ID ಸೆಟ್ ಆಗಿಲ್ಲ.")
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": message}
    try:
        resp = requests.post(url, json=payload, timeout=15)
        print("Telegram text status:", resp.status_code, resp.text[:200])
        if resp.status_code != 200:
            raise RuntimeError(f"Telegram sendMessage failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        print("Telegram text error:", e)
        raise


def send_telegram_photo(photo_path: str, caption: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or not os.path.exists(photo_path):
        return

    url = f"https://api.telegram.org/bot{token}/sendPhoto"
    try:
        with open(photo_path, "rb") as img:
            resp = requests.post(
                url,
                data={"chat_id": chat_id, "caption": caption[:1000]},
                files={"photo": img},
                timeout=25,
            )
            print("Telegram photo status:", resp.status_code, resp.text[:200])
            if resp.status_code != 200:
                raise RuntimeError(f"Telegram sendPhoto failed ({resp.status_code}): {resp.text}")
    except Exception as e:
        print("Telegram photo error:", e)
        raise


def fetch_ohlcv(symbol: str, timeframe: str) -> pd.DataFrame | None:
    period = YFINANCE_PERIOD_MAP.get(timeframe, "5d")
    try:
        df = yf.download(
            tickers=symbol,
            period=period,
            interval=timeframe,
            progress=False,
            auto_adjust=False,
        )
        if df is None or df.empty:
            return None

        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)

        required_cols = ["Open", "High", "Low", "Close"]
        for col in required_cols:
            if col not in df.columns:
                return None

        df = df.dropna(subset=required_cols).copy()
        if df.index.tzinfo is None:
            df.index = pd.to_datetime(df.index).tz_localize("UTC").tz_convert(IST)
        else:
            df.index = pd.to_datetime(df.index).tz_convert(IST)

        return df
    except Exception as e:
        print(f"Data fetch error ({symbol}, {timeframe}): {e}")
        return None


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    close = df["Close"].astype(float)

    df["EMA20"] = close.ewm(span=20, adjust=False).mean()
    df["EMA50"] = close.ewm(span=50, adjust=False).mean()

    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = -delta.clip(upper=0.0)
    avg_gain = gain.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    df["RSI"] = (100 - (100 / (1 + rs))).fillna(50.0)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    df["MACD"] = ema12 - ema26
    df["MACD_SIGNAL"] = df["MACD"].ewm(span=9, adjust=False).mean()
    df["MACD_HIST"] = df["MACD"] - df["MACD_SIGNAL"]

    return df


def calculate_fibonacci_levels(window_df: pd.DataFrame) -> dict[float, float]:
    swing_high = float(window_df["High"].max())
    swing_low = float(window_df["Low"].min())
    diff = swing_high - swing_low
    return {
        ratio: round(swing_high - (diff * ratio), 6)
        for ratio in FIB_RATIOS
    }


def evaluate_signal(symbol: str, timeframe: str, df: pd.DataFrame) -> dict | None:
    if len(df) < CANDLE_COUNT + 2:
        return None

    window = df.tail(CANDLE_COUNT)
    fib_levels = calculate_fibonacci_levels(window)
    fib_618 = fib_levels.get(0.618, 0.0)

    curr = df.iloc[-1]
    prev = df.iloc[-2]

    price = float(curr["Close"])
    ema20 = float(curr["EMA20"])
    ema50 = float(curr["EMA50"])
    rsi = float(curr["RSI"])
    macd = float(curr["MACD"])
    macd_sig = float(curr["MACD_SIGNAL"])
    prev_macd = float(prev["MACD"])
    prev_macd_sig = float(prev["MACD_SIGNAL"])

    # BUY Condition: Trend + Momentum + RSI filter
    buy_cond = (
        price > ema20
        and ema20 > ema50
        and rsi >= 52.0
        and (macd > macd_sig or (prev_macd <= prev_macd_sig and macd > macd_sig))
    )

    # SELL Condition: Trend + Momentum + RSI filter
    sell_cond = (
        price < ema20
        and ema20 < ema50
        and rsi <= 48.0
        and (macd < macd_sig or (prev_macd >= prev_macd_sig and macd < macd_sig))
    )

    if not buy_cond and not sell_cond:
        return None

    signal_type = "BUY" if buy_cond else "SELL"
    if signal_type == "BUY":
        sl = round(price * (1.0 - SL_PCT), 6)
        tp1 = round(price * (1.0 + TP1_PCT), 6)
        tp2 = round(price * (1.0 + TP2_PCT), 6)
    else:
        sl = round(price * (1.0 + SL_PCT), 6)
        tp1 = round(price * (1.0 - TP1_PCT), 6)
        tp2 = round(price * (1.0 - TP2_PCT), 6)

    candle_ts = str(df.index[-1])
    signal_id = f"{symbol}|{timeframe}|{signal_type}|{candle_ts}"

    return {
        "signal_id": signal_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "signal": signal_type,
        "entry": round(price, 6),
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "rsi": round(rsi, 2),
        "ema20": round(ema20, 6),
        "ema50": round(ema50, 6),
        "fib_618": fib_618,
        "candle_ts": candle_ts,
    }


def generate_chart(symbol: str, timeframe: str, df: pd.DataFrame, sig: dict) -> str | None:
    try:
        os.makedirs(CHART_DIR, exist_ok=True)
        plot_df = df.tail(45).copy()
        plot_df.index = pd.DatetimeIndex(plot_df.index).tz_localize(None)

        addplots = [
            mpf.make_addplot(plot_df["EMA20"], color="blue", width=1.1),
            mpf.make_addplot(plot_df["EMA50"], color="orange", width=1.1),
        ]
        safe_sym = symbol.replace("-", "_")
        filename = f"{safe_sym}_{timeframe}_{sig['signal']}.png"
        out_path = os.path.join(CHART_DIR, filename)

        mpf.plot(
            plot_df,
            type="candle",
            style="charles",
            addplot=addplots,
            title=f"{symbol} ({timeframe}) - {sig['signal']}",
            volume="Volume" in plot_df.columns,
            savefig=dict(fname=out_path, dpi=120, bbox_inches="tight"),
        )
        return out_path
    except Exception as e:
        print(f"Chart generation error ({symbol}, {timeframe}): {e}")
        return None


def format_alert_message(dt: datetime.datetime, matched_signals: list[dict]) -> str:
    header = (
        f"🚨 Condition Beat Alert ({dt.strftime('%Y-%m-%d %H:%M IST')})\n"
        f"ಒಟ್ಟು ಸಿಗ್ನಲ್‌ಗಳು: {len(matched_signals)}\n"
        f"ಮೋಡ್: {'DRY RUN' if DRY_RUN_MODE else 'LIVE'}\n"
    )
    lines = [header]
    for item in matched_signals:
        lines.append(
            f"• {item['symbol']} [{item['timeframe']}] -> {item['signal']}\n"
            f"  Entry: {item['entry']} | SL: {item['sl']}\n"
            f"  TP1: {item['tp1']} | TP2: {item['tp2']}\n"
            f"  RSI: {item['rsi']} | Fib 0.618: {item['fib_618']}\n"
            f"  Order: {item.get('order_status', 'N/A')}"
        )
    return "\n".join(lines)


def main() -> None:
    dt = now_ist()
    state = load_state()
    sent_set = set(state.get("sent_signals", []))
    matched_signals: list[dict] = []

    for symbol in SYMBOLS:
        for tf in TIMEFRAMES:
            df = fetch_ohlcv(symbol, tf)
            if df is None or df.empty:
                continue

            df = compute_indicators(df)
            sig = evaluate_signal(symbol, tf, df)
            if not sig:
                continue

            if sig["signal_id"] in sent_set:
                continue

            order_status = execute_delta_order(dt, sig)
            sig["order_status"] = order_status
            matched_signals.append(sig)
            sent_set.add(sig["signal_id"])
            state.setdefault("sent_signals", []).append(sig["signal_id"])

            if tf in ("5m", "15m", "1h"):
                chart_path = generate_chart(symbol, tf, df, sig)
                if chart_path:
                    caption = (
                        f"{sig['symbol']} [{sig['timeframe']}] - {sig['signal']}\n"
                        f"Entry: {sig['entry']} | SL: {sig['sl']}\n"
                        f"TP1: {sig['tp1']} | TP2: {sig['tp2']}"
                    )
                    send_telegram_photo(chart_path, caption)

    if matched_signals:
        msg = format_alert_message(dt, matched_signals)
        send_telegram_text(msg)
        print(f"Sent {len(matched_signals)} signal(s) to Telegram.")
    else:
        print(f"[{dt.strftime('%Y-%m-%d %H:%M:%S IST')}] No new condition beats found.")

    save_state(state)


if __name__ == "__main__":
    main()
