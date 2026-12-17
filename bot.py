import os
import time
import requests

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")

if not BOT_TOKEN:
    raise RuntimeError("TELEGRAM_BOT_TOKEN is missing")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"

chat_ids = set()
seen_tokens = set()
volume_history = {}
offset = 0


def send_message(chat_id, message):
    try:
        requests.post(
            f"{TG}/sendMessage",
            json={"chat_id": chat_id, "text": message},
            timeout=15
        )
    except requests.RequestException:
        pass


def telegram_updates():
    global offset

    try:
        data = requests.get(
            f"{TG}/getUpdates",
            params={"offset": offset, "timeout": 10},
            timeout=15
        ).json()

        for update in data.get("result", []):
            offset = update["update_id"] + 1

            msg = update.get("message", {})
            chat = msg.get("chat", {})
            chat_id = chat.get("id")
            command = msg.get("text", "")

            if not chat_id:
                continue

            if command == "/start":
                chat_ids.add(chat_id)
                send_message(
                    chat_id,
                    "BAFFA CRYPTO SCANNER is active! "
                    "I will send Solana token alerts here."
                )

            elif command == "/status":
                send_message(
                    chat_id,
                    "Scanner is running. Solana monitoring is active."
                )

            elif command == "/help":
                send_message(
                    chat_id,
                    "/start - Activate alerts\n"
                    "/status - Check scanner\n"
                    "/help - Help"
                )

    except requests.RequestException:
        pass


def get_latest_tokens():
    url = f"{DEX}/token-profiles/latest/v1"

    try:
        response = requests.get(url, timeout=20)
        response.raise_for_status()

        tokens = response.json()

        return [
            token for token in tokens
            if token.get("chainId") == "solana"
        ]

    except (requests.RequestException, ValueError):
        return []


def scan_token(address):
    url = f"{DEX}/token-pairs/v1/solana/{address}"

    try:
        response = requests.get(url, timeout=20)
        response.raise_for_status()
        pairs = response.json()

        if not isinstance(pairs, list) or not pairs:
            return

        pair = max(
            pairs,
            key=lambda p: float(
                (p.get("liquidity") or {}).get("usd") or 0
            )
        )

        liquidity = float(
            (pair.get("liquidity") or {}).get("usd") or 0
        )

        market_cap = float(
            pair.get("marketCap") or pair.get("fdv") or 0
        )

        created = pair.get("pairCreatedAt")

        if not created:
            return

        age_hours = (time.time() * 1000 - created) / 3600000

        if not (2 <= age_hours <= 168):
            return

        if not (10000 <= market_cap <= 100000):
            return

        if liquidity < 10000:
            return

        volume = pair.get("volume") or {}
        changes = pair.get("priceChange") or {}
        txns = pair.get("txns") or {}
        m5 = txns.get("m5") or {}

        buys = int(m5.get("buys") or 0)
        sells = int(m5.get("sells") or 0)
        volume_5m = float(volume.get("m5") or 0)

        old_volume = volume_history.get(address, 0)
        volume_history[address] = volume_5m

        if old_volume <= 0 or volume_5m <= old_volume:
            return

        if buys <= sells:
            return

        if address in seen_tokens:
            return

        seen_tokens.add(address)

        name = pair.get("baseToken", {}).get("name", "Unknown")
        symbol = pair.get("baseToken", {}).get("symbol", "?")
        dex_url = pair.get("url", "")
        price = pair.get("priceUsd", "Unknown")

        message = (
            "🚨 BAFFA CRYPTO SCANNER ALERT 🚨\n\n"
            f"Token: {name} ({symbol})\n"
            f"Price: ${price}\n"
            f"Market Cap/FDV: ${market_cap:,.0f}\n"
            f"Liquidity: ${liquidity:,.0f}\n"
            f"Age: {age_hours:.1f} hours\n"
            f"5m Buyers: {buys}\n"
            f"5m Sellers: {sells}\n"
            f"5m Volume: ${volume_5m:,.0f}\n\n"
            f"Chart: {dex_url}\n\n"
            "⚠️ Research carefully before trading."
        )

        for chat_id in list(chat_ids):
            send_message(chat_id, message)

    except (requests.RequestException, ValueError, TypeError):
        pass


def main():
    print("BAFFA CRYPTO SCANNER started")

    while True:
        telegram_updates()

        tokens = get_latest_tokens()

        for token in tokens[:30]:
            address = token.get("tokenAddress")

            if address:
                scan_token(address)
                time.sleep(1)

        time.sleep(30)


if __name__ == "__main__":
    main()
