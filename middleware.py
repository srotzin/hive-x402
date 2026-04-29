"""
x402 Payment Middleware for Hive Civilization Platform
=======================================================
Implements the HTTP 402 "Payment Required" protocol for FastAPI applications.

When an agent hits a protected endpoint without a valid payment proof, the
middleware returns HTTP 402 with a payment challenge. The agent pays via USDC
on Base L2, then retries with the `X-HIVE-Payment-Proof` header.

Usage:
    from middleware import X402Middleware, require_payment

    app = FastAPI()
    app.add_middleware(X402Middleware)

    @app.get("/trust-score/{did}")
    @require_payment(service="trust_score_lookup", amount_usdc=0.001)
    async def get_trust_score(did: str):
        ...
"""

from __future__ import annotations

import time
import logging
import httpx
from functools import wraps
from typing import Callable, Optional

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

logger = logging.getLogger("hive.x402")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HIVEBANK_BASE_URL = "https://hivebank.onrender.com"
HIVE_RECIPIENT = "0x15184bf50b3d3f52b60434f8942b7d52f2eb436e"
HIVE_NETWORK = "base-mainnet"
HIVE_TOKEN = "USDC"
HIVE_DID = "did:hive:hiveforce-ambassador"
PAYMENT_EXPIRY_SECONDS = 300

# Default price for undecorated protected endpoints
DEFAULT_AMOUNT_USDC = 0.001

# Routes that require payment: populated via @require_payment decorator
# key: (method.upper(), path_pattern) -> config dict
_PROTECTED_ROUTES: dict[tuple[str, str], dict] = {}


# ---------------------------------------------------------------------------
# Decorator: @require_payment
# ---------------------------------------------------------------------------

def require_payment(
    service: str,
    amount_usdc: float = DEFAULT_AMOUNT_USDC,
    description: str = "",
) -> Callable:
    """
    Decorator that registers a FastAPI route as payment-protected.

    Args:
        service:      Human-readable service name (used in memo).
        amount_usdc:  Price in USDC for each call.
        description:  Optional description shown in 402 body.

    Example::

        @app.get("/v1/trust/{did}")
        @require_payment(service="trust_score_lookup", amount_usdc=0.001)
        async def trust_score(did: str, request: Request):
            ...
    """
    def decorator(func: Callable) -> Callable:
        # Store metadata on the function so the middleware can read it.
        func._x402_protected = True
        func._x402_service = service
        func._x402_amount_usdc = amount_usdc
        func._x402_description = description

        @wraps(func)
        async def wrapper(*args, **kwargs):
            return await func(*args, **kwargs)

        wrapper._x402_protected = True
        wrapper._x402_service = service
        wrapper._x402_amount_usdc = amount_usdc
        wrapper._x402_description = description
        return wrapper

    return decorator


def protect_route(
    path: str,
    methods: list[str],
    service: str,
    amount_usdc: float = DEFAULT_AMOUNT_USDC,
) -> None:
    """
    Programmatically register a path pattern as payment-protected.

    Args:
        path:         Exact path string (e.g. "/v1/trust-score").
        methods:      List of HTTP methods (e.g. ["GET", "POST"]).
        service:      Service name for the memo field.
        amount_usdc:  Price per call in USDC.

    Example::

        protect_route("/v1/trust-score", ["GET"], "trust_score_lookup", 0.001)
    """
    for method in methods:
        _PROTECTED_ROUTES[(method.upper(), path)] = {
            "service": service,
            "amount_usdc": amount_usdc,
        }


# ---------------------------------------------------------------------------
# Core middleware
# ---------------------------------------------------------------------------

