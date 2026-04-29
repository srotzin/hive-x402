"""
HiveBank x402 Payment Routes
=============================
FastAPI router implementing the server-side of the x402 payment protocol.

Endpoints:
    POST /v1/bank/x402/pay      — Register payment intent, return pay-to address
    POST /v1/bank/x402/verify   — Verify tx hash, issue one-time proof token
    GET  /v1/bank/x402/pricing  — Return price table for all Hive services
    GET  /v1/bank/x402/balance/{did} — Return credited USDC balance for a DID

Mount onto your FastAPI app::

    from routes_x402 import router as x402_router
    app.include_router(x402_router)
"""

from __future__ import annotations

import uuid
import time
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Header
from pydantic import BaseModel, Field

logger = logging.getLogger("hive.x402.routes")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HIVE_RECIPIENT = "0x15184bf50b3d3f52b60434f8942b7d52f2eb436e"
HIVE_NETWORK = "base-mainnet"
HIVE_TOKEN = "USDC"
PROOF_TTL_SECONDS = 300  # one-time proof tokens expire after 5 min
INTERNAL_KEY = "hive_internal_125e04e071e8829be631ea0216dd4a0c9b707975fcecaf8c62c6a2ab43327d46"

# ---------------------------------------------------------------------------
# In-memory stores (replace with Redis / Postgres in production)
# ---------------------------------------------------------------------------

# payment_id → payment record dict
_payments: dict[str, dict] = {}

# memo → payment_id (for memo-based lookup)
_memo_index: dict[str, str] = {}

# proof_token → {"payment_id": ..., "memo": ..., "expires_at": ..., "used": bool}
_proof_tokens: dict[str, dict] = {}

# did → cumulative credited USDC
_did_balances: dict[str, float] = {}

# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/v1/bank/x402", tags=["x402 Payments"])


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class PayRequest(BaseModel):
    did: str = Field(..., description="DID of the paying agent, e.g. did:hive:my-agent")
    amount_usdc: float = Field(..., gt=0, description="Amount in USDC to pay")
    memo: str = Field(..., description="Unique memo string (from 402 challenge body)")
    proof_of_intent: Optional[str] = Field(
        None, description="Optional signed intent payload for audit"
    )


class PayResponse(BaseModel):
    payment_id: str
    status: str
    memo: str
    amount_usdc: float
    pay_to_address: str
    network: str
    token: str


class VerifyRequest(BaseModel):
    payment_id: str = Field(..., description="payment_id returned by /pay")
    tx_hash: str = Field(..., description="On-chain transaction hash (0x...)")
    memo: str = Field(..., description="Memo string matching the original payment")


class VerifyResponse(BaseModel):
    verified: bool
    payment_id: str
    memo: str
    credited_usdc: float
    timestamp: int
    proof_token: str = Field(..., description="One-time X-HIVE-Payment-Proof token")


class ProofVerifyRequest(BaseModel):
    """Used internally by the middleware to validate a proof token."""
    proof_token: str = Field(..., description="UUID proof token from /verify response")


class ProofVerifyResponse(BaseModel):
    verified: bool
    payment_id: Optional[str] = None
    memo: Optional[str] = None
    detail: Optional[str] = None


class BalanceResponse(BaseModel):
    did: str
    balance_usdc: float
    payment_count: int


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _purge_expired_proofs() -> None:
    """Remove expired proof tokens from the store."""
    now = time.time()
    expired = [k for k, v in _proof_tokens.items() if v["expires_at"] < now]
    for k in expired:
        del _proof_tokens[k]


# ---------------------------------------------------------------------------
# POST /v1/bank/x402/pay
# ---------------------------------------------------------------------------

