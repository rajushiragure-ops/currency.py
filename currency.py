import datetime
import hashlib
import hmac
import json
import os
import time
import pytz
import requests
import yfinance as yf
import pandas as pd

IST = pytz.timezone("Asia/Kolkata")

SYMBOL = "BTC-USD"
TIMEFRAMES = ["1m", "5m", "15m", "1h"]
YFINANCE_PERIOD_MAP = {"1m": "7d", "5m": "5d", "15m": "10d", "1h": "1mo"}

JOURNAL_DIR = "journals"
STATE_FILE = os.path.join(JOURNAL_DIR, "btc_sell_state.json")
ORDER_LOG = os.path.join(JOURNAL_DIR, "btc_sell_orders.json")

DELTA_BASE_URL = os.getenv("DELTA_BASE_URL", "https://api.india.delta.exchange").strip().rstrip("/")
DELTA_API_KEY = os.getenv("DELTA_API_KEY", "").strip()
DELTA_API_SECRET = os.getenv("DELTA_API_SECRET", "").strip()

DRY_RUN_MODE = os.getenv("DRY_RUN_MODE", "false").strip().lower() == "true"
ENABLE_LIVE_TRADING = os.getenv("ENABLE_LIVE_TRADING", "true").strip().lower() == "true"
LIVE_TRADING_CONFIRM = os.getenv("LIVE_TRADING_CONFIRM", "").strip().upper()

STRIKE_DISTANCE = float(os.getenv("BTC_STRIKE_DISTANCE", "600.0"))
MAX_LEVERAGE = float(os.getenv("MAX_LEVERAGE", "100.0"))
MAX_MARGIN_INR = float(os.getenv("MAX_MARGIN_INR", "500.0"))
USD_INR_RATE = float(os.getenv("USD_INR_RATE", "85.0"))
CONTRACT_SIZE_BTC = float(os.getenv("BTC_CONTRACT_SIZE", "0.001"))
COOLDOWN_MINUTES = int(os.getenv("SIGNAL_COOLDOWN_MINUTES", "30"))
CANDLE_COUNT = 18

DELTA_FEE_RATE = float(os.getenv("DELTA_FEE_RATE", "0.0005"))
PREMIUM_EXIT_TARGET = float(os.getenv("PREMIUM_EXIT_TARGET", "50.0"))
MAX_LOSS_INR = float(os.getenv("MAX_LOSS_INR", "400.0"))


def now_ist() -> datetime.datetime:
    return datetime.datetime.now(IST)


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("sent_signals", [])
            data.setdefault("last_tf_ts", {})
            data.setdefault("pdf_sent_slots", [])
            return data
    return {"sent_signals": [], "last_tf_ts": {}, "pdf_sent_slots": []}


