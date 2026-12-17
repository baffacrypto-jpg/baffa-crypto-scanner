import os
import requests
import json
from pathlib import Path

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

if not BOT_TOKEN or not CHAT_ID:
    raise RuntimeError("Missing Telegram settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"

STATE_FILE = Path("seen_tokens.json")

def send_message(message):
    requests.post(
        f"{TG}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message},
        timeout=20
    ).raise_for_status()

def load_seen():
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text()))
    return set()

def save_seen(seen):
    STATE_FILE.write_text(json.dumps(list(seen)))

def get_tokens():
    url = f"{DEX}/token-profiles/latest/v1"
    response = requests.get(url, timeout=20)
    response.raise_for_status()
    return [
        x for x in response.json()
        if x.get("chainId") == "solana"
    ]

def scan():
    seen = load_seen()

    for token in get_tokens():
        address = token.get("tokenAddress")

        if not address or address in seen:
            continue

        try:
            url = f"{DEX}/latest/dex/tokens/{address}"
            response = requests.get(url, timeout=20)
            response.raise_for_status()

            pairs = response.json().get("pairs") or []

            pairs = [
                p for p in pairs
                if p.get("chainId") == "solana"
                and (p.get("liquidity") or {}).get("usd", 0) >= 10000
            ]

            if not pairs:
                continue

            pair = max(
                pairs,
                key=lambda p: (p.get("liquidity") or {}).get("usd", 0)
            )

            liquidity = pair.get("liquidity", {}).get("usd", 0)
            market_cap = pair.get("marketCap") or pair.get("fdv") or 0
            volume = pair.get("volume", {}).get("m5", 0)
            txns = pair.get("txns", {}).get("m5", {})
            buys = txns.get("buys", 0)
            sells = txns.get("sells", 0)

            created = pair.get("pairCreatedAt")
            if not created:
                continue

            import time
            age = (time.time() * 1000 - created) / 3600000

            if not (10000 <= market_cap <= 100000):
                continue

            if not (2 <= age <= 168):
                continue

            if buys <= sells or volume < 1000:
                continue

            name = pair.get("baseToken", {}).get("name", "Unknown")
            symbol = pair.get("baseToken", {}).get("symbol", "Unknown")

            message = (
                "🚨 BAFFA CRYPTO SCANNER 🚨\n\n"
                f"Token: {name} ({symbol})\n"
                f"Market Cap/FDV: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                f"Chart: {pair.get('url', '')}\n\n"
                "⚠️ Research alert only. Not a buy signal."
            )

            send_message(message)
            seen.add(address)

        except Exception as error:
            print(f"Token scan error: {error}")

    save_seen(seen)

if __name__ == "__main__":
    scan()