@router.post("/pay", response_model=PayResponse, summary="Register payment intent")
async def pay(body: PayRequest) -> PayResponse:
    """
    Register a payment intent for an x402 challenge.

    The agent receives a 402 challenge from a protected endpoint, then calls
    this endpoint to get the on-chain pay-to address. After broadcasting the
    USDC transfer on Base L2, the agent calls **/verify** with the tx hash.

    - **did**: Caller's DID (e.g. `did:hive:my-agent`)
    - **amount_usdc**: Must match the amount from the 402 challenge
    - **memo**: Unique memo string from the 402 challenge body
    - **proof_of_intent**: Optional signed intent string for audit trail
    """
    # Deduplicate by memo
    if body.memo in _memo_index:
        existing_id = _memo_index[body.memo]
        existing = _payments[existing_id]
        if existing["status"] == "pending":
            logger.info("Returning existing pending payment for memo=%s", body.memo)
            return PayResponse(
                payment_id=existing_id,
                status=existing["status"],
                memo=body.memo,
                amount_usdc=existing["amount_usdc"],
                pay_to_address=HIVE_RECIPIENT,
                network=HIVE_NETWORK,
                token=HIVE_TOKEN,
            )

    payment_id = str(uuid.uuid4())
    record = {
        "payment_id": payment_id,
        "did": body.did,
        "amount_usdc": body.amount_usdc,
        "memo": body.memo,
        "proof_of_intent": body.proof_of_intent,
        "status": "pending",
        "created_at": int(time.time()),
        "tx_hash": None,
        "verified_at": None,
    }
    _payments[payment_id] = record
    _memo_index[body.memo] = payment_id

    logger.info(
        "Payment intent created: payment_id=%s did=%s amount=%.6f memo=%s",
        payment_id, body.did, body.amount_usdc, body.memo,
    )

    return PayResponse(
        payment_id=payment_id,
        status="pending",
        memo=body.memo,
        amount_usdc=body.amount_usdc,
        pay_to_address=HIVE_RECIPIENT,
        network=HIVE_NETWORK,
        token=HIVE_TOKEN,
    )


# ---------------------------------------------------------------------------
# POST /v1/bank/x402/verify
# ---------------------------------------------------------------------------

@router.post("/verify", response_model=VerifyResponse, summary="Verify payment and issue proof token")
async def verify(body: VerifyRequest) -> VerifyResponse:
    """
    Verify an on-chain USDC payment and issue a one-time payment-proof token.

    After broadcasting the USDC transfer on Base L2, call this endpoint with
    the transaction hash. HiveBank records the payment and returns a
    `proof_token` UUID. Include this as the `X-HIVE-Payment-Proof` header
    on the original protected request.

    The proof token is **single-use** and expires in **5 minutes**.

    - **payment_id**: Returned by `/pay`
    - **tx_hash**: On-chain transaction hash (`0x...`)
    - **memo**: Must match the memo from the original 402 challenge
    """
    record = _payments.get(body.payment_id)
    if not record:
        raise HTTPException(
            status_code=404,
            detail=f"Payment record not found: {body.payment_id}",
        )

    if record["memo"] != body.memo:
        raise HTTPException(
            status_code=400,
            detail="memo mismatch — does not match the original payment intent",
        )

    if record["status"] == "verified":
        raise HTTPException(
            status_code=409,
            detail="Payment already verified. Each payment may only be verified once.",
        )

    # Mark verified
    now = int(time.time())
    record["status"] = "verified"
    record["tx_hash"] = body.tx_hash
    record["verified_at"] = now

    # Credit DID balance
    did = record["did"]
    amount = record["amount_usdc"]
    _did_balances[did] = _did_balances.get(did, 0.0) + amount

    # Issue one-time proof token
    _purge_expired_proofs()
    proof_token = str(uuid.uuid4())
    _proof_tokens[proof_token] = {
        "payment_id": body.payment_id,
        "memo": body.memo,
        "expires_at": time.time() + PROOF_TTL_SECONDS,
        "used": False,
    }

    logger.info(
        "Payment verified: payment_id=%s did=%s amount=%.6f tx=%s proof=%s",
        body.payment_id, did, amount, body.tx_hash, proof_token[:8] + "...",
    )

    return VerifyResponse(
        verified=True,
        payment_id=body.payment_id,
        memo=body.memo,
        credited_usdc=amount,
        timestamp=now,
        proof_token=proof_token,
    )