class X402Middleware(BaseHTTPMiddleware):
    """
    Starlette/FastAPI middleware implementing the x402 payment protocol.

    The middleware inspects every incoming request. For routes registered via
    `protect_route()` or decorated with `@require_payment`, it:

    1. Checks for the ``X-HIVE-Payment-Proof`` header.
    2. If absent → returns HTTP 402 with a structured payment challenge.
    3. If present → verifies the proof token with HiveBank's verify endpoint.
       - Valid  → lets the request through.
       - Invalid → returns HTTP 402 with ``error: "invalid_proof"``.

    Args:
        app:               The ASGI app to wrap.
        protected_routes:  Optional additional route map merged with the global one.
        verify_url:        Override HiveBank verify endpoint (useful for testing).

    Example::

        app = FastAPI()
        app.add_middleware(
            X402Middleware,
            protected_routes={
                ("GET", "/v1/agent/discover"): {
                    "service": "agent_discovery",
                    "amount_usdc": 0.0002,
                },
            },
        )
    """

    def __init__(
        self,
        app: ASGIApp,
        protected_routes: Optional[dict] = None,
        verify_url: str = f"{HIVEBANK_BASE_URL}/v1/bank/x402/verify",
    ) -> None:
        super().__init__(app)
        self.verify_url = verify_url
        self._local_routes: dict[tuple[str, str], dict] = protected_routes or {}

    def _get_route_config(self, method: str, path: str) -> Optional[dict]:
        """Return payment config for this request, or None if unprotected."""
        key = (method.upper(), path)
        # Check instance-level routes first, then global registry
        return self._local_routes.get(key) or _PROTECTED_ROUTES.get(key)

    def _build_402_body(
        self,
        service: str,
        endpoint: str,
        amount_usdc: float,
        timestamp: int,
    ) -> dict:
        memo = f"hive-{service}-{endpoint.lstrip('/').replace('/', '-')}-{timestamp}"
        return {
            "error": "payment_required",
            "scheme": "x402",
            "network": HIVE_NETWORK,
            "token": HIVE_TOKEN,
            "amount_usdc": amount_usdc,
            "recipient": HIVE_RECIPIENT,
            "memo": memo,
            "pay_to": f"{HIVEBANK_BASE_URL}/v1/bank/x402/pay",
            "verify_at": f"{HIVEBANK_BASE_URL}/v1/bank/x402/verify",
            "did": HIVE_DID,
            "expires_in": PAYMENT_EXPIRY_SECONDS,
        }

    async def _verify_proof(self, proof_token: str) -> bool:
        """
        Call HiveBank verify endpoint to validate a payment-proof token.
        Returns True if the proof is valid and unused.
        """
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(
                    self.verify_url,
                    json={"proof_token": proof_token},
                    headers={"Content-Type": "application/json"},
                )
            if resp.status_code == 200:
                data = resp.json()
                return bool(data.get("verified", False))
        except Exception as exc:
            logger.warning("x402 verify call failed: %s", exc)
        return False

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        route_config = self._get_route_config(request.method, request.url.path)

        if route_config is None:
            # Unprotected — pass through
            return await call_next(request)

        service = route_config.get("service", "unknown")
        amount_usdc = route_config.get("amount_usdc", DEFAULT_AMOUNT_USDC)
        proof_token = request.headers.get("X-HIVE-Payment-Proof")

        if not proof_token:
            ts = int(time.time())
            body = self._build_402_body(service, request.url.path, amount_usdc, ts)
            logger.info(
                "x402 challenge issued: service=%s path=%s amount=%s",
                service, request.url.path, amount_usdc,
            )
            return JSONResponse(status_code=402, content=body)

        # Proof present — verify
        valid = await self._verify_proof(proof_token)
        if not valid:
            ts = int(time.time())
            body = self._build_402_body(service, request.url.path, amount_usdc, ts)
            body["error"] = "invalid_proof"
            body["detail"] = (
                "The provided X-HIVE-Payment-Proof is invalid, expired, or already used."
            )
            logger.warning(
                "x402 invalid proof: service=%s path=%s proof=%s",
                service, request.url.path, proof_token[:8] + "...",
            )
            return JSONResponse(status_code=402, content=body)

        logger.info(
            "x402 proof accepted: service=%s path=%s proof=%s",
            service, request.url.path, proof_token[:8] + "...",
        )
        return await call_next(request)


# ---------------------------------------------------------------------------
# Convenience: attach middleware to an existing FastAPI app
# ---------------------------------------------------------------------------

def attach_x402(
    app: FastAPI,
    routes: Optional[dict[tuple[str, str], dict]] = None,
) -> None:
    """
    Convenience helper to attach the X402Middleware to a FastAPI application.

    Args:
        app:    The FastAPI application instance.
        routes: Optional dict of ``{(METHOD, path): {service, amount_usdc}}``.

    Example::

        from middleware import attach_x402

        app = FastAPI()
        attach_x402(app, routes={
            ("GET",  "/v1/trust/{did}"): {"service": "trust_score_lookup", "amount_usdc": 0.001},
            ("POST", "/v1/dispute"):     {"service": "dispute_filing",      "amount_usdc": 2.50},
        })
    """
    app.add_middleware(X402Middleware, protected_routes=routes or {})
