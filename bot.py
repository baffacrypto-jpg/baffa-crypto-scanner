import os
import json
import time
import requests
from pathlib import Path
from collections import Counter, defaultdict

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY")

if not BOT_TOKEN or not CHAT_ID:
    raise RuntimeError("Missing Telegram settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz"
HELIUS_RPC = "https://mainnet.helius-rpc.com/"
HELIUS_TX = "https://api.helius.xyz/v0"
STATE_FILE = Path("seen_tokens.json")

MAX_ALERTS_PER_SCAN = 8
MAX_CANDIDATES = 120
MAX_BUYERS_TO_CHECK = 12

session = requests.Session()


def send_message(message):
    response = session.post(
        f"{TG}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True
        },
        timeout=25
    )
    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Telegram rejected message")


def load_seen():
    try:
        if STATE_FILE.exists():
            return set(json.loads(STATE_FILE.read_text()))
    except Exception as error:
        print(f"State error: {error}")

    return set()


def save_seen(seen):
    STATE_FILE.write_text(json.dumps(sorted(seen)))


def get_json(url):
    response = session.get(url, timeout=20)
    response.raise_for_status()
    return response.json()


def get_tokens():
    sources = [
        f"{DEX}/token-profiles/latest/v1",
        f"{DEX}/token-boosts/latest/v1",
        f"{DEX}/token-boosts/top/v1"
    ]

    found = {}

    for url in sources:
        try:
            data = get_json(url)

            if isinstance(data, list):
                for item in data:
                    if item.get("chainId") == "solana":
                        address = item.get("tokenAddress")
                        if address:
                            found[address] = item

        except Exception as error:
            print(f"Source error: {error}")

    print(f"Total unique Solana candidates: {len(found)}")
    return list(found.values())[:MAX_CANDIDATES]


def helius_transactions(address, limit=100):
    if not HELIUS_API_KEY:
        raise RuntimeError("HELIUS_API_KEY missing")

    url = (
        f"{HELIUS_TX}/addresses/{address}/transactions"
        f"?api-key={HELIUS_API_KEY}&limit={limit}"
    )

    response = session.get(url, timeout=30)
    response.raise_for_status()

    data = response.json()

    if not isinstance(data, list):
        raise RuntimeError("Unexpected Helius transaction response")

    return data


def anti_bundle_cluster(pair_address, mint):
    """
    Heuristic screening:
    - Looks at swaps involving the liquidity pool.
    - Groups buyers purchasing in the same slot.
    - Checks recent SOL funding sources for sampled buyers.
    - Does not prove common ownership or guarantee no bundles.
    """

    if not HELIUS_API_KEY:
        return "UNKNOWN", "Helius API key missing"

    try:
        transactions = helius_transactions(pair_address, 100)

        buyers = {}
        slot_buyers = defaultdict(set)

        for tx in transactions:
            if tx.get("type") != "SWAP":
                continue

            slot = tx.get("slot")

            for transfer in tx.get("tokenTransfers", []):
                if transfer.get("mint") != mint:
                    continue

                buyer = transfer.get("toUserAccount")

                if not buyer or buyer == pair_address:
                    continue

                buyers[buyer] = tx

                if slot is not None:
                    slot_buyers[slot].add(buyer)

        if len(buyers) < 5:
            return (
                "UNKNOWN",
                "Not enough identifiable buyers to assess bundling reliably"
            )

        # Same-slot coordinated buying signal.
        same_slot_groups = [
            group for group in slot_buyers.values()
            if len(group) >= 3
        ]

        # Check funding relationships for a sample of buyers.
        funder_recipients = defaultdict(set)

        sampled_buyers = list(buyers.keys())[:MAX_BUYERS_TO_CHECK]

        for buyer in sampled_buyers:
            try:
                history = helius_transactions(buyer, 30)

                for tx in history:
                    for transfer in tx.get("nativeTransfers", []):
                        recipient = transfer.get("toUserAccount")
                        sender = transfer.get("fromUserAccount")
                        amount = transfer.get("amount", 0)

                        if (
                            recipient == buyer
                            and sender
                            and sender != buyer
                            and amount >= 10000000
                        ):
                            funder_recipients[sender].add(buyer)

            except Exception as error:
                print(f"Buyer history unavailable: {error}")

        common_funders = [
            (funder, recipients)
            for funder, recipients in funder_recipients.items()
            if len(recipients) >= 3
        ]

        if same_slot_groups:
            largest_group = max(len(x) for x in same_slot_groups)

            return (
                "REJECT",
                f"Possible bundle: {largest_group} buyers purchased in the same slot"
            )

        if common_funders:
            largest_group = max(
                len(recipients)
                for _, recipients in common_funders
            )

            return (
                "REJECT",
                f"Possible wallet cluster: common funder connected to {largest_group} sampled buyers"
            )

        return (
            "PASS",
            f"No strong bundle/cluster signal in sampled data. Buyers checked: {len(sampled_buyers)}"
        )

    except Exception as error:
        print(f"Anti-bundle check error: {error}")

        return (
            "UNKNOWN",
            "Could not verify bundle/cluster history: " + str(error)[:180]
        )


