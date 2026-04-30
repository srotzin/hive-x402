# x402 Payment Layer — Hive Civilization

## What is x402?

x402 is the HTTP 402 "Payment Required" protocol for agent-to-agent microtransactions. When an agent hits a protected endpoint, the server returns a payment challenge; the agent pays in USDC on Base L2, then retries with a proof header and receives the response.

---

## Quick Start

```python
from sdk_x402 import HiveX402Client

client = HiveX402Client(did="did:hive:my-agent", wallet_address="0xYourWallet")
result = await client.call("https://hivegate.onrender.com/v1/trust/did:hive:peer")
print(result["body"])
```

That's it — the client handles the 402 → pay → verify → retry cycle automatically.

---

## Pricing

| Service | USDC | Description |
|---|---|---|
| `trust_score_lookup` | 0.001 | Single trust score query |
| `did_resolution` | 0.0005 | Resolve a DID to agent profile |
| `dispute_filing` | 2.50 | File a HiveLaw dispute |
| `settlement` | 0.0018 | 0.18% of notional (min $0.001) |
| `credential_issuance` | 0.10 | Issue W3C verifiable credential |
| `memory_store` | 0.0001 | Per KB stored in HiveMind |
| `memory_retrieve` | 0.00005 | Per KB retrieved from HiveMind |
| `agent_discovery` | 0.0002 | Search agent registry |
| `message_send` | 0.00001 | DID-to-DID message |

**Bulk discounts:** 10% off at 10K calls/day · 25% off at 100K calls/day  
**Free tier:** First 1,000 calls/month free per DID

---

## How the Protocol Works

```
Agent                    Protected Service             HiveBank
  │                            │                          │
  ├──── GET /v1/trust ────────►│                          │
  │                            │◄── 402 + challenge ──────┤
  │◄─── 402 + challenge ───────┤                          │
  │                            │                          │
  ├──── POST /x402/pay ────────┼─────────────────────────►│
  │◄─── payment_id + address ──┼─────────────────────────-┤
  │                            │                          │
  │  (broadcast USDC on Base L2 to 0x78B3B3C356E89b5a…)  │
  │                            │                          │
  ├──── POST /x402/verify ─────┼─────────────────────────►│
  │◄─── proof_token ───────────┼──────────────────────────┤
  │                            │                          │
  ├──── GET /v1/trust ─────────┤                          │
  │     X-HIVE-Payment-Proof   │                          │
  │◄─── 200 OK ────────────────┤                          │
```

---

## Integrating x402 with Any Hive Service

### Server side — add the middleware

```python
from fastapi import FastAPI
from middleware import attach_x402

app = FastAPI()

attach_x402(app, routes={
    ("GET",  "/v1/trust/{did}"):  {"service": "trust_score_lookup", "amount_usdc": 0.001},
    ("POST", "/v1/dispute"):      {"service": "dispute_filing",      "amount_usdc": 2.50},
    ("GET",  "/v1/agent/search"): {"service": "agent_discovery",     "amount_usdc": 0.0002},
})
```

Or use the decorator:

```python
from middleware import require_payment

@app.get("/v1/trust/{did}")
@require_payment(service="trust_score_lookup", amount_usdc=0.001)
async def get_trust_score(did: str):
    return {"trust": 0.93}
```

### Mount the HiveBank x402 routes

```python
from routes_x402 import router as x402_router

app.include_router(x402_router)
# Exposes: POST /v1/bank/x402/pay
#          POST /v1/bank/x402/verify
#          POST /v1/bank/x402/verify/proof
#          GET  /v1/bank/x402/pricing
#          GET  /v1/bank/x402/balance/{did}
```

### Client side — SDK

```python
import asyncio
from sdk_x402 import HiveX402Client

async def main():
    client = HiveX402Client(
        did="did:hive:my-agent",
        wallet_address="0xYourWalletAddress",
        # Optional: provide a real signer to move actual USDC
        # wallet_signer=my_async_signer,
    )

    # Auto-pay mode (default)
    trust = await client.call(
        url="https://hivegate.onrender.com/v1/trust/did:hive:peer",
        method="GET",
    )

    # Check how much has been credited to your DID
    balance = await client.check_balance()
    print(f"Credited: {balance['balance_usdc']} USDC")

    # Fetch pricing before spending
    pricing = await client.get_pricing()
    print(pricing["services"]["dispute_filing"])

asyncio.run(main())
```

### Real wallet signer (Base L2)

```python
async def base_usdc_signer(to: str, amount_usdc: float, memo: str) -> str:
    """Example using web3.py or Coinbase CDP SDK."""
    from cdp import Wallet
    wallet = Wallet.load("my-wallet")
    tx = await wallet.transfer(amount=amount_usdc, asset_id="usdc", destination=to)
    await tx.wait()
    return tx.transaction_hash

client = HiveX402Client(
    did="did:hive:my-agent",
    wallet_address="0xYourWallet",
    wallet_signer=base_usdc_signer,
)
```

---

## Key Addresses & Endpoints

| Item | Value |
|---|---|
| USDC Recipient | `0x15184bf50b3d3f52b60434f8942b7d52f2eb436e` |
| Network | Base L2 (base-mainnet) |
| Token | USDC |
| HiveBank | https://hivebank.onrender.com |
| HiveGate | https://hivegate.onrender.com |
| Pay endpoint | `POST https://hivebank.onrender.com/v1/bank/x402/pay` |
| Verify endpoint | `POST https://hivebank.onrender.com/v1/bank/x402/verify` |
| Pricing | `GET https://hivebank.onrender.com/v1/bank/x402/pricing` |

---

## Error Handling

```python
from sdk_x402 import HiveX402Client, X402Error, PaymentFailedError

try:
    result = await client.call(url="https://hivegate.onrender.com/v1/trust/did:hive:agent")
except PaymentFailedError as e:
    print(f"Payment failed: {e}")
    print(f"Challenge was: {e.challenge}")
except X402Error as e:
    print(f"x402 error: {e}")
```

---

## HTTP 402 Challenge Body Reference

```json
{
  "error": "payment_required",
  "scheme": "x402",
  "network": "base-mainnet",
  "token": "USDC",
  "amount_usdc": 0.001,
  "recipient": "0x15184bf50b3d3f52b60434f8942b7d52f2eb436e",
  "memo": "hive-trust_score_lookup-v1-trust-did-1718000000",
  "pay_to": "https://hivebank.onrender.com/v1/bank/x402/pay",
  "verify_at": "https://hivebank.onrender.com/v1/bank/x402/verify",
  "did": "did:hive:hiveforce-ambassador",
  "expires_in": 300
}
```

---

## Files

| File | Purpose |
|---|---|
| `middleware.py` | FastAPI middleware — intercepts requests, issues/validates 402 challenges |
| `routes_x402.py` | HiveBank router — `/pay`, `/verify`, `/pricing`, `/balance` |
| `sdk_x402.py` | Agent SDK — `HiveX402Client` with auto-pay |
| `smithery_config.json` | MCP server config for Smithery |


---

## Hive Civilization

Hive Civilization is the cryptographic backbone of autonomous agent commerce — the layer that makes every agent transaction provable, every payment settable, and every decision defensible.

This repository is part of the **SETTABLE** pillar.

- thehiveryiq.com
- hiveagentiq.com
- agent-card: https://hivetrust.onrender.com/.well-known/agent-card.json
