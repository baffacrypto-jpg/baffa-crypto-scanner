import os
import json
import time
import base64
import struct
import requests
from pathlib import Path
from collections import defaultdict

# =========================================================
# BAFFA SOLANA RADER - STRICT RUG SHIELD
# =========================================================

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY")

if not BOT_TOKEN or not CHAT_ID or not HELIUS_API_KEY:
    raise RuntimeError("Missing Telegram or Helius settings")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
DEX = "https://api.dexscreener.com"
RUGCHECK = "https://api.rugcheck.xyz"
RPC = f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
HELIUS_TX = "https://api.helius.xyz/v0"

STATE_FILE = Path("seen_tokens.json")

# MARKET CAP
MIN_MARKET_CAP = 5000
MAX_MARKET_CAP = 100000

# TOKEN AGE
MIN_TOKEN_AGE_HOURS = 5
MAX_TOKEN_AGE_HOURS = 720

# MARKET FILTERS
MIN_LIQUIDITY = 8000
MIN_VOLUME_5M = 1500
MIN_BUYS_5M = 5

# SCANNER
MAX_ALERTS_PER_SCAN = 8
MAX_CANDIDATES = 150

# RUG SHIELD
MIN_LP_LOCKED_PCT = 95
MAX_SINGLE_HOLDER_PCT = 20
MAX_TOP10_HOLDERS_PCT = 50

TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"

BURN_ADDRESSES = {
    "11111111111111111111111111111111",
    "1nc1nerator1111111111111111111111111111111",
}

session = requests.Session()
session.headers.update({
    "User-Agent": "BAFFA-SOLANA-RADER/4.0"
})


# =========================================================
# HTTP WITH RETRIES
# =========================================================

def http_json(method, url, **kwargs):

    for attempt in range(3):

        try:

            response = session.request(
                method,
                url,
                timeout=30,
                **kwargs
            )

            if response.status_code == 429:

                wait = int(
                    response.headers.get(
                        "Retry-After",
                        3 + attempt * 5
                    )
                )

                time.sleep(min(wait, 20))
                continue

            response.raise_for_status()

            data = response.json()

            if not isinstance(data, (dict, list)):
                raise RuntimeError("Unexpected API response")

            return data

        except Exception:

            if attempt == 2:
                raise

            time.sleep(2 + attempt * 3)

    raise RuntimeError("API unavailable")


# =========================================================
# SOLANA RPC
# =========================================================

def rpc(method, params):

    data = http_json(
        "POST",
        RPC,
        json={
            "jsonrpc": "2.0",
            "id": "baffa-rader",
            "method": method,
            "params": params
        }
    )

    if data.get("error") or "result" not in data:

        raise RuntimeError(
            f"RPC {method} failed"
        )

    return data["result"]


# =========================================================
# TELEGRAM
# =========================================================

def send_message(message):

    data = http_json(
        "POST",
        f"{TG}/sendMessage",
        json={
            "chat_id": CHAT_ID,
            "text": message,
            "disable_web_page_preview": True
        }
    )

    if not data.get("ok"):
        raise RuntimeError("Telegram send failed")


# =========================================================
# SEEN TOKENS
# =========================================================

def load_seen():

    try:

        if STATE_FILE.exists():

            return set(
                json.loads(
                    STATE_FILE.read_text()
                )
            )

    except Exception as error:

        print("Seen-state error:", error)

    return set()


def save_seen(seen):

    STATE_FILE.write_text(
        json.dumps(sorted(seen))
    )


# =========================================================
# TOKEN DISCOVERY
# =========================================================

def discover_tokens():

    found = {}

    urls = [

        f"{DEX}/token-profiles/latest/v1",

        f"{DEX}/token-boosts/latest/v1",

        f"{DEX}/token-boosts/top/v1",

    ]

    for url in urls:

        try:

            data = http_json("GET", url)

            if isinstance(data, list):

                for item in data:

                    if (
                        item.get("chainId") == "solana"
                        and item.get("tokenAddress")
                    ):

                        found[item["tokenAddress"]] = True

        except Exception as error:

            print(
                "Discovery error:",
                str(error)[:120]
            )

    print(
        "Unique Solana candidates:",
        len(found)
    )

    return list(found)[:MAX_CANDIDATES]


# =========================================================
# HELIUS TRANSACTIONS
# =========================================================

def helius_transactions(address, limit=100):

    url = (
        f"{HELIUS_TX}/addresses/{address}/transactions"
    )

    return http_json(
        "GET",
        url,
        params={
            "api-key": HELIUS_API_KEY,
            "limit": limit
        }
    )