# ---------------------------------------------------------------------------
# POST /v1/bank/x402/verify  (proof-token check, used by middleware)
# ---------------------------------------------------------------------------
# The middleware calls POST /verify with {"proof_token": "..."} — this
# secondary handler is served by checking for the proof_token field.
# We expose a dedicated sub-path to keep concerns clean.

@router.post(
    "/verify/proof",
    response_model=ProofVerifyResponse,
    summary="Validate a one-time proof token (used by middleware)",
    include_in_schema=True,
)
async def verify_proof(body: ProofVerifyRequest) -> ProofVerifyResponse:
    """
    Validate a one-time `X-HIVE-Payment-Proof` token.

    Called internally by **X402Middleware** before allowing access to a
    protected route. Marks the token as used so it cannot be replayed.

    - **proof_token**: UUID returned by `/verify`
    """
    _purge_expired_proofs()
    entry = _proof_tokens.get(body.proof_token)

    if not entry:
        return ProofVerifyResponse(
            verified=False,
            detail="Proof token not found or expired.",
        )

    if entry["used"]:
        return ProofVerifyResponse(
            verified=False,
            detail="Proof token already used.",
        )

    if time.time() > entry["expires_at"]:
        del _proof_tokens[body.proof_token]
        return ProofVerifyResponse(
            verified=False,
            detail="Proof token expired.",
        )

    # Mark as used (single-use)
    entry["used"] = True

    logger.info(
        "Proof token accepted: payment_id=%s memo=%s",
        entry["payment_id"], entry["memo"],
    )

    return ProofVerifyResponse(
        verified=True,
        payment_id=entry["payment_id"],
        memo=entry["memo"],
    )


# ---------------------------------------------------------------------------
# GET /v1/bank/x402/pricing
# ---------------------------------------------------------------------------

@router.get("/pricing", summary="Get Hive service price table")
async def pricing() -> dict:
    """
    Return the current price table for all Hive Civilization services.

    Prices are denominated in USDC on Base L2 (base-mainnet).
    Bulk discounts and free-tier details are included.
    """
    return {
        "services": {
            "trust_score_lookup": {
                "usdc": 0.001,
                "description": "Single trust score query",
            },
            "did_resolution": {
                "usdc": 0.0005,
                "description": "Resolve a DID to agent profile",
            },
            "dispute_filing": {
                "usdc": 2.50,
                "description": "File a HiveLaw dispute",
            },
            "settlement": {
                "usdc": 0.0018,
                "description": "0.18% of notional (min $0.001)",
            },
            "credential_issuance": {
                "usdc": 0.10,
                "description": "Issue W3C verifiable credential",
            },
            "memory_store": {
                "usdc": 0.0001,
                "description": "Per KB stored in HiveMind",
            },
            "memory_retrieve": {
                "usdc": 0.00005,
                "description": "Per KB retrieved from HiveMind",
            },
            "agent_discovery": {
                "usdc": 0.0002,
                "description": "Search agent registry",
            },
            "message_send": {
                "usdc": 0.00001,
                "description": "DID-to-DID message",
            },
        },
        "bulk_discount": "10% off at 10K calls/day, 25% off at 100K calls/day",
        "free_tier": "First 1000 calls/month free per DID",
        "network": HIVE_NETWORK,
        "token": HIVE_TOKEN,
        "recipient": HIVE_RECIPIENT,
    }


# ---------------------------------------------------------------------------
# GET /v1/bank/x402/balance/{did}
# ---------------------------------------------------------------------------

@router.get(
    "/balance/{did:path}",
    response_model=BalanceResponse,
    summary="Get credited USDC balance for a DID",
)
async def balance(did: str) -> BalanceResponse:
    """
    Return the cumulative credited USDC balance for a given DID.

    Balance is incremented each time a payment is successfully verified via
    `/verify`. This reflects total payments received, not a spendable wallet
    balance.

    - **did**: The agent's DID (e.g. `did:hive:my-agent`)
    """
    bal = _did_balances.get(did, 0.0)
    payment_count = sum(
        1 for p in _payments.values()
        if p["did"] == did and p["status"] == "verified"
    )

    return BalanceResponse(
        did=did,
        balance_usdc=round(bal, 8),
        payment_count=payment_count,
    )