def save_state(state: dict) -> None:
    os.makedirs(JOURNAL_DIR, exist_ok=True)
    state["sent_signals"] = state.get("sent_signals", [])[-300:]
    state["pdf_sent_slots"] = state.get("pdf_sent_slots", [])[-90:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def load_orders() -> list[dict]:
    if not os.path.exists(ORDER_LOG):
        return []
    try:
        with open(ORDER_LOG, "r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError:
        return []


def log_order(dt: datetime.datetime, record: dict) -> None:
    os.makedirs(JOURNAL_DIR, exist_ok=True)
    existing = load_orders()
    existing.append({"timestamp_ist": dt.strftime("%Y-%m-%d %H:%M:%S IST"), **record})
    with open(ORDER_LOG, "w", encoding="utf-8") as f:
        json.dump(existing, f, indent=2)


def _sign(method: str, path: str, query_string: str, payload_str: str, timestamp: str) -> str:
    msg = method.upper() + timestamp + path + query_string + payload_str
    return hmac.new(DELTA_API_SECRET.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def delta_request(method: str, path: str, params: dict | None = None, body: dict | None = None) -> dict:
    query_string = "?" + "&".join(f"{k}={v}" for k, v in params.items()) if params else ""
    payload_str = json.dumps(body, separators=(",", ":")) if body else ""
    timestamp = str(int(time.time()))

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "btc-options-sell-fees/1.0",
    }
    if DELTA_API_KEY and DELTA_API_SECRET:
        headers["api-key"] = DELTA_API_KEY
        headers["timestamp"] = timestamp
        headers["signature"] = _sign(method, path, query_string, payload_str, timestamp)

    resp = requests.request(
        method=method.upper(),
        url=f"{DELTA_BASE_URL}{path}{query_string}",
        data=payload_str if body else None,
        headers=headers,
        timeout=20,
    )
    resp.raise_for_status()
    return resp.json()


def send_telegram(text: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat_id:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=15,
        ).raise_for_status()


def send_telegram_document(file_path: str, caption: str) -> None:
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id or not os.path.exists(file_path):
        return
    with open(file_path, "rb") as f:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={"chat_id": chat_id, "caption": caption[:1000]},
            files={"document": f},
            timeout=25,
        ).raise_for_status()


def estimate_roundtrip_fee_inr(spot_price: float, size: int, contract_size_btc: float) -> float:
    notional_usd = spot_price * contract_size_btc * max(0, size)
    return notional_usd * DELTA_FEE_RATE * 2.0 * USD_INR_RATE


def get_wallet_margin_inr() -> float:
    try:
        data = delta_request("GET", "/v2/wallet/balances")
        total_usd = 0.0
        for row in data.get("result", []):
            asset = (row.get("asset_symbol") or "").upper()
            avail = float(row.get("available_balance") or 0.0)
            if asset in ("USD", "USDT"):
                total_usd += avail
            elif asset == "INR":
                total_usd += avail / USD_INR_RATE
        if total_usd > 0:
            return min(MAX_MARGIN_INR, total_usd * USD_INR_RATE)
    except Exception as e:
        print(f"Wallet check warning: {e}")
    return MAX_MARGIN_INR


def compute_affordable_size(spot_price: float, margin_inr: float, contract_size_btc: float) -> int:
    if spot_price <= 0 or contract_size_btc <= 0 or margin_inr <= 0:
        return 0
    margin_usd = margin_inr / USD_INR_RATE
    max_notional_usd = margin_usd * MAX_LEVERAGE
    unit_notional_usd = spot_price * contract_size_btc
    raw_size = int(max_notional_usd // unit_notional_usd)
    while raw_size > 0:
        fee_inr = estimate_roundtrip_fee_inr(spot_price, raw_size, contract_size_btc)
        if (raw_size * unit_notional_usd / MAX_LEVERAGE) * USD_INR_RATE + fee_inr <= margin_inr:
            return raw_size
        raw_size -= 1
    return 0


def set_leverage_100x(product_id: int) -> None:
    try:
        delta_request("POST", f"/v2/products/{product_id}/orders/leverage", body={"leverage": str(int(MAX_LEVERAGE))})
    except Exception as e:
        print(f"Leverage note ({product_id}): {e}")


def pick_option_to_sell(signal_type: str, spot_price: float) -> dict | None:
    if signal_type == "BUY":
        contract_type = "put_options"
        target_strike = spot_price - STRIKE_DISTANCE
    else:
        contract_type = "call_options"
        target_strike = spot_price + STRIKE_DISTANCE

    data = delta_request("GET", "/v2/products", params={"contract_types": contract_type, "states": "live"})
    candidates = []
    for prod in data.get("result", []):
        if (prod.get("underlying_asset") or {}).get("symbol") != "BTC":
            continue
        strike_raw = prod.get("strike_price")
        expiry_raw = prod.get("settlement_time") or prod.get("expiry_time")
        if strike_raw is None or not expiry_raw:
            continue
        try:
            strike = float(strike_raw)
        except (TypeError, ValueError):
            continue
        candidates.append((expiry_raw, abs(strike - target_strike), prod))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (str(x[0]), x[1]))
    return candidates[0][2]


def check_and_execute_exits(dt: datetime.datetime) -> None:
    if DRY_RUN_MODE or not ENABLE_LIVE_TRADING or LIVE_TRADING_CONFIRM != "YES" or not DELTA_API_KEY or not DELTA_API_SECRET:
        return

    try:
        pos_data = delta_request("GET", "/v2/positions/margined")
    except Exception as e:
        print(f"Position check error: {e}")
        return

    for pos in pos_data.get("result", []):
        size = float(pos.get("size") or 0.0)
        if size >= 0:
            continue

        product_id = int(pos.get("product_id"))
        product_symbol = pos.get("product_symbol") or str(product_id)
        close_qty = abs(int(size))

        mark_price = float(pos.get("mark_price") or 0.0)
        unrealized_pnl_usd = float(pos.get("unrealized_pnl") or 0.0)
        unrealized_pnl_inr = unrealized_pnl_usd * USD_INR_RATE

        reason = None
        if mark_price > 0 and mark_price <= PREMIUM_EXIT_TARGET:
            reason = f"PREMIUM_TARGET (mark={mark_price} <= {PREMIUM_EXIT_TARGET})"
        elif unrealized_pnl_inr <= -abs(MAX_LOSS_INR):
            reason = f"MAX_LOSS_INR (pnl=Rs.{unrealized_pnl_inr:.2f} <= -{abs(MAX_LOSS_INR):.2f})"

        if not reason:
            continue

        try:
            res = delta_request(
                "POST",
                "/v2/orders",
                body={
                    "product_id": product_id,
                    "size": close_qty,
                    "side": "buy",
                    "order_type": "market_order",
                    "reduce_only": True,
                },
            )
            oid = res.get("result", {}).get("id", "OK")
            est_fee_inr = estimate_roundtrip_fee_inr(max(mark_price, 1.0), close_qty, CONTRACT_SIZE_BTC) / 2.0
            msg = f"EXIT BUY-BACK {product_symbol} qty={close_qty} | {reason} | fee~Rs.{est_fee_inr:.2f} | id={oid}"
            log_order(
                dt,
                {
                    "status": "EXIT_PLACED",
                    "contract": product_symbol,
                    "size": close_qty,
                    "fee_inr": round(est_fee_inr, 2),
                    "signal": {"signal": "EXIT", "sell_leg": product_symbol},
                    "note": msg,
                },
            )
            send_telegram(f"🚪 {msg}")
        except Exception as e:
            msg = f"EXIT Error {product_symbol}: {e}"
            log_order(
                dt,
                {
                    "status": "EXIT_ERROR",
                    "contract": product_symbol,
                    "size": close_qty,
                    "signal": {"signal": "EXIT", "sell_leg": product_symbol},
                    "note": msg,
                },
            )
            send_telegram(f"⚠️ {msg}")


def execute_sell_order(dt: datetime.datetime, sig: dict) -> str:
    margin_inr = get_wallet_margin_inr()
    action_label = "BUY SIGNAL (PE SELL)" if sig["signal"] == "BUY" else "SELL SIGNAL (CE SELL)"

    if DRY_RUN_MODE or not ENABLE_LIVE_TRADING or LIVE_TRADING_CONFIRM != "YES" or not DELTA_API_KEY or not DELTA_API_SECRET:
        size = compute_affordable_size(sig["entry"], margin_inr, CONTRACT_SIZE_BTC)
        fee_inr = estimate_roundtrip_fee_inr(sig["entry"], size, CONTRACT_SIZE_BTC)
        msg = f"SKIP/DRY: margin=Rs.{margin_inr:.2f}, size={size}, fee~Rs.{fee_inr:.2f}"
        log_order(dt, {"status": "DRY_OR_BLOCKED", "size": size, "fee_inr": round(fee_inr, 2), "signal": sig, "note": msg})
        send_telegram(f"ℹ️ {action_label} [{sig['timeframe']}] {sig['sell_leg']} @ {sig['entry']}\n{msg}")
        return msg

    contract = pick_option_to_sell(sig["signal"], sig["entry"])
    if not contract:
        msg = "ERROR: Contract sikkilla"
        log_order(dt, {"status": "ERROR_CONTRACT", "signal": sig, "note": msg})
        send_telegram(f"⚠️ {action_label} [{sig['timeframe']}] {msg}")
        return msg

    contract_size = float(contract.get("contract_value") or CONTRACT_SIZE_BTC)
    size = compute_affordable_size(sig["entry"], margin_inr, contract_size)
    if size < 1:
        msg = f"SKIP: Rs.{margin_inr:.2f} (100x + fee) nalli 1 contract kooda aguvadilla"
        log_order(dt, {"status": "SKIP_INSUFFICIENT_MARGIN", "size": 0, "fee_inr": 0.0, "signal": sig, "note": msg})
        send_telegram(f"⚠️ {action_label} [{sig['timeframe']}] {msg}")
        return msg

    fee_inr = estimate_roundtrip_fee_inr(sig["entry"], size, contract_size)
    product_id = int(contract["id"])
    opt_sym = contract.get("symbol", str(product_id))
    set_leverage_100x(product_id)

    body = {"product_id": product_id, "size": size, "side": "sell", "order_type": "market_order"}
    try:
        res = delta_request("POST", "/v2/orders", body=body)
        oid = res.get("result", {}).get("id", "OK")
        msg = f"LIVE SELL {opt_sym} size={size} (100x, fee~Rs.{fee_inr:.2f}, id={oid})"
        log_order(dt, {"status": "LIVE_PLACED", "contract": opt_sym, "size": size, "fee_inr": round(fee_inr, 2), "signal": sig, "response": res, "note": msg})
        send_telegram(
            f"✅ LIVE {action_label}\n"
            f"TF: {sig['timeframe']} | Contract: {opt_sym}\n"
            f"Spot: {sig['entry']} | Qty: {size} | Est Fee: Rs.{fee_inr:.2f} | ID: {oid}\n"
            f"Exit: Premium <= {PREMIUM_EXIT_TARGET} OR Loss <= -Rs.{MAX_LOSS_INR}"
        )
        return msg
    except Exception as e:
        msg = f"LIVE Order Error: {e}"
        log_order(dt, {"status": "LIVE_ERROR", "size": size, "fee_inr": round(fee_inr, 2), "signal": sig, "note": msg})
        send_telegram(f"❌ {action_label} [{sig['timeframe']}] {msg}")
        return msg


def _pdf_escape(text: str) -> str:
    ascii_text = text.encode("latin-1", "replace").decode("latin-1")
    return ascii_text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def write_simple_pdf(pdf_path: str, lines: list[str]) -> None:
    y = 760
    content_ops = ["BT", "/F1 11 Tf", "40 790 Td", "(BTC 100x Options Daily Journal) Tj", "0 -22 Td", "/F1 9 Tf"]
    for line in lines[:58]:
        if y < 50:
            break
        content_ops.append(f"({_pdf_escape(line)}) Tj")
        content_ops.append("0 -13 Td")
        y -= 13
    content_ops.append("ET")
    stream_data = "\n".join(content_ops).encode("latin-1", "replace")

    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
        f"4 0 obj << /Length {len(stream_data)} >> stream\n".encode("ascii") + stream_data + b"\nendstream endobj\n",
        b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
    ]

    os.makedirs(os.path.dirname(pdf_path), exist_ok=True)
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    pdf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    pdf.extend(f"trailer << /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))

    with open(pdf_path, "wb") as f:
        f.write(pdf)


def maybe_send_scheduled_pdf(dt: datetime.datetime, state: dict) -> None:
    hm = dt.hour * 60 + dt.minute
    slot = None
    if 9 * 60 <= hm < 9 * 60 + 25:
        slot = "0900"
    elif 19 * 60 <= hm < 19 * 60 + 25:
        slot = "1900"
    if not slot:
        return

    slot_key = f"{dt.strftime('%Y-%m-%d')}_{slot}"
    sent_slots = set(state.get("pdf_sent_slots", []))
    if slot_key in sent_slots:
        return

    today_str = dt.strftime("%Y-%m-%d")
    orders = load_orders()
    today_orders = [o for o in orders if str(o.get("timestamp_ist", "")).startswith(today_str)]
    placed = [o for o in today_orders if o.get("status") == "LIVE_PLACED"]
    exits = [o for o in today_orders if o.get("status") == "EXIT_PLACED"]
    not_placed = [o for o in today_orders if o.get("status") not in ("LIVE_PLACED", "EXIT_PLACED")]
    total_fee_inr = sum(float(o.get("fee_inr") or 0.0) for o in today_orders)

    lines = [
        f"Generated: {dt.strftime('%Y-%m-%d %H:%M IST')} (Slot: {slot})",
        f"Entries: {len(placed)} | Exits: {len(exits)} | Skip/Other: {len(not_placed)}",
        f"Est Brokerage/Fee Today: Rs.{total_fee_inr:.2f} (Rate: {DELTA_FEE_RATE*100:.3f}%)",
        f"Exit Rules: Premium <= {PREMIUM_EXIT_TARGET} OR Loss <= -Rs.{MAX_LOSS_INR}",
        "------------------------------------------------------------",
    ]
    for o in today_orders[-35:]:
        sig = o.get("signal", {})
        lines.append(
            f"{o.get('timestamp_ist')} | {o.get('status')} | {sig.get('signal')} {sig.get('sell_leg')} | size={o.get('size', '-')} | fee=Rs.{o.get('fee_inr', 0)}"
        )
    if not today_orders:
        lines.append("Today status: No trades executed and no signals triggered yet.")

    pdf_path = os.path.join(JOURNAL_DIR, f"journal_{slot_key}.pdf")
    write_simple_pdf(pdf_path, lines)
    caption = (
        f"BTC 100x Journal PDF ({today_str} | {slot[:2]}:{slot[2:]} IST)\n"
        f"Entry: {len(placed)} | Exit: {len(exits)} | Est Fee: Rs.{total_fee_inr:.2f}"
    )
    send_telegram_document(pdf_path, caption)
    state.setdefault("pdf_sent_slots", []).append(slot_key)


def fetch_btc_df(tf: str) -> pd.DataFrame | None:
    df = yf.download(tickers=SYMBOL, period=YFINANCE_PERIOD_MAP.get(tf, "5d"), interval=tf, progress=False, auto_adjust=False)
    if df is None or df.empty:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna(subset=["Open", "High", "Low", "Close"]).copy()
    df.index = pd.to_datetime(df.index).tz_localize("UTC").tz_convert(IST) if df.index.tzinfo is None else pd.to_datetime(df.index).tz_convert(IST)
    return df


def evaluate_signal(tf: str, df: pd.DataFrame) -> dict | None:
    if len(df) < CANDLE_COUNT + 2:
        return None
    close = df["Close"].astype(float)
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1 / 14, min_periods=14, adjust=False).mean()
    rsi = (100 - (100 / (1 + (gain / loss.replace(0, pd.NA))))).fillna(50.0)

    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd = ema12 - ema26
    macd_sig = macd.ewm(span=9, adjust=False).mean()

    price = float(close.iloc[-1])
    buy_cond = price > float(ema20.iloc[-1]) > float(ema50.iloc[-1]) and float(rsi.iloc[-1]) >= 52.0 and float(macd.iloc[-1]) > float(macd_sig.iloc[-1])
    sell_cond = price < float(ema20.iloc[-1]) < float(ema50.iloc[-1]) and float(rsi.iloc[-1]) <= 48.0 and float(macd.iloc[-1]) < float(macd_sig.iloc[-1])
    if not buy_cond and not sell_cond:
        return None

    sig_type = "BUY" if buy_cond else "SELL"
    strike_target = round(price - STRIKE_DISTANCE, 1) if sig_type == "BUY" else round(price + STRIKE_DISTANCE, 1)
    sell_leg = f"PE_{strike_target}" if sig_type == "BUY" else f"CE_{strike_target}"
    ts = str(df.index[-1])

    return {
        "signal_id": f"{SYMBOL}|{tf}|{sig_type}|{ts}",
        "timeframe": tf,
        "signal": sig_type,
        "sell_leg": sell_leg,
        "entry": round(price, 2),
        "strike_target": strike_target,
    }


def main() -> None:
    dt = now_ist()
    now_epoch = time.time()
    state = load_state()
    sent_set = set(state.get("sent_signals", []))
    last_tf_ts = state.setdefault("last_tf_ts", {})

    check_and_execute_exits(dt)

    cooldown_sec = COOLDOWN_MINUTES * 60
    for tf in TIMEFRAMES:
        df = fetch_btc_df(tf)
        if df is None or df.empty:
            continue
        sig = evaluate_signal(tf, df)
        if not sig or sig["signal_id"] in sent_set:
            continue
        if (now_epoch - float(last_tf_ts.get(tf, 0.0))) < cooldown_sec:
            continue

        status_msg = execute_sell_order(dt, sig)
        print(f"[{tf}] {status_msg}")
        state.setdefault("sent_signals", []).append(sig["signal_id"])
        sent_set.add(sig["signal_id"])
        last_tf_ts[tf] = now_epoch

    maybe_send_scheduled_pdf(dt, state)
    save_state(state)


if __name__ == "__main__":
    main()
