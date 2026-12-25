import os
import json
import requests
import pandas as pd
from datetime import datetime, timezone, timedelta

TWELVE_DATA_API_KEY = os.environ.get("TWELVE_DATA_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

DATA_FILE = "data/signals.json"
WIB = timezone(timedelta(hours=7))

NEWS_BUFFER_MINUTES = 60
NEWS_FILTER_MODE = "SKIP"  # "SKIP" atau "WARN"
FF_CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


def check_high_impact_usd_news() -> dict:
    now_utc = datetime.now(timezone.utc)
    result = {"in_news_window": False, "active_event": None, "upcoming_today": []}

    try:
        resp = requests.get(FF_CALENDAR_URL, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        resp.raise_for_status()
        events = resp.json()
        today_wib = datetime.now(WIB).date()

        for ev in events:
            if ev.get("country") != "USD" or ev.get("impact") != "High":
                continue
            date_str = ev.get("date")
            if not date_str:
                continue

            ev_time_utc = datetime.fromisoformat(date_str).astimezone(timezone.utc)
            ev_time_wib = ev_time_utc.astimezone(WIB)
            diff_minutes = (ev_time_utc - now_utc).total_seconds() / 60

            event_info = {
                "title": ev.get("title", "USD High Impact News"),
                "time_wib": ev_time_wib.strftime("%H:%M WIB"),
                "minutes_away": round(diff_minutes)
            }

            if ev_time_wib.date() == today_wib:
                result["upcoming_today"].append(event_info)

            if abs(diff_minutes) <= NEWS_BUFFER_MINUTES:
                result["in_news_window"] = True
                result["active_event"] = event_info
    except Exception as e:
        print(f"Gagal mengambil kalender berita (lanjut tanpa filter): {e}")

    return result


def fetch_candles(interval: str, outputsize: int = 220) -> pd.DataFrame:
    url = "https://api.twelvedata.com/time_series"
    params = {
        "symbol": "XAU/USD",
        "interval": interval,
        "outputsize": outputsize,
        "apikey": TWELVE_DATA_API_KEY,
        "timezone": "Asia/Jakarta"
    }
    resp = requests.get(url, params=params, timeout=15)
    data = resp.json()

    if "values" not in data:
        raise ValueError(f"Error API Twelve Data ({interval}): {data}")

    df = pd.DataFrame(data["values"])
    df = df.iloc[::-1].reset_index(drop=True)
    for col in ["open", "high", "low", "close"]:
        df[col] = df[col].astype(float)
    return df


def calc_rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, 1e-10)
    return 100 - (100 / (1 + rs))


def calc_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / period, adjust=False).mean()


def calc_pdh_pdl(df_h1: pd.DataFrame) -> tuple[float, float]:
    """Hitung Previous Day High & Low dari hari trading sebelumnya."""
    dates = df_h1["datetime"].str.slice(0, 10)
    unique_dates = sorted(dates.unique())
    if len(unique_dates) >= 2:
        prev_day = df_h1[dates == unique_dates[-2]]
        return round(float(prev_day["high"].max()), 2), round(float(prev_day["low"].min()), 2)
    return 0.0, 0.0


def send_telegram(message: str):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials tidak ditemukan, skip notifikasi.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    resp = requests.post(url, json=payload, timeout=15)
    print("Telegram response:", resp.status_code)


def load_data() -> dict:
    if os.path.exists(DATA_FILE):
        with open(DATA_FILE, "r") as f:
            return json.load(f)
    return {"last_checked": "-", "last_recap_date": "", "market_status": {}, "news_status": {}, "stats": {}, "signals": []}


def save_data(data: dict):
    os.makedirs(os.path.dirname(DATA_FILE), exist_ok=True)
    with open(DATA_FILE, "w") as f:
        json.dump(data, f, indent=2)


