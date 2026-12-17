import os
import time
import requests
from datetime import datetime, timezone

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"

chat_ids = set()
seen_tokens = set()
previous_volume = {}
last_update_id = 0

def send_message(chat_id, message):
    try:
        requests.post(
            f"{TG}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=15
        )
    except requests.RequestException:
        pass


def get_updates():
    global last_update_id

    try:
        response = requests.get(
            f"{TG}/getUpdates",
            params={"offset": last_update_id + 1, "timeout": 10},
            timeout=15
        )
        data = response.json()

        for update in data.get("result", []):
            last_update_id = update["update_id"]

            msg = update.get("message", {})
            chat = msg.get("chat", {})
            chat_id = chat.get("id")
            text = msg.get("text", "")

            if chat_id and text.startswith("/start"):
                chat_ids.add(chat_id)
                send_message(
                    chat_id,
                    "BAFFA CRYPTO SCANNER is now connected! "
                    "I will send Solana token alerts when the filters match."
                )

    except requests.RequestException:
        pass


def get_latest_tokens():
    try:
        response = requests.get(
            f"{DEX}/token-profiles/latest/v1",
            timeout=20
        )
        response.raise_for_status()

        data = response.json()
        return [
            item for item in data
            if item.get("chainId") == "solana"
        ]

    except (requests.RequestException, ValueError):
        return []


def get_token_pair(address):
    try:
        response = requests.get(
            f"{DEX}/latest/dex/tokens/{address}",
            timeout=20
        )
        response.raise_for_status()

        pairs = response.json().get("pairs") or []

        solana_pairs = [
            pair for pair in pairs
            if pair.get("chainId") == "solana"
            and pair.get("liquidity", {}).get("usd", 0) >= 10000
        ]

        if not solana_pairs:
            return None

        return max(
            solana_pairs,
            key=lambda p: p.get("liquidity", {}).get("usd", 0)
        )

    except (requests.RequestException, ValueError):
        return None


def check_token(token):
    address = token.get("tokenAddress")

    if not address or address in seen_tokens:
        return

    pair = get_token_pair(address)

    if not pair:
        return

    liquidity = pair.get("liquidity", {}).get("usd", 0)
    market_cap = pair.get("marketCap") or pair.get("fdv") or 0

    volume = pair.get("volume", {})
    volume_5m = volume.get("m5", 0)

    txns = pair.get("txns", {}).get("m5", {})
    buys = txns.get("buys", 0)
    sells = txns.get("sells", 0)

    created = pair.get("pairCreatedAt")

    if not created:
        return

    age_hours = (
        datetime.now(timezone.utc).timestamp() * 1000 - created
    ) / 3600000

    # Our scanner filters
    if not (10000 <= market_cap <= 100000):
        return

    if liquidity < 10000:
        return

    if not (2 <= age_hours <= 168):
        return

    if buys <= sells:
        return

    old_volume = previous_volume.get(address)
    previous_volume[address] = volume_5m

    if old_volume is None or old_volume <= 0:
        return

    if volume_5m < old_volume * 1.15:
        return

    name = pair.get("baseToken", {}).get("name", "Unknown")
    symbol = pair.get("baseToken", {}).get("symbol", "Unknown")
    pair_url = pair.get("url", "")

    alert = (
        "🚨 BAFFA CRYPTO SCANNER 🚨\n\n"
        f"Token: {name} ({symbol})\n"
        f"Market Cap/FDV: ${market_cap:,.0f}\n"
        f"Liquidity: ${liquidity:,.0f}\n"
        f"Age: {age_hours:.1f} hours\n"
        f"5m Buys: {buys}\n"
        f"5m Sells: {sells}\n"
        f"5m Volume: ${volume_5m:,.0f}\n\n"
        f"Chart: {pair_url}\n\n"
        "⚠️ Research alert only. Not a buy signal. "
        "Check token risks before trading."
    )

    for chat_id in list(chat_ids):
        send_message(chat_id, alert)

    seen_tokens.add(address)


def main():
    print("BAFFA CRYPTO SCANNER started")

    while True:
        get_updates()

        tokens = get_latest_tokens()

        for token in tokens:
            check_token(token)
            time.sleep(1)

        time.sleep(60)


if __name__ == "__main__":
    main()
