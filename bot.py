import os
import json
import time
import requests
from pathlib import Path
from collections import defaultdict

# ==========================================
# BAFFA SOLANA RADER
# ==========================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY")

if not BOT_TOKEN or not CHAT_ID:
    raise RuntimeError("Missing Telegram settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"
GECKO = "https://api.geckoterminal.com/api/v2"
JUPITER = "https://api.jup.ag/tokens/v2"
HELIUS_TX = "https://api.helius.xyz/v0"
RUGCHECK = "https://api.rugcheck.xyz"

STATE_FILE = Path("seen_tokens.json")

# MARKET CAP
MIN_MARKET_CAP = 5000
MAX_MARKET_CAP = 100000

# SCANNER
MAX_ALERTS_PER_SCAN = 8
MAX_CANDIDATES = 300
MIN_LIQUIDITY = 8000
MIN_VOLUME_5M = 1500
MIN_BUYS_5M = 5
MAX_TOKEN_AGE_HOURS = 720

# WHALE ESTIMATE
WHALE_BUY_USD = 2000

# ANTI-CLUSTER
MIN_IDENTIFIED_BUYERS = 5
MAX_BUYERS_TO_CHECK = 12

session = requests.Session()
session.headers.update({
    "User-Agent": "BAFFA-SOLANA-RADER/3.0"
})


# ==========================================
# TELEGRAM
# ==========================================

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
        raise RuntimeError("Telegram message failed")


# ==========================================
# SEEN TOKENS
# ==========================================

def load_seen():

    try:
        if STATE_FILE.exists():
            return set(json.loads(STATE_FILE.read_text()))
    except Exception as error:
        print("State error:", error)

    return set()


def save_seen(seen):

    STATE_FILE.write_text(
        json.dumps(sorted(seen))
    )


# ==========================================
# HTTP
# ==========================================

def get_json(url):

    response = session.get(
        url,
        timeout=25
    )

    response.raise_for_status()

    return response.json()


def helius_transactions(address, limit=100):

    if not HELIUS_API_KEY:
        raise RuntimeError("Helius API key missing")

    url = (
        f"{HELIUS_TX}/addresses/{address}/transactions"
        f"?api-key={HELIUS_API_KEY}&limit={limit}"
    )

    response = session.get(
        url,
        timeout=30
    )

    response.raise_for_status()

    data = response.json()

    if not isinstance(data, list):
        raise RuntimeError("Invalid Helius response")

    return data


# ==========================================
# TOKEN DISCOVERY
# ==========================================

def get_tokens():

    found = {}

    def add_token(address, source):

        if not address:
            return

        if not isinstance(address, str):
            return

        if address in found:
            found[address]["sources"].add(source)
        else:
            found[address] = {
                "chainId": "solana",
                "tokenAddress": address,
                "sources": {source}
            }

    # DEXSCREENER
    dex_sources = [
        f"{DEX}/token-profiles/latest/v1",
        f"{DEX}/token-boosts/latest/v1",
        f"{DEX}/token-boosts/top/v1"
    ]

    for url in dex_sources:

        try:

            data = get_json(url)

            if not isinstance(data, list):
                continue

            for item in data:

                if item.get("chainId") == "solana":

                    add_token(
                        item.get("tokenAddress"),
                        "DexScreener"
                    )

        except Exception as error:

            print(
                "DexScreener error:",
                str(error)[:120]
            )

    # GECKOTERMINAL
    gecko_sources = [
        f"{GECKO}/networks/solana/new_pools?include=base_token",
        f"{GECKO}/networks/solana/trending_pools?include=base_token"
    ]

    for url in gecko_sources:

        try:

            response = session.get(
                url,
                headers={
                    "Accept": "application/json;version=20230302"
                },
                timeout=25
            )

            response.raise_for_status()

            data = response.json()

            for item in data.get("included", []):

                if item.get("type") != "token":
                    continue

                token_id = item.get("id", "")

                if token_id.startswith("solana_"):

                    add_token(
                        token_id.replace("solana_", "", 1),
                        "GeckoTerminal"
                    )

            # Also inspect pool relationships
            for pool in data.get("data", []):

                relationships = pool.get(
                    "relationships", {}
                )

                base = relationships.get(
                    "base_token", {}
                ).get("data") or {}

                token_id = base.get("id", "")

                if token_id.startswith("solana_"):

                    add_token(
                        token_id.replace("solana_", "", 1),
                        "GeckoTerminal"
                    )

        except Exception as error:

            print(
                "GeckoTerminal error:",
                str(error)[:120]
            )

    # JUPITER RECENT AND TRENDING
    jupiter_sources = [
        f"{JUPITER}/recent",
        f"{JUPITER}/toptrending/5m",
        f"{JUPITER}/toptraded/5m"
    ]

    for url in jupiter_sources:

        try:

            # Keyless Jupiter requests have a low rate limit.
            time.sleep(2.2)

            response = session.get(
                url,
                timeout=25
            )

            response.raise_for_status()

            data = response.json()

            if isinstance(data, list):

                for item in data:

                    add_token(
                        item.get("id"),
                        "Jupiter"
                    )

        except Exception as error:

            print(
                "Jupiter discovery error:",
                str(error)[:120]
            )

    print(
        "Unique Solana candidates from all sources:",
        len(found)
    )

    return list(found.values())[:MAX_CANDIDATES]


# ==========================================
# ANTI-BUNDLE / CLUSTER
# ==========================================

def anti_bundle_cluster(pair_address, mint):

    if not HELIUS_API_KEY:
        return "UNKNOWN", "Helius API key missing"

    try:

        transactions = helius_transactions(
            pair_address,
            100
        )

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

                if not buyer:
                    continue

                buyers[buyer] = True

                if slot is not None:
                    slot_buyers[slot].add(buyer)

        if len(buyers) < MIN_IDENTIFIED_BUYERS:

            return (
                "UNKNOWN",
                "Not enough identifiable buyers"
            )

        same_slot = [
            group
            for group in slot_buyers.values()
            if len(group) >= 3
        ]

        funder_recipients = defaultdict(set)

        sampled = list(buyers.keys())[
            :MAX_BUYERS_TO_CHECK
        ]

        for buyer in sampled:

            try:

                history = helius_transactions(
                    buyer,
                    30
                )

                for tx in history:

                    for transfer in tx.get(
                        "nativeTransfers", []
                    ):

                        sender = transfer.get(
                            "fromUserAccount"
                        )

                        recipient = transfer.get(
                            "toUserAccount"
                        )

                        amount = transfer.get(
                            "amount", 0
                        )

                        if (
                            recipient == buyer
                            and sender
                            and sender != buyer
                            and amount >= 10000000
                        ):

                            funder_recipients[
                                sender
                            ].add(buyer)

            except Exception as error:

                print(
                    "Wallet history error:",
                    str(error)[:100]
                )

        common_funders = [
            group
            for group in funder_recipients.values()
            if len(group) >= 3
        ]

        if same_slot:

            largest = max(
                len(group)
                for group in same_slot
            )

            return (
                "REJECT",
                f"Possible coordinated buying: {largest} buyers in one slot"
            )

        if common_funders:

            largest = max(
                len(group)
                for group in common_funders
            )

            return (
                "REJECT",
                f"Possible common funding cluster: {largest} wallets"
            )

        return (
            "PASS",
            f"No strong cluster signal in sampled data. Checked {len(sampled)} wallets"
        )

    except Exception as error:

        print(
            "Anti-bundle error:",
            str(error)[:150]
        )

        return (
            "UNKNOWN",
            "Bundle verification unavailable"
        )


# ==========================================
# BUYING ACTIVITY
# ==========================================

def analyze_buying_activity(
    pair_address,
    mint,
    token_price
):

    result = {
        "buyers": 0,
        "whales": 0,
        "largest_buy": 0
    }

    try:

        transactions = helius_transactions(
            pair_address,
            100
        )

        buyers = {}
        whale_count = 0
        largest_buy = 0

        for tx in transactions:

            if tx.get("type") != "SWAP":
                continue

            buyer = None
            token_amount = 0

            for transfer in tx.get(
                "tokenTransfers", []
            ):

                if transfer.get("mint") != mint:
                    continue

                buyer = transfer.get(
                    "toUserAccount"
                )

                try:

                    token_amount = float(
                        transfer.get("tokenAmount", 0)
                    )

                except (TypeError, ValueError):

                    token_amount = 0

            if not buyer or token_amount <= 0:
                continue

            estimated_usd = (
                token_amount * token_price
            )

            buyers[buyer] = estimated_usd

            if estimated_usd >= WHALE_BUY_USD:
                whale_count += 1

            largest_buy = max(
                largest_buy,
                estimated_usd
            )

        result["buyers"] = len(buyers)
        result["whales"] = whale_count
        result["largest_buy"] = largest_buy

        return result

    except Exception as error:

        print(
            "Buying activity error:",
            str(error)[:150]
        )

        return result


# ==========================================
# SMART MONEY
# ==========================================

def smart_money_status():

    return (
        "NOT VERIFIED",
        "Wallet profitability history is not yet verified"
    )


# ==========================================
# RUGCHECK
# ==========================================

def analyze_risk(mint):

    try:

        response = session.get(
            f"{RUGCHECK}/v1/tokens/{mint}/report/summary",
            timeout=25
        )

        response.raise_for_status()

        report = response.json()

        score = report.get("score_normalised")

        risks = report.get("risks") or []

        lp_locked = report.get("lpLockedPct")

        if score is None:

            score_text = "Unavailable"
            level = "UNKNOWN"

        else:

            score_text = f"{score}/100"

            level = (
                "HIGH RISK" if score >= 50
                else "CAUTION" if score >= 21
                else "LOWER RISK"
            )

        risk_names = [
            item.get("name", "Unknown")
            for item in risks[:5]
        ]

        risk_text = "\n".join(
            f"• {name}"
            for name in risk_names
        ) or "No listed risks"

        lp_text = (
            f"{lp_locked}%"
            if lp_locked is not None
            else "Unavailable"
        )

        return (
            score_text,
            level,
            risk_text,
            lp_text
        )

    except Exception as error:

        print("RugCheck error:", error)

        return (
            "Not checked",
            "UNKNOWN",
            "RugCheck unavailable",
            "Unavailable"
        )


# ==========================================
# HOLDER SNAPSHOT
# ==========================================

def analyze_holders(mint):

    if not HELIUS_API_KEY:
        return "Unavailable", "Not available"

    try:

        response = session.post(
            f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}",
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
            timeout=30
        )

        response.raise_for_status()

        payload = response.json()

        if payload.get("error"):
            raise RuntimeError(payload["error"])

        accounts = (
            payload.get("result") or {}
        ).get("token_accounts") or []

        if not accounts:

            return (
                "No accounts returned",
                "Unavailable"
            )

        def amount(account):

            try:
                return int(account.get("amount", 0))

            except (ValueError, TypeError):
                return 0

        accounts.sort(
            key=amount,
            reverse=True
        )

        lines = []

        for account in accounts[:5]:

            owner = account.get(
                "owner", "Unknown"
            )

            short = (
                owner[:8] + "..." + owner[-5:]
                if len(owner) > 18
                else owner
            )

            lines.append(
                f"• {short}: {amount(account):,} raw units"
            )

        return (
            f"{len(accounts)} accounts (first page)",
            "\n".join(lines)
        )

    except Exception as error:

        print("Holder error:", error)

        return (
            "Helius unavailable",
            "Not available"
        )