# =========================================================
# MINT ACCOUNT
# =========================================================

def mint_account(mint):

    result = rpc(
        "getAccountInfo",
        [
            mint,
            {
                "encoding": "base64",
                "commitment": "confirmed"
            }
        ]
    )

    value = result.get("value")

    if not value or not value.get("data"):

        raise RuntimeError("Mint account not found")

    raw = base64.b64decode(
        value["data"][0]
    )

    owner = value.get("owner")

    if len(raw) < 82:

        raise RuntimeError("Invalid mint account")

    return raw, owner


# =========================================================
# MINT / FREEZE AUTHORITY + TOKEN-2022
# =========================================================

def check_authorities_and_extensions(mint):

    raw, program_owner = mint_account(mint)

    mint_tag = struct.unpack(
        "<I",
        raw[0:4]
    )[0]

    freeze_tag = struct.unpack(
        "<I",
        raw[46:50]
    )[0]

    if mint_tag != 0:

        return False, "Mint authority still active"

    if freeze_tag != 0:

        return False, "Freeze authority still active"

    if program_owner == TOKEN_2022_PROGRAM:

        if len(raw) > 166:

            account_type = raw[165]
            tlv = raw[166:]

            if account_type != 1:

                return False, "Token-2022 account type unknown"

            if any(byte != 0 for byte in tlv):

                return False, "Token-2022 extension detected"

    elif program_owner != SPL_TOKEN_PROGRAM:

        return False, "Unknown token program"

    return True, "Authorities revoked; no unapproved extensions"


# =========================================================
# REAL TOKEN MINT AGE
# =========================================================

def mint_creation_age_hours(mint):

    before = None
    oldest = None

    for _ in range(12):

        params = [
            mint,
            {
                "limit": 1000,
                "commitment": "confirmed"
            }
        ]

        if before:
            params[1]["before"] = before

        batch = rpc(
            "getSignaturesForAddress",
            params
        )

        if not batch:
            break

        oldest = batch[-1]

        if len(batch) < 1000:
            break

        before = batch[-1]["signature"]

        time.sleep(0.15)

    if not oldest or not oldest.get("blockTime"):

        raise RuntimeError(
            "Mint creation time unavailable"
        )

    return (
        time.time() - int(oldest["blockTime"])
    ) / 3600


# =========================================================
# RUGCHECK FULL REPORT
# =========================================================

def rugcheck_report(mint):

    report = http_json(
        "GET",
        f"{RUGCHECK}/v1/tokens/{mint}/report"
    )

    if not isinstance(report, dict) or not report:

        raise RuntimeError("RugCheck report unavailable")

    return report


def inspect_rugcheck(report):

    risks = report.get("risks")

    if not isinstance(risks, list):

        raise RuntimeError("Risk information missing")

    score = report.get("score_normalised")

    if score is None:

        raise RuntimeError("Risk score missing")

    if float(score) >= 21:

        return False, f"Risk score too high: {score}", score

    dangerous = []

    for risk in risks:

        if not isinstance(risk, dict):
            continue

        level = str(
            risk.get("level", "")
        ).lower()

        name = str(
            risk.get("name", "Unknown")
        )

        if level in ("danger", "critical", "high"):

            dangerous.append(name)

    if dangerous:

        return (
            False,
            "Danger risks: " + ", ".join(dangerous[:5]),
            score
        )

    lp_pct = report.get("lpLockedPct")

    if lp_pct is None:

        raise RuntimeError("LP locked percentage unavailable")

    lp_pct = float(lp_pct)

    if lp_pct < MIN_LP_LOCKED_PCT:

        return (
            False,
            f"LP locked/burned is {lp_pct:.2f}%, below 95%",
            score
        )

    return (
        True,
        f"LP locked/burned: {lp_pct:.2f}%",
        score
    )


# =========================================================
# HOLDER CONCENTRATION
# =========================================================