def update_active_signals(signals: list, df_m15: pd.DataFrame) -> dict:
    """Cek semua sinyal ACTIVE terhadap candle M15 terbaru + kirim notif Telegram jika HIT TP2/SL."""
    for s in signals:
        status = s.get("status", "ACTIVE")
        if status != "ACTIVE":
            continue

        candle_time = s.get("candle_time", "")
        after_candles = df_m15[df_m15["datetime"] > candle_time]

        for _, c in after_candles.iterrows():
            hit_status = None
            if s["action"] == "BUY":
                if c["low"] <= s["sl"]:
                    hit_status = "HIT SL"
                elif c["high"] >= s["tp2"]:
                    hit_status = "HIT TP2"
            else:
                if c["high"] >= s["sl"]:
                    hit_status = "HIT SL"
                elif c["low"] <= s["tp2"]:
                    hit_status = "HIT TP2"

            if hit_status:
                s["status"] = hit_status
                s["closed_at"] = c["datetime"]

                # Kirim notifikasi hasil ke Telegram
                if hit_status == "HIT TP2":
                    msg = (
                        f"✅ <b>TP2 TERCAPAI (+2R)</b>\n"
                        f"Sinyal <b>{s['action']} XAUUSD</b> @ {s['entry']}\n"
                        f"🎯 Target TP2: {s['tp2']}\n"
                        f"🕒 Tersentuh: {c['datetime']} WIB\n"
                        f"📝 <i>Klik tombol TP2 (+2R) di dashboard untuk update jurnal.</i>"
                    )
                else:
                    msg = (
                        f"❌ <b>STOP LOSS TERKENA (-1R)</b>\n"
                        f"Sinyal <b>{s['action']} XAUUSD</b> @ {s['entry']}\n"
                        f"🛑 Stop Loss: {s['sl']}\n"
                        f"🕒 Tersentuh: {c['datetime']} WIB\n"
                        f"📝 <i>Klik tombol SL (-1R) di dashboard untuk update jurnal.</i>"
                    )
                send_telegram(msg)
                break

    wins = sum(1 for s in signals if s.get("status") == "HIT TP2")
    losses = sum(1 for s in signals if s.get("status") == "HIT SL")
    active = sum(1 for s in signals if s.get("status", "ACTIVE") == "ACTIVE")
    closed = wins + losses
    win_rate = round((wins / closed) * 100, 1) if closed > 0 else 0.0

    return {
        "total": len(signals),
        "wins": wins,
        "losses": losses,
        "active": active,
        "win_rate": win_rate
    }


def maybe_send_daily_recap(db: dict, now_dt: datetime, h1_trend: str, live_price: float):
    today_str = now_dt.strftime("%Y-%m-%d")
    if now_dt.hour == 23 and now_dt.minute >= 20 and db.get("last_recap_date") != today_str:
        today_signals = [s for s in db.get("signals", []) if str(s.get("candle_time", "")).startswith(today_str)]
        t_total = len(today_signals)
        t_win = sum(1 for s in today_signals if s.get("status") == "HIT TP2")
        t_loss = sum(1 for s in today_signals if s.get("status") == "HIT SL")
        t_active = sum(1 for s in today_signals if s.get("status", "ACTIVE") == "ACTIVE")

        msg = (
            f"📊 <b>REKAP HARIAN XAUUSD ({today_str})</b>\n\n"
            f"💰 Harga Terakhir: <b>${round(live_price, 2)}</b>\n"
            f"📈 Tren H1 Penutup: <b>{h1_trend}</b>\n\n"
            f"🔔 <b>Sinyal Hari Ini:</b> {t_total}\n"
            f"✅ HIT TP2: {t_win}\n"
            f"❌ HIT SL: {t_loss}\n"
            f"⏳ Masih Aktif: {t_active}\n\n"
            f"📝 <i>Jangan lupa update status OPEN & PnL di Google Sheets Jurnal Trading XAUUSD.</i>"
        )
        send_telegram(msg)
        db["last_recap_date"] = today_str
        print("Rekap harian Telegram berhasil dikirim.")