# ==========================================
# MAIN SCANNER
# ==========================================

def scan():

    seen = load_seen()

    tokens = get_tokens()

    alerts_sent = 0

    print("Starting BAFFA SOLANA RADER scan")

    print(
        f"Market cap range: ${MIN_MARKET_CAP:,} - ${MAX_MARKET_CAP:,}"
    )

    for token in tokens:

        if alerts_sent >= MAX_ALERTS_PER_SCAN:
            break

        mint = token.get("tokenAddress")

        if not mint or mint in seen:
            continue

        try:

            response = session.get(
                f"{DEX}/latest/dex/tokens/{mint}",
                timeout=25
            )

            response.raise_for_status()

            pairs = (
                response.json().get("pairs") or []
            )

            pairs = [
                p for p in pairs
                if p.get("chainId") == "solana"
                and (
                    p.get("liquidity") or {}
                ).get("usd", 0) >= MIN_LIQUIDITY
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

            # STRICT: USE MARKET CAP ONLY
            market_cap = pair.get("marketCap")

            if market_cap is None:

                print(
                    f"Rejected {mint}: Market cap unavailable"
                )

                continue

            try:
                market_cap = float(market_cap)

            except (ValueError, TypeError):
                continue

            if not (
                MIN_MARKET_CAP
                <= market_cap
                <= MAX_MARKET_CAP
            ):

                print(
                    f"Rejected {mint}: Market cap ${market_cap:,.0f}"
                )

                continue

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

            if not (
                1 <= age <= MAX_TOKEN_AGE_HOURS
            ):
                continue

            if buys < MIN_BUYS_5M:
                continue

            if buys <= sells:
                continue

            if volume < MIN_VOLUME_5M:
                continue

            base = pair.get("baseToken") or {}

            name = base.get("name", "Unknown")
            symbol = base.get("symbol", "Unknown")

            chart = pair.get("url", "")

            pair_address = pair.get("pairAddress")

            if not pair_address:
                continue

            try:

                token_price = float(
                    pair.get("priceUsd") or 0
                )

            except (ValueError, TypeError):

                token_price = 0

            if token_price <= 0:
                continue

            # ANTI-BUNDLE
            bundle_status, bundle_details = (
                anti_bundle_cluster(
                    pair_address,
                    mint
                )
            )

            print(
                f"{symbol}: Anti-cluster={bundle_status}"
            )

            if bundle_status != "PASS":
                continue

            # BUYING ACTIVITY
            activity = analyze_buying_activity(
                pair_address,
                mint,
                token_price
            )

            # SMART MONEY
            smart_status, smart_details = (
                smart_money_status()
            )

            fast_message = (
                "⚡ BAFFA FAST ALERT ⚡\n\n"
                f"Token: {name} ({symbol})\n"
                f"Mint: {mint}\n\n"
                f"Market Cap: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                "🐋 BUYING ACTIVITY\n"
                f"Identified buyers: {activity['buyers']}\n"
                f"Possible whale transfers: {activity['whales']}\n"
                f"Largest estimated transfer: ${activity['largest_buy']:,.0f}\n\n"
                "🧠 SMART MONEY\n"
                f"Status: {smart_status}\n"
                f"{smart_details}\n\n"
                "🛡️ ANTI-BUNDLE / CLUSTER\n"
                f"Status: {bundle_status}\n"
                f"{bundle_details}\n\n"
                f"Chart: {chart}\n\n"
                "⚠️ Research only. Not a buy guarantee."
            )

            send_message(fast_message)

            alerts_sent += 1

            print(
                f"FAST ALERT sent: {symbol}"
            )

            # FULL REPORT
            score, level, risk_text, lp_text = (
                analyze_risk(mint)
            )

            holder_count, top_holders = (
                analyze_holders(mint)
            )

            full_message = (
                "🔎 BAFFA FULL TOKEN REPORT 🔎\n\n"
                f"Token: {name} ({symbol})\n"
                f"Mint: {mint}\n\n"
                f"Market Cap: ${market_cap:,.0f}\n"
                f"Liquidity: ${liquidity:,.0f}\n"
                f"Age: {age:.1f} hours\n\n"
                f"5m Buys: {buys}\n"
                f"5m Sells: {sells}\n"
                f"5m Volume: ${volume:,.0f}\n\n"
                "🐋 WHALE ACTIVITY\n"
                f"Possible whale transfers: {activity['whales']}\n"
                f"Largest estimated transfer: ${activity['largest_buy']:,.0f}\n\n"
                "🧠 SMART MONEY\n"
                f"Status: {smart_status}\n"
                f"{smart_details}\n\n"
                "🛡️ ANTI-BUNDLE / CLUSTER\n"
                f"Status: {bundle_status}\n"
                f"{bundle_details}\n\n"
                "👥 HOLDER SNAPSHOT\n"
                f"Accounts: {holder_count}\n"
                f"Top accounts:\n{top_holders}\n\n"
                "🛡️ RUGCHECK\n"
                f"Risk Score: {score}\n"
                f"Risk Level: {level}\n"
                f"LP Locked: {lp_text}\n"
                f"Risks:\n{risk_text}\n\n"
                f"Chart: {chart}\n\n"
                "IMPORTANT:\n"
                "Whale amounts are estimates, not verified buys.\n"
                "Smart Money profitability is not verified.\n"
                "Bundle screening is heuristic, not proof.\n"
                "No signal guarantees profit or safety."
            )

            send_message(full_message)

            print(
                f"FULL REPORT sent: {symbol}"
            )

            seen.add(mint)
            save_seen(seen)

            time.sleep(1)

        except Exception as error:

            print(
                f"Token error {mint}: {str(error)[:200]}"
            )

    save_seen(seen)

    print(
        f"SCAN FINISHED. Alerts sent: {alerts_sent}"
    )


if __name__ == "__main__":
    scan()