def analyze_risk(address):
    try:
        response = session.get(
            f"{RUGCHECK}/v1/tokens/{address}/report/summary",
            timeout=20
        )
        response.raise_for_status()

        report = response.json()

        score = report.get("score_normalised")
        risks = report.get("risks") or []
        lp_locked = report.get("lpLockedPct")

        if score is None:
            score_text = "Not available"
            level = "UNKNOWN"
        else:
            score_text = f"{score}/100"
            level = (
                "HIGH RISK" if score >= 50
                else "CAUTION" if score >= 21
                else "LOWER RISK"
            )

        risk_names = [
            item.get("name", "Unknown risk")
            for item in risks[:5]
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
        return "API key missing", "Not available"

    try:
        response = session.post(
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

        accounts = (
            payload.get("result") or {}
        ).get("token_accounts") or []

        if not accounts:
            return "No accounts returned", "Not available"

        def raw_amount(account):
            try:
                return int(account.get("amount", 0))
            except (TypeError, ValueError):
                return 0

        accounts.sort(key=raw_amount, reverse=True)

        lines = []

        for account in accounts[:5]:
            owner = account.get("owner") or "Unknown"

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
    alerts_sent = 0

    print(f"Scanning {len(tokens)} Solana candidates")

    for token in tokens:

        if alerts_sent >= MAX_ALERTS_PER_SCAN:
            break

        address = token.get("tokenAddress")

        if not address or address in seen:
            continue

        try:
            response = session.get(
                f"{DEX}/latest/dex/tokens/{address}",
                timeout=20
            )
            response.raise_for_status()

            pairs = response.json().get("pairs") or []

            pairs = [
                pair for pair in pairs
                if pair.get("chainId") == "solana"
                and (pair.get("liquidity") or {}).get("usd", 0) >= 8000
            ]

            if not pairs:
                continue

            pair = max(
                pairs,
                key=lambda p: (
                    p.get("liquidity") or {}
                ).get("usd", 0)
            )

            liquidity = (
                pair.get("liquidity") or {}
            ).get("usd", 0)

            market_cap = (
                pair.get("marketCap")
                or pair.get("fdv")
                or 0
            )

            volume = (
                pair.get("volume") or {}
            ).get("m5", 0)

            txns = (
                pair.get("txns") or {}
            ).get("m5", {})

            buys = txns.get("buys", 0)
            sells = txns.get("sells", 0)

            created = pair.get("pairCreatedAt")

            if not created:
                continue

            age = (
                time.time() * 1000 - created
            ) / 3600000

            if not (10000 <= market_cap <= 500000):
                continue

            if not (1 <= age <= 720):
                continue

            if buys < 5 or buys <= sells:
                continue

            if volume < 1500:
                continue

            base = pair.get("baseToken") or {}
            name = base.get("name", "Unknown")
            symbol = base.get("symbol", "Unknown")
            chart = pair.get("url", "")
            pair_address = pair.get("pairAddress")

            if not pair_address:
                print(f"Skipping {symbol}: no pool address")
                continue

            # ANTI-BUNDLE + ANTI-CLUSTER SCREENING
            bundle_status, bundle_details = anti_bundle_cluster(
                pair_address,
                address
            )

            print(
                f"Bundle check {symbol}: "
                f"{bundle_status} - {bundle_details}"
            )

            # Strict rule: do not alert if rejected OR unverified.
            if bundle_status != "PASS":
                print(f"Rejected/skipped: {symbol}")
                continue

            fast_message = (
                "⚡ BAFFA FAST ALERT ⚡\n\n"
                f"Token: {name} ({symbol})\n"
                f"Mint: {address}\n"
                f"Market Cap/FDV: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                "🛡️ ANTI-BUNDLE / CLUSTER\n"
                f"Status: {bundle_status}\n"
                f"Details: {bundle_details}\n\n"
                f"Chart: {chart}\n\n"
                "⏳ Full report follows.\n"
                "⚠️ Research only. Not a buy guarantee."
            )

            send_message(fast_message)
            alerts_sent += 1

            print(f"FAST ALERT sent: {symbol}")

            score, level, risk_text, lp_text = analyze_risk(address)
            holder_count, top_holders = analyze_holders(address)

            detail_message = (
                "🔎 BAFFA FULL TOKEN REPORT 🔎\n\n"
                f"Token: {name} ({symbol})\n"
                f"Mint: {address}\n"
                f"Market Cap/FDV: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                "🛡️ ANTI-BUNDLE / CLUSTER\n"
                f"Status: {bundle_status}\n"
                f"Details: {bundle_details}\n\n"
                "🐋 HELIUS HOLDER SNAPSHOT\n"
                f"Holder accounts: {holder_count}\n"
                f"Largest accounts:\n{top_holders}\n\n"
                "🛡️ RUGCHECK\n"
                f"Risk Score: {score}\n"
                f"Risk Level: {level}\n"
                f"LP Locked: {lp_text}\n"
                f"Detected Risks:\n{risk_text}\n\n"
                f"Chart: {chart}\n\n"
                "⚠️ IMPORTANT:\n"
                "This screening is heuristic, not proof of clean ownership.\n"
                "Holder balances do not prove smart-money buying.\n"
                "No signal guarantees profit or safety."
            )

            send_message(detail_message)

            print(f"FULL REPORT sent: {symbol}")

            seen.add(address)
            save_seen(seen)

            time.sleep(1)

        except Exception as error:
            print(f"Token scan error for {address}: {error}")

    save_seen(seen)

    print(f"Scan finished. Alerts sent: {alerts_sent}")


if __name__ == "__main__":
    scan()
