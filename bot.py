import os
import json
import time
import requests
from pathlib import Path

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY")

if not BOT_TOKEN or not CHAT_ID:
    raise RuntimeError("Missing Telegram settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz"
HELIUS_RPC = "https://mainnet.helius-rpc.com/"
STATE_FILE = Path("seen_tokens.json")


def send_message(message):
    response = requests.post(
        f"{TG}/sendMessage",
        json={"chat_id": CHAT_ID, "text": message},
        timeout=20
    )
    response.raise_for_status()
    if not response.json().get("ok"):
        raise RuntimeError("Telegram rejected the message")


def load_seen():
    try:
        if STATE_FILE.exists():
            return set(json.loads(STATE_FILE.read_text()))
    except Exception as error:
        print(f"State read error: {error}")
    return set()


def save_seen(seen):
    STATE_FILE.write_text(json.dumps(sorted(seen)))


def get_tokens():
    response = requests.get(
        f"{DEX}/token-profiles/latest/v1",
        timeout=20
    )
    response.raise_for_status()
    return [
        item for item in response.json()
        if item.get("chainId") == "solana"
    ]


def analyze_risk(address):
    try:
        response = requests.get(
            f"{RUGCHECK}/v1/tokens/{address}/report/summary",
            headers={"Accept": "application/json"},
            timeout=20
        )
        response.raise_for_status()
        report = response.json()

        score = report.get("score_normalised")
        risks = report.get("risks") or []
        lp_locked = report.get("lpLockedPct")

        if score is None:
            score_text, level = "Not available", "UNKNOWN"
        else:
            score_text = f"{score}/100"
            level = (
                "HIGH RISK" if score >= 50
                else "CAUTION" if score >= 21
                else "LOWER RISK"
            )

        risk_names = [
            r.get("name", "Unknown risk")
            for r in risks[:5]
        ]

        risk_text = "\n".join(
            f"• {name}" for name in risk_names
        ) or "No risks listed by RugCheck"

        lp_text = (
            f"{lp_locked}%"
            if lp_locked is not None
            else "Not available"
        )

        return score_text, level, risk_text, lp_text

    except Exception as error:
        print(f"RugCheck error: {error}")
        return (
            "Not checked",
            "UNKNOWN",
            "RugCheck unavailable",
            "Not available"
        )


def analyze_holders(mint):
    if not HELIUS_API_KEY:
        return "HELIUS_API_KEY missing", "Not available"

    try:
        response = requests.post(
            f"{HELIUS_RPC}?api-key={HELIUS_API_KEY}",
            json={
                "jsonrpc": "2.0",
                "id": "baffa-holder-scan",
                "method": "getTokenAccounts",
                "params": {
                    "page": 1,
                    "limit": 1000,
                    "displayOptions": {},
                    "mint": mint
                }
            },
            timeout=25
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("error"):
            raise RuntimeError(payload["error"])

        result = payload.get("result") or {}
        accounts = result.get("token_accounts") or []

        if not accounts:
            return "No holder accounts returned", "Not available"

        def raw_amount(account):
            try:
                return int(account.get("amount", 0))
            except (TypeError, ValueError):
                return 0

        accounts.sort(key=raw_amount, reverse=True)

        lines = []
        for account in accounts[:3]:
            owner = account.get("owner") or "Unknown owner"
            short_owner = (
                owner if len(owner) <= 18
                else owner[:8] + "..." + owner[-5:]
            )
            lines.append(
                f"• {short_owner}: {raw_amount(account):,} raw units"
            )

        return (
            f"{len(accounts)} accounts (first page)",
            "\n".join(lines)
        )

    except Exception as error:
        print(f"Helius holder error: {error}")
        return "Helius unavailable", "Not available"


def scan():
    seen = load_seen()
    tokens = get_tokens()

    print(f"Found {len(tokens)} latest Solana token profiles")

    for token in tokens:
        address = token.get("tokenAddress")

        if not address or address in seen:
            continue

        try:
            response = requests.get(
                f"{DEX}/latest/dex/tokens/{address}",
                timeout=20
            )
            response.raise_for_status()

            pairs = response.json().get("pairs") or []

            pairs = [
                pair for pair in pairs
                if pair.get("chainId") == "solana"
                and (pair.get("liquidity") or {}).get("usd", 0) >= 10000
            ]

            if not pairs:
                continue

            pair = max(
                pairs,
                key=lambda p: (
                    p.get("liquidity") or {}
                ).get("usd", 0)
            )

            liquidity = (pair.get("liquidity") or {}).get("usd", 0)
            market_cap = pair.get("marketCap") or pair.get("fdv") or 0
            volume = (pair.get("volume") or {}).get("m5", 0)

            txns = (pair.get("txns") or {}).get("m5", {})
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

            base = pair.get("baseToken") or {}
            name = base.get("name", "Unknown")
            symbol = base.get("symbol", "Unknown")

            score, level, risk_text, lp_text = analyze_risk(address)
            holder_count, top_holders = analyze_holders(address)

            message = (
                "🚨 BAFFA CRYPTO SCANNER 🚨\n\n"
                f"Token: {name} ({symbol})\n"
                f"Mint: {address}\n"
                f"Market Cap/FDV: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                "🐋 HELIUS HOLDER SNAPSHOT\n"
                f"Holder accounts: {holder_count}\n"
                f"Largest accounts (raw token units):\n{top_holders}\n\n"
                "🛡️ RUGCHECK ANALYSIS\n"
                f"Risk Score: {score}\n"
                f"Risk Level: {level}\n"
                f"LP Locked: {lp_text}\n"
                f"Detected Risks:\n{risk_text}\n\n"
                f"Chart: {pair.get('url', '')}\n\n"
                "⚠️ Research alert only.\n"
                "Largest holders are not proof of whale buying or smart money.\n"
                "Holder balances are a snapshot, not recent transaction history.\n"
                "No signal guarantees profit or safety."
            )

            send_message(message)
            print(f"Alert sent: {symbol} {address}")

            seen.add(address)
            time.sleep(1)

        except Exception as error:
            print(f"Token scan error for {address}: {error}")

    save_seen(seen)
    print("Scan finished")


if __name__ == "__main__":
    scan()