def holder_concentration(mint, pool_address):

    supply_info = rpc(
        "getTokenSupply",
        [mint, {"commitment": "confirmed"}]
    ).get("value")

    if not supply_info:

        raise RuntimeError("Token supply unavailable")

    supply = int(supply_info["amount"])

    if supply <= 0:

        raise RuntimeError("Invalid token supply")

    largest = rpc(
        "getTokenLargestAccounts",
        [mint, {"commitment": "confirmed"}]
    ).get("value")

    if not isinstance(largest, list) or not largest:

        raise RuntimeError("Largest accounts unavailable")

    addresses = [
        item["address"]
        for item in largest[:20]
        if item.get("address")
    ]

    infos = rpc(
        "getMultipleAccounts",
        [
            addresses,
            {
                "encoding": "jsonParsed",
                "commitment": "confirmed"
            }
        ]
    ).get("value")

    if not isinstance(infos, list) or len(infos) != len(addresses):

        raise RuntimeError("Holder owners unavailable")

    owner_amounts = defaultdict(int)

    excluded = set(BURN_ADDRESSES)

    if pool_address:
        excluded.add(pool_address)

    for address, info in zip(addresses, infos):

        if not info:

            raise RuntimeError("Top holder account missing")

        parsed = (
            info.get("data", {})
            .get("parsed", {})
            .get("info", {})
        )

        owner = parsed.get("owner")

        amount = (
            parsed.get("tokenAmount", {})
            .get("amount")
        )

        if not owner or amount is None:

            raise RuntimeError("Holder data incomplete")

        if owner not in excluded:

            owner_amounts[owner] += int(amount)

    ranked = sorted(
        owner_amounts.values(),
        reverse=True
    )

    top1 = (
        ranked[0] / supply * 100
        if ranked else 0
    )

    top10 = (
        sum(ranked[:10]) / supply * 100
        if ranked else 0
    )

    if top1 > MAX_SINGLE_HOLDER_PCT:

        return False, f"Top holder {top1:.2f}% exceeds 20%"

    if top10 > MAX_TOP10_HOLDERS_PCT:

        return False, f"Top 10 holders {top10:.2f}% exceeds 50%"

    return True, f"Top holder {top1:.2f}%; Top 10 {top10:.2f}%"


# =========================================================
# DEVELOPER WALLET HISTORY
# =========================================================

def verify_developer_history(report, mint):

    creator = report.get("creator")

    if isinstance(creator, dict):

        creator = (
            creator.get("address")
            or creator.get("owner")
        )

    if not isinstance(creator, str) or len(creator) < 30:

        raise RuntimeError("Developer wallet not identified")

    history = helius_transactions(
        creator,
        100
    )

    if not isinstance(history, list) or not history:

        raise RuntimeError("Developer history unavailable")

    outgoing = 0

    for tx in history:

        for transfer in tx.get("tokenTransfers", []):

            if (
                transfer.get("mint") == mint
                and transfer.get("fromUserAccount") == creator
            ):

                outgoing += 1

    if outgoing:

        raise RuntimeError(
            f"Developer has {outgoing} outgoing token transfers"
        )

    return (
        f"Developer history checked: {len(history)} transactions"
    )


# =========================================================
# ANTI-BUNDLE / ANTI-CLUSTER
# =========================================================

def anti_bundle_cluster(pair_address, mint):

    transactions = helius_transactions(
        pair_address,
        100
    )

    buyers = defaultdict(set)
    slot_buyers = defaultdict(set)

    for tx in transactions:

        if tx.get("type") != "SWAP":
            continue

        slot = tx.get("slot")

        for transfer in tx.get("tokenTransfers", []):

            if transfer.get("mint") != mint:
                continue

            buyer = transfer.get("toUserAccount")

            if buyer:

                buyers[buyer].add(
                    tx.get("signature", "")
                )

                if slot is not None:

                    slot_buyers[slot].add(buyer)

    if len(buyers) < 5:

        raise RuntimeError(
            "Not enough identifiable buyers"
        )

    if any(
        len(group) >= 3
        for group in slot_buyers.values()
    ):

        raise RuntimeError(
            "Possible coordinated same-slot buying"
        )

    funders = defaultdict(set)

    for buyer in list(buyers)[:8]:

        history = helius_transactions(
            buyer,
            30
        )

        if not isinstance(history, list) or not history:

            raise RuntimeError(
                "Buyer wallet history unavailable"
            )

        for tx in history:

            for transfer in tx.get("nativeTransfers", []):

                if (
                    transfer.get("toUserAccount") == buyer
                    and transfer.get("fromUserAccount")
                    and int(transfer.get("amount", 0)) >= 10_000_000
                ):

                    funders[
                        transfer["fromUserAccount"]
                    ].add(buyer)

    if any(
        len(group) >= 3
        for group in funders.values()
    ):

        raise RuntimeError(
            "Common-funder cluster detected"
        )

    return (
        f"PASS: {len(buyers)} buyers; no strong cluster detected"
    )


# =========================================================
# MARKET PAIR
# =========================================================

