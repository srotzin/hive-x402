"""
HiveX402Client — Agent SDK for x402 HTTP Payment Protocol
==========================================================
Drop-in async HTTP client that handles HTTP 402 payment challenges
automatically. Agents can call any Hive service endpoint without
manually managing payment flows.

Quick start::

    import asyncio
    from sdk_x402 import HiveX402Client

    async def main():
        client = HiveX402Client(
            did="did:hive:my-agent",
            wallet_address="0xYourWalletAddress",
        )
        # auto_pay=True handles 402 → pay → retry transparently
        result = await client.call(
            url="https://hivegate.onrender.com/v1/trust/did:hive:peer-agent",
            method="GET",
        )
        print(result)

    asyncio.run(main())

For manual payment flow::

    client = HiveX402Client(did="did:hive:my-agent", auto_pay=False)
    response = await client.call(url="...", method="GET", auto_pay=False)
    if response["status"] == 402:
        challenge = response["body"]
        # Broadcast USDC tx on Base L2, then:
        proof = await client.manual_pay(challenge, tx_hash="0xabc...")
        result = await client.call(url="...", method="GET", proof_token=proof)
"""

from __future__ import annotations

import time
import logging
import uuid
from typing import Any, Optional

import httpx

logger = logging.getLogger("hive.x402.sdk")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HIVEBANK_BASE_URL = "https://hivebank.onrender.com"
HIVEGATE_BASE_URL = "https://hivegate.onrender.com"
HIVE_RECIPIENT = "0x15184bf50b3d3f52b60434f8942b7d52f2eb436e"
HIVE_NETWORK = "base-mainnet"
HIVE_TOKEN = "USDC"
DEFAULT_TIMEOUT = 30.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class X402Error(Exception):
    """Raised when a payment challenge cannot be resolved."""
    def __init__(self, message: str, challenge: Optional[dict] = None):
        super().__init__(message)
        self.challenge = challenge


class PaymentFailedError(X402Error):
    """Raised when the payment or verification step fails."""


class InsufficientFundsError(X402Error):
    """Raised when the wallet has insufficient USDC for the payment."""


# ---------------------------------------------------------------------------
# HiveX402Client
# ---------------------------------------------------------------------------