def main():
    now_dt = datetime.now(WIB)
    now_wib = now_dt.strftime("%Y-%m-%d %H:%M WIB")
    db = load_data()

    # 1. Cek Berita High-Impact USD
    news_status = check_high_impact_usd_news()
    db["news_status"] = news_status

    # 2. Analisa Tren H1 & Level PDH/PDL
    df_h1 = fetch_candles("1h", outputsize=220)
    df_h1["ema50"] = df_h1["close"].ewm(span=50, adjust=False).mean()
    df_h1["ema200"] = df_h1["close"].ewm(span=200, adjust=False).mean()
    pdh, pdl = calc_pdh_pdl(df_h1)

    h1_last = df_h1.iloc[-2]
    if h1_last["close"] > h1_last["ema50"] > h1_last["ema200"]:
        h1_trend = "BULLISH"
    elif h1_last["close"] < h1_last["ema50"] < h1_last["ema200"]:
        h1_trend = "BEARISH"
    else:
        h1_trend = "SIDEWAYS"

    # 3. Analisa Entry di M15
    df_m15 = fetch_candles("15min", outputsize=100)
    df_m15["rsi"] = calc_rsi(df_m15["close"], 14)
    df_m15["atr"] = calc_atr(df_m15, 14)

    prev_c = df_m15.iloc[-3]
    curr_c = df_m15.iloc[-2]
    live_price = df_m15.iloc[-1]["close"]

    db["last_checked"] = now_wib
    db["market_status"] = {
        "price": round(live_price, 2),
        "h1_trend": h1_trend,
        "m15_rsi": round(curr_c["rsi"], 2),
        "m15_atr": round(curr_c["atr"], 2),
        "pdh": pdh,
        "pdl": pdl
    }

    # 4. Auto-Tracking hasil sinyal sebelumnya + Notif Telegram HIT TP2/SL
    db["stats"] = update_active_signals(db.get("signals", []), df_m15)

    # 5. Cek Rekap Harian (jam 23:20+ WIB)
    maybe_send_daily_recap(db, now_dt, h1_trend, live_price)

    # 6. Filter News High-Impact USD
    if news_status["in_news_window"] and NEWS_FILTER_MODE == "SKIP":
        ev = news_status["active_event"]
        print(f"SKIP: Zona berita High-Impact USD ({ev['title']} @ {ev['time_wib']}).")
        save_data(db)
        return

    # 7. Cek Kondisi Sinyal Baru (Logika tetap 100% sama)
    signal_type = None
    reason = ""

    if h1_trend == "BULLISH" and prev_c["rsi"] < 42 and curr_c["close"] > curr_c["open"]:
        signal_type = "BUY"
        reason = f"H1 Uptrend (EMA50 > EMA200) + M15 Pullback RSI ({prev_c['rsi']:.1f} -> {curr_c['rsi']:.1f}) + Bullish Close"
    elif h1_trend == "BEARISH" and prev_c["rsi"] > 58 and curr_c["close"] < curr_c["open"]:
        signal_type = "SELL"
        reason = f"H1 Downtrend (EMA50 < EMA200) + M15 Pullback RSI ({prev_c['rsi']:.1f} -> {curr_c['rsi']:.1f}) + Bearish Close"

    # 8. Simpan & Kirim Sinyal Baru
    if signal_type:
        candle_time = curr_c["datetime"]
        already_sent = any(s.get("candle_time") == candle_time for s in db["signals"])

        if not already_sent:
            entry = round(curr_c["close"], 2)
            atr = curr_c["atr"]
            sl_dist = atr * 1.5

            if signal_type == "BUY":
                sl = round(entry - sl_dist, 2)
                tp1 = round(entry + sl_dist, 2)
                tp2 = round(entry + (sl_dist * 2), 2)
                emoji = "🟢"
            else:
                sl = round(entry + sl_dist, 2)
                tp1 = round(entry - sl_dist, 2)
                tp2 = round(entry - (sl_dist * 2), 2)
                emoji = "🔴"

            news_warning = ""
            if news_status["in_news_window"]:
                ev = news_status["active_event"]
                news_warning = f"\n🚨 <b>PERINGATAN NEWS:</b> {ev['title']} ({ev['time_wib']})\n"

            pd_info = ""
            if pdh > 0 and pdl > 0:
                pd_info = f"🧱 <b>PDH:</b> {pdh} ({round(pdh - entry, 2):+.2f}) | <b>PDL:</b> {pdl} ({round(pdl - entry, 2):+.2f})\n"

            new_signal = {
                "id": f"{signal_type}_{candle_time}",
                "candle_time": candle_time,
                "detected_at": now_wib,
                "pair": "XAUUSD",
                "action": signal_type,
                "entry": entry,
                "sl": sl,
                "tp1": tp1,
                "tp2": tp2,
                "atr": round(atr, 2),
                "rsi": round(curr_c["rsi"], 2),
                "reason": reason,
                "status": "ACTIVE",
                "closed_at": None,
                "news_warning": news_status["active_event"]["title"] if news_status["in_news_window"] else None
            }

            db["signals"].insert(0, new_signal)
            db["signals"] = db["signals"][:50]
            db["stats"] = update_active_signals(db["signals"], df_m15)

            msg = (
                f"{emoji} <b>SINYAL {signal_type} XAUUSD</b>\n"
                f"🕒 Candle: {candle_time} WIB\n"
                f"{news_warning}\n"
                f"📍 <b>Entry Area:</b> {entry}\n"
                f"🛑 <b>Stop Loss:</b> {sl}\n"
                f"🎯 <b>TP 1 (1:1):</b> {tp1}\n"
                f"🎯 <b>TP 2 (1:2):</b> {tp2}\n\n"
                f"{pd_info}"
                f"📊 <b>Alasan:</b> {reason}\n"
                f"⚠️ <i>Cek chart & checklist sebelum eksekusi manual.</i>"
            )
            send_telegram(msg)
            print(f"Sinyal baru dikirim: {signal_type} @ {entry}")
        else:
            print("Sinyal untuk candle ini sudah pernah dikirim.")
    else:
        print(f"Belum ada setup valid. H1: {h1_trend}, M15 RSI: {curr_c['rsi']:.1f}")

    save_data(db)


if __name__ == "__main__":
    main()
