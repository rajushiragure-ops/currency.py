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
    payload = {"chat_id": chat_id, "text": message, "parse_mode": "Markdown"}
    try:
        resp = requests.post(url, json=payload, timeout=15)
        print("Telegram text status:", resp.status_code, resp.text[:200])
    except Exception as e:
        print("Telegram text error:", e)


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
                data={"chat_id": chat_id, "caption": caption[:1000], "parse_mode": "Markdown"},
                files={"photo": img},
                timeout=25,
            )
            print("Telegram photo status:", resp.status_code, resp.text[:200])
    except Exception as e:
        print("Telegram photo error:", e)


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
    diff = swing_high -currency  