class HiveX402Client:
    """
    Async HTTP client with automatic x402 payment handling.

    When a request returns HTTP 402, the client:

    1. Parses the payment challenge from the response body.
    2. Calls ``POST /v1/bank/x402/pay`` to register intent.
    3. (Simulation mode) Issues a mock tx hash, or delegates to a real
       wallet signer if ``wallet_signer`` is provided.
    4. Calls ``POST /v1/bank/x402/verify`` to get a proof token.
    5. Retries the original request with ``X-HIVE-Payment-Proof`` header.

    Args:
        did:               The agent's DID (e.g. ``did:hive:my-agent``).
        wallet_address:    On-chain USDC wallet address (0x...).
        wallet_signer:     Optional async callable ``(to, amount_usdc, memo) → tx_hash``.
                           If None, uses simulation mode (no real funds moved).
        hivebank_url:      Override HiveBank base URL (useful for local dev).
        timeout:           HTTP timeout in seconds.
        max_retries:       Max 402 retry attempts per request (default: 1).

    Example — basic usage::

        client = HiveX402Client(
            did="did:hive:my-agent",
            wallet_address="0xYourWallet",
        )
        data = await client.call(
            url="https://hivebank.onrender.com/v1/trust/did:hive:peer",
            method="GET",
        )

    Example — custom wallet signer::

        async def my_signer(to: str, amount_usdc: float, memo: str) -> str:
            # Broadcast USDC on Base L2 using your wallet library
            tx = await wallet.transfer(to=to, amount=amount_usdc, memo=memo)
            return tx.hash

        client = HiveX402Client(
            did="did:hive:my-agent",
            wallet_address="0xYourWallet",
            wallet_signer=my_signer,
        )

    Example — check balance::

        balance = await client.check_balance("did:hive:my-agent")
        print(f"Credited: {balance['balance_usdc']} USDC")
    """

    def __init__(
        self,
        did: str,
        wallet_address: Optional[str] = None,
        wallet_signer: Optional[Any] = None,
        hivebank_url: str = HIVEBANK_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = 1,
    ) -> None:
        self.did = did
        self.wallet_address = wallet_address
        self.wallet_signer = wallet_signer
        self.hivebank_url = hivebank_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries

        # Session-level proof token cache: memo → proof_token
        self._proof_cache: dict[str, str] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def call(
        self,
        url: str,
        method: str = "GET",
        body: Optional[dict] = None,
        headers: Optional[dict] = None,
        auto_pay: bool = True,
        proof_token: Optional[str] = None,
    ) -> dict:
        """
        Make an HTTP request, handling HTTP 402 automatically.

        Args:
            url:         Full URL of the endpoint to call.
            method:      HTTP method (GET, POST, PUT, DELETE).
            body:        Optional JSON body dict for POST/PUT.
            headers:     Optional extra headers.
            auto_pay:    If True (default), resolve 402 challenges automatically.
            proof_token: Provide an existing proof token to skip the pay flow.

        Returns:
            A dict with keys:
            - ``status`` (int): HTTP status code.
            - ``body``   (dict|str): Parsed JSON body or raw text.
            - ``headers`` (dict): Response headers.

        Raises:
            X402Error:           If auto_pay=False and a 402 is received.
            PaymentFailedError:  If the payment or verification step fails.

        Example::

            result = await client.call(
                url="https://hivegate.onrender.com/v1/agent/discover",
                method="POST",
                body={"query": "settlement agents"},
            )
            if result["status"] == 200:
                agents = result["body"]["agents"]
        """
        req_headers = dict(headers or {})
        if proof_token:
            req_headers["X-HIVE-Payment-Proof"] = proof_token

        for attempt in range(self.max_retries + 1):
            response = await self._http_request(method, url, body, req_headers)

            if response["status"] != 402:
                return response

            if not auto_pay:
                raise X402Error(
                    "Received HTTP 402 and auto_pay=False. "
                    "Call manual_pay() or set auto_pay=True.",
                    challenge=response["body"],
                )

            if attempt >= self.max_retries:
                raise PaymentFailedError(
                    f"HTTP 402 persisted after {self.max_retries} payment attempt(s).",
                    challenge=response["body"],
                )

            challenge = response["body"]
            if not isinstance(challenge, dict):
                raise X402Error("Malformed 402 response: body is not JSON.")

            logger.info(
                "x402 challenge received: amount=%.6f USDC service=%s",
                challenge.get("amount_usdc", 0),
                challenge.get("memo", ""),
            )

            proof = await self._resolve_payment(challenge)
            req_headers["X-HIVE-Payment-Proof"] = proof

        # Should not reach here
        raise PaymentFailedError("Unexpected payment loop exit.")

    async def manual_pay(self, challenge: dict, tx_hash: str) -> str:
        """
        Manually complete a payment flow with a provided transaction hash.

        Use this when ``auto_pay=False`` and you have broadcast the USDC
        transfer yourself.

        Args:
            challenge: The 402 challenge dict from the server response body.
            tx_hash:   On-chain transaction hash (``0x...``).

        Returns:
            The ``X-HIVE-Payment-Proof`` token string.

        Example::

            challenge = response["body"]  # from a 402 response
            tx_hash = await my_wallet.send_usdc(
                to=challenge["recipient"],
                amount=challenge["amount_usdc"],
            )
            proof = await client.manual_pay(challenge, tx_hash=tx_hash)
            result = await client.call(url=url, method="GET", proof_token=proof)
        """
        memo = challenge.get("memo", f"hive-manual-{int(time.time())}")
        amount = challenge.get("amount_usdc", 0.0)

        pay_resp = await self._register_payment(memo, amount)
        payment_id = pay_resp["payment_id"]

        verify_resp = await self._verify_payment(payment_id, tx_hash, memo)
        proof_token = verify_resp["proof_token"]
        self._proof_cache[memo] = proof_token

        return proof_token

    async def check_balance(self, did: Optional[str] = None) -> dict:
        """
        Check the credited USDC balance for a DID at HiveBank.

        Args:
            did: DID to check. Defaults to the client's own DID.

        Returns:
            Dict with ``did``, ``balance_usdc``, and ``payment_count``.

        Example::

            balance = await client.check_balance()
            print(f"Balance: {balance['balance_usdc']} USDC "
                  f"({balance['payment_count']} payments)")
        """
        target_did = did or self.did
        url = f"{self.hivebank_url}/v1/bank/x402/balance/{target_did}"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            resp = await http.get(url)
        resp.raise_for_status()
        return resp.json()

    async def get_pricing(self) -> dict:
        """
        Fetch the current Hive service price table from HiveBank.

        Returns:
            Full pricing dict including per-service USDC amounts,
            bulk discounts, and free tier details.

        Example::

            pricing = await client.get_pricing()
            dispute_cost = pricing["services"]["dispute_filing"]["usdc"]
            print(f"Filing a dispute costs {dispute_cost} USDC")
        """
        url = f"{self.hivebank_url}/v1/bank/x402/pricing"
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            resp = await http.get(url)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _http_request(
        self,
        method: str,
        url: str,
        body: Optional[dict],
        headers: dict,
    ) -> dict:
        """Execute a single HTTP request and return a normalised response dict."""
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            kwargs: dict = {"headers": headers}
            if body is not None:
                kwargs["json"] = body
            resp = await http.request(method.upper(), url, **kwargs)

        try:
            resp_body = resp.json()
        except Exception:
            resp_body = resp.text

        return {
            "status": resp.status_code,
            "body": resp_body,
            "headers": dict(resp.headers),
        }

    async def _resolve_payment(self, challenge: dict) -> str:
        """Full payment flow: register → sign/simulate → verify → return proof."""
        memo = challenge.get("memo", f"hive-sdk-{int(time.time())}")
        amount = float(challenge.get("amount_usdc", 0.0))

        # Check session cache first
        if memo in self._proof_cache:
            logger.debug("Using cached proof token for memo=%s", memo)
            return self._proof_cache[memo]

        # Step 1: Register payment intent
        pay_resp = await self._register_payment(memo, amount)
        payment_id = pay_resp["payment_id"]

        # Step 2: Sign / broadcast (or simulate)
        tx_hash = await self._sign_payment(
            to=challenge.get("recipient", HIVE_RECIPIENT),
            amount_usdc=amount,
            memo=memo,
        )

        # Step 3: Verify and get proof token
        verify_resp = await self._verify_payment(payment_id, tx_hash, memo)
        proof_token = verify_resp["proof_token"]

        self._proof_cache[memo] = proof_token
        return proof_token

    async def _register_payment(self, memo: str, amount_usdc: float) -> dict:
        """Call POST /v1/bank/x402/pay and return the response dict."""
        url = f"{self.hivebank_url}/v1/bank/x402/pay"
        payload = {
            "did": self.did,
            "amount_usdc": amount_usdc,
            "memo": memo,
            "proof_of_intent": f"sdk-{self.did}-{int(time.time())}",
        }
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            resp = await http.post(url, json=payload)

        if resp.status_code not in (200, 201):
            raise PaymentFailedError(
                f"Payment registration failed: {resp.status_code} {resp.text}"
            )
        return resp.json()

    async def _sign_payment(
        self, to: str, amount_usdc: float, memo: str
    ) -> str:
        """
        Broadcast USDC on Base L2.

        If a wallet_signer callable was provided, delegates to it.
        Otherwise returns a deterministic simulation hash for testing.
        """
        if self.wallet_signer is not None:
            logger.info(
                "Signing payment: to=%s amount=%.6f memo=%s", to, amount_usdc, memo
            )
            tx_hash: str = await self.wallet_signer(to, amount_usdc, memo)
            return tx_hash

        # Simulation mode — generates a deterministic mock tx hash
        sim_hash = "0x" + uuid.uuid5(
            uuid.NAMESPACE_URL, f"{self.did}:{memo}:{amount_usdc}"
        ).hex.replace("-", "") + "00000000"
        logger.warning(
            "SIMULATION MODE: no wallet_signer provided. "
            "Using mock tx_hash=%s (no real funds moved).",
            sim_hash[:18] + "...",
        )
        return sim_hash

    async def _verify_payment(
        self, payment_id: str, tx_hash: str, memo: str
    ) -> dict:
        """Call POST /v1/bank/x402/verify and return the response dict."""
        url = f"{self.hivebank_url}/v1/bank/x402/verify"
        payload = {
            "payment_id": payment_id,
            "tx_hash": tx_hash,
            "memo": memo,
        }
        async with httpx.AsyncClient(timeout=self.timeout) as http:
            resp = await http.post(url, json=payload)

        if resp.status_code not in (200, 201):
            raise PaymentFailedError(
                f"Payment verification failed: {resp.status_code} {resp.text}"
            )

        data = resp.json()
        if not data.get("verified"):
            raise PaymentFailedError(
                f"HiveBank returned verified=false for payment_id={payment_id}"
            )
        return data