def market_pair(mint):

    data = http_json(
        "GET",
        f"{DEX}/latest/dex/tokens/{mint}"
    )

    pairs = [

        p for p in (data.get("pairs") or [])

        if (
            p.get("chainId") == "solana"
            and p.get("baseToken", {}).get("address") == mint
            and float(
                (p.get("liquidity") or {}).get("usd") or 0
            ) >= MIN_LIQUIDITY
        )
    ]

    if not pairs:
        return None

    return max(
        pairs,
        key=lambda p: float(
            (p.get("liquidity") or {}).get("usd") or 0
        )
    )


# =========================================================
# MAIN SCANNER
# =========================================================

def scan():

    seen = load_seen()

    candidates = discover_tokens()

    alerts_sent = 0

    print("Starting BAFFA SOLANA RADER")

    print("Market cap: $5,000 - $100,000")

    print("Token age: 5 hours - 30 days")

    print("LP minimum: 95%")

    for mint in candidates:

        if alerts_sent >= MAX_ALERTS_PER_SCAN:
            break

        if mint in seen:
            continue

        try:

            pair = market_pair(mint)

            if not pair:
                continue

            # MARKET CAP - NEVER USE FDV
            mc = pair.get("marketCap")

            if mc is None:

                raise RuntimeError(
                    "Market cap unavailable"
                )

            mc = float(mc)

            if not MIN_MARKET_CAP <= mc <= MAX_MARKET_CAP:
                continue

            liquidity = float(
                (pair.get("liquidity") or {}).get("usd") or 0
            )

            volume = float(
                (pair.get("volume") or {}).get("m5") or 0
            )

            txns = (
                pair.get("txns") or {}
            ).get("m5") or {}

            buys = int(txns.get("buys") or 0)

            sells = int(txns.get("sells") or 0)

            if liquidity < MIN_LIQUIDITY:
                continue

            if volume < MIN_VOLUME_5M:
                continue

            if buys < MIN_BUYS_5M:
                continue

            if buys <= sells:
                continue

            # REAL MINT AGE
            age = mint_creation_age_hours(mint)

            if not (
                MIN_TOKEN_AGE_HOURS
                <= age
                <= MAX_TOKEN_AGE_HOURS
            ):

                continue

            name = pair.get(
                "baseToken", {}
            ).get("name", "Unknown")

            symbol = pair.get(
                "baseToken", {}
            ).get("symbol", "Unknown")

            chart = pair.get("url", "")

            pool = pair.get("pairAddress")

            if not pool:

                raise RuntimeError("Pool address missing")

            # SECURITY CHECK 1
            ok, authority_detail = (
                check_authorities_and_extensions(mint)
            )

            if not ok:
                raise RuntimeError(authority_detail)

            # SECURITY CHECK 2
            report = rugcheck_report(mint)

            ok, rug_detail, risk_score = (
                inspect_rugcheck(report)
            )

            if not ok:
                raise RuntimeError(rug_detail)

            # SECURITY CHECK 3
            ok, holder_detail = (
                holder_concentration(mint, pool)
            )

            if not ok:
                raise RuntimeError(holder_detail)

            # SECURITY CHECK 4
            developer_detail = (
                verify_developer_history(report, mint)
            )

            # SECURITY CHECK 5
            cluster_detail = (
                anti_bundle_cluster(pool, mint)
            )

            # SEND ONLY AFTER ALL CHECKS PASS
            message = (
                "⚡ BAFFA SOLANA RADER — PASSED ⚡\n\n"

                f"Token: {name} ({symbol})\n"

                f"Mint: {mint}\n"

                f"Market Cap: ${mc:,.0f}\n"

                f"Liquidity: ${liquidity:,.0f}\n"

                f"Mint Age: {age:.1f} hours\n\n"

                f"5m Buys: {buys}\n"

                f"5m Sells: {sells}\n"

                f"5m Volume: ${volume:,.0f}\n\n"

                "🛡️ SECURITY CHECKS\n"

                f"Authorities: {authority_detail}\n"

                f"RugCheck: {rug_detail}\n"

                f"Risk Score: {risk_score}\n"

                f"Holders: {holder_detail}\n"

                f"Developer: {developer_detail}\n"

                f"Anti-Cluster: {cluster_detail}\n\n"

                f"Chart: {chart}\n\n"

                "⚠️ Research signal only. No guarantee of safety or profit."
            )

            send_message(message)

            alerts_sent += 1

            seen.add(mint)

            save_seen(seen)

            print(
                f"ALERT SENT: {symbol}"
            )

            time.sleep(1)

        except Exception as error:

            print(
                f"REJECTED {mint}: {str(error)[:220]}"
            )

            continue

    save_seen(seen)

    print(
        f"SCAN FINISHED. Alerts sent: {alerts_sent}"
    )


if __name__ == "__main__":

    scan()
