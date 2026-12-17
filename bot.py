import os
import json
import time
import requests
from pathlib import Path

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

if not BOT_TOKEN or not CHAT_ID:
    raise RuntimeError("Missing Telegram settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz"

STATE_FILE = Path("seen_tokens.json")


def send_message(message):
    response = requests.post(
        f"{TG}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message},
        timeout=20
    )
    response.raise_for_status()

    result = response.json()
    if not result.get("ok"):
        raise RuntimeError(f"Telegram error: {result}")


def load_seen():
    if STATE_FILE.exists():
        return set(json.loads(STATE_FILE.read_text()))
    return set()


def save_seen(seen):
    STATE_FILE.write_text(json.dumps(list(seen)))


def get_tokens():
    response = requests.get(
        f"{DEX}/token-profiles/latest/v1",
        timeout=20
    )
    response.raise_for_status()

    return [
        x for x in response.json()
        if x.get("chainId") == "solana"
    ]


def get_rugcheck(address):
    url = f"{RUGCHECK}/v1/tokens/{address}/report/summary"

    response = requests.get(
        url,
        headers={"Accept": "application/json"},
        timeout=20
    )
    response.raise_for_status()

    return response.json()


def analyze_risk(address):
    try:
        report = get_rugcheck(address)

        score = report.get("score_normalised")
        risks = report.get("risks") or []
        lp_locked = report.get("lpLockedPct")

        if score is None:
            score_text = "Not available"
        else:
            score_text = f"{score}/100"

        if score is None:
            level = "UNKNOWN"
        elif score >= 50:
            level = "HIGH RISK"
        elif score >= 21:
            level = "CAUTION"
        else:
            level = "LOWER RISK"

        risk_names = [
            r.get("name", "Unknown risk")
            for r in risks[:5]
        ]

        if risk_names:
            risk_text = "\n".join(
                f"• {name}" for name in risk_names
            )
        else:
            risk_text = "No risks listed by RugCheck"

        if lp_locked is not None:
            lp_text = f"{lp_locked}%"
        else:
            lp_text = "Not available"

        return (
            score_text,
            level,
            risk_text,
            lp_text
        )

    except Exception as error:
        print(f"RugCheck error: {error}")

        return (
            "Not checked",
            "UNKNOWN",
            "RugCheck data unavailable",
            "Not available"
        )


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
                key=lambda p: (
                    p.get("liquidity") or {}
                ).get("usd", 0)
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

            age = (time.time() * 1000 - created) / 3600000

            if not (10000 <= market_cap <= 100000):
                continue

            if not (2 <= age <= 168):
                continue

            if buys <= sells or volume < 1000:
                continue

            name = pair.get("baseToken", {}).get("name", "Unknown")
            symbol = pair.get("baseToken", {}).get("symbol", "Unknown")

            # RUGCHECK ANALYSIS
            score, level, risk_text, lp_text = analyze_risk(address)

            message = (
                "🚨 BAFFA CRYPTO SCANNER 🚨\n\n"

                f"Token: {name} ({symbol})\n"
                f"Market Cap/FDV: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"

                "🛡️ RUGCHECK ANALYSIS\n"
                f"Risk Score: {score}\n"
                f"Risk Level: {level}\n"
                f"LP Locked: {lp_text}\n"
                f"Detected Risks:\n{risk_text}\n\n"

                f"Chart: {pair.get('url', '')}\n\n"

                "⚠️ Research alert only.\n"
                "RugCheck is not a guarantee of safety."
            )

            send_message(message)

            seen.add(address)

            time.sleep(1)

        except Exception as error:
            print(f"Token scan error: {error}")

    save_seen(seen)


if __name__ == "__main__":
    scan()
