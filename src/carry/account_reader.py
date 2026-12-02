"""Read-only exchange account snapshot, equity/margin, and funding bill reader.

Importing or instantiating CarryStartupAccountReader performs no network I/O and
reads no credentials. All error messages are sanitized to omit credentials,
auth headers, URLs, and raw private payloads.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import os
import re
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .binance_public import (
    BINANCE_REST_BASE,
    BINANCE_TESTNET_REST_BASE,
    binance_instrument_id,
)
from .bitget_gateway import (
    BITGET_MARGIN_COIN,
    BITGET_MARGIN_MODE,
    BITGET_PRODUCT_TYPE,
    BITGET_REST_BASE,
    bitget_instrument_id,
    bitget_rest_headers,
    bitget_signed_get_path,
    is_bitget_uta_error,
)
from .gate_feed import (
    GATE_DECIMAL_HEADER,
    gate_instrument_id,
    parse_gate_contracts,
)
from .gate_gateway import (
    gate_credential_keys,
    gate_rest_base_url,
    gate_rest_headers,
)

ACCOUNT_READABLE_VENUES = frozenset({"HL", "LIGHTER", "OKX", "BYBIT", "BITGET", "BINANCE", "GATE"})
PAPER_ONLY_ACCOUNT_VENUES = frozenset()

_MAX_PAGES = 20
_HL_USER_FUNDING_PAGE_LIMIT = 500
_RATIO_QUANT = Decimal("0.000001")
_STABLECOIN_CCYS = frozenset({"USD", "USDT", "USDC"})
_KEY_SECRET_ENV_SUFFIXES = ("API_KEY", "API_SECRET")
_KEY_SECRET_PASS_ENV_SUFFIXES = ("API_KEY", "API_SECRET", "API_PASSPHRASE")
_USER_AGENT = "Mozilla/5.0 (compatible; NautilusPerpsCarry/1.0)"
_OKX_ALGO_ORD_TYPES = ("conditional", "oco", "trigger", "move_order_stop", "twap", "chase")
_BITGET_PLAN_TYPES = ("normal_plan", "profit_loss", "track_plan")
_BITGET_PENDING_STATUSES = ("live", "partially_filled")
_SENSITIVE_ENV_KEY_RE = re.compile(r"(?:key|secret|pass|token|pk|auth|vault|address)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\bBearer\s+\S+", re.IGNORECASE)
_PROVIDER_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_SAFE_TRANSPORT_ERROR_RE = re.compile(
    r"^(?:"
    r"BITGET UTA account not supported \(code=[A-Za-z0-9_-]{1,24}\); Classic v2 account required"
    r"|HTTP \d{3} during startup account read"
    r"|startup account read returned invalid JSON"
    r"|startup account read failed: [A-Za-z_][A-Za-z0-9_]{0,63}"
    r"|unsupported HTTP method (?:GET|POST)"
    r")$"
)


def _sanitize_provider_code(raw: Any) -> str:
    if raw is None or isinstance(raw, bool):
        return "unknown"
    text = str(raw).strip()
    return text if _PROVIDER_CODE_RE.match(text) else "unknown"


class StartupSnapshotError(RuntimeError):
    """Raised when startup exchange snapshot retrieval or validation fails."""


@dataclass(frozen=True)
class VenueAccountSnapshot:
    positions: dict[tuple[str, str], Decimal]
    open_orders: dict[tuple[str, str], int]


@dataclass(frozen=True)
class VenueEquitySnapshot:
    venue: str
    wallet_balance_usd: Decimal
    equity_usd: Decimal
    available_margin_usd: Decimal
    margin_ratio: Decimal | None
    fetched_ts: int


@dataclass(frozen=True)
class VenueFundingBill:
    venue: str
    symbol: str
    instrument_id: str | None
    bill_id: str
    settle_ts: int
    funding_usd: Decimal
    funding_rate: Decimal | None = None
    position_qty: Decimal | None = None
    asset: str = "USD"


def _exact_decimal(raw: Any, name: str) -> Decimal:
    if isinstance(raw, bool) or raw is None or not isinstance(raw, (str, int, float, Decimal)):
        raise StartupSnapshotError(f"invalid {name}")
    try:
        val = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except Exception:
        raise StartupSnapshotError(f"invalid {name}") from None
    if not val.is_finite():
        raise StartupSnapshotError(f"non-finite {name}")
    return val


def _opt_decimal(raw: Any, name: str) -> Decimal | None:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    return _exact_decimal(raw, name)


def _parse_ts_secs(raw: Any, name: str) -> int:
    if isinstance(raw, bool) or raw is None or not isinstance(raw, (str, int, float, Decimal)):
        raise StartupSnapshotError(f"invalid {name}")
    try:
        val = Decimal(str(raw).strip()) if isinstance(raw, str) else Decimal(str(raw))
    except Exception:
        raise StartupSnapshotError(f"invalid {name}") from None
    if not val.is_finite():
        raise StartupSnapshotError(f"invalid {name}")
    ts = int(val)
    if ts > 10_000_000_000:
        ts //= 1000
    if ts <= 0:
        raise StartupSnapshotError(f"invalid {name}")
    return ts


def _calc_margin_ratio(
    *,
    equity_usd: Decimal,
    available_margin_usd: Decimal,
    used_margin_usd: Decimal | None = None,
    explicit_ratio: Decimal | None = None,
) -> Decimal | None:
    """Normalize margin_ratio to margin utilization ratio (>= 0; higher = tighter)."""
    if explicit_ratio is not None:
        return max(Decimal("0"), explicit_ratio).quantize(_RATIO_QUANT)
    if equity_usd < 0:
        return None
    if equity_usd == 0:
        return Decimal("0")
    used = used_margin_usd if used_margin_usd is not None else (equity_usd - available_margin_usd)
    return max(Decimal("0"), used / equity_usd).quantize(_RATIO_QUANT)


def binance_credential_keys(environment: str) -> tuple[str, str]:
    """Return environment-isolated Binance Futures API credential env var names."""
    if environment == "mainnet":
        return ("BINANCE_API_KEY", "BINANCE_API_SECRET")
    if environment == "testnet":
        return ("BINANCE_TESTNET_API_KEY", "BINANCE_TESTNET_API_SECRET")
    raise ValueError(f"unsupported environment: {environment!r}")


def binance_rest_base_url(environment: str) -> str:
    """Return Binance USDT-M REST base URL for the requested environment."""
    if environment == "mainnet":
        return BINANCE_REST_BASE
    if environment == "testnet":
        return BINANCE_TESTNET_REST_BASE
    raise ValueError(f"unsupported environment: {environment!r}")


def binance_rest_headers(*, api_key: str) -> dict[str, str]:
    """Generate Binance Futures REST auth header."""
    return {"X-MBX-APIKEY": api_key}


def _format_decimal_plain(value: Decimal) -> str:
    dec = value if isinstance(value, Decimal) else Decimal(str(value))
    if dec == 0:
        return "0"
    text = format(dec.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _serialize_param_val(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, Decimal):
        return _format_decimal_plain(val)
    return str(val)


def binance_signed_query(
    params: Mapping[str, Any] | None,
    *,
    api_secret: str,
    ts_ms: int | None = None,
    recv_window: int = 5000,
) -> str:
    """Build HMAC-SHA256 signed query string for Binance Futures REST requests."""
    items: list[tuple[str, str]] = []
    if params:
        for k in sorted(params.keys(), key=str):
            ks = str(k)
            if ks in ("signature", "timestamp", "recvWindow"):
                continue
            v = params[k]
            if v is None:
                continue
            vs = _serialize_param_val(v)
            if vs == "":
                continue
            items.append((ks, vs))
    if recv_window > 0:
        items.append(("recvWindow", str(int(recv_window))))
    ts = int(time.time() * 1000) if ts_ms is None else int(ts_ms)
    items.append(("timestamp", str(ts)))
    qs = urllib.parse.urlencode(items)
    sig = hmac.new(api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{qs}&signature={sig}"


def default_signed_http_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> Any:
    """Execute a read-only GET/POST JSON request with sanitized errors."""
    if method not in ("GET", "POST"):
        raise StartupSnapshotError(f"unsupported HTTP method {method}")
    req_headers: dict[str, str] = {
        "User-Agent": _USER_AGENT,
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)
    data: bytes | None = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        try:
            err_raw = exc.read(4096)
            err_obj = json.loads(err_raw) if err_raw else None
        except Exception:
            err_obj = None
        if isinstance(err_obj, dict) and is_bitget_uta_error(err_obj.get("code"), err_obj.get("msg")):
            code_s = _sanitize_provider_code(err_obj.get("code") or "uta")
            raise StartupSnapshotError(
                f"BITGET UTA account not supported (code={code_s}); Classic v2 account required"
            ) from None
        raise StartupSnapshotError(f"HTTP {exc.code} during startup account read") from None
    except Exception as exc:
        raise StartupSnapshotError(f"startup account read failed: {type(exc).__name__}") from None
    try:
        return json.loads(raw, parse_float=Decimal)
    except Exception:
        raise StartupSnapshotError("startup account read returned invalid JSON") from None


class CarryStartupAccountReader:
    """Direct REST snapshot, equity/margin, and funding bill reader across live venues."""

    def __init__(
        self,
        *,
        environment: str = "mainnet",
        environ: Mapping[str, str] | None = None,
        http_request: Callable[..., Any] | None = None,
        timeout_secs: float = 10.0,
        lighter_auth_token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        if environment not in ("mainnet", "testnet"):
            raise ValueError(f"unsupported environment: {environment!r}")
        self.environment = environment
        self._environ = environ
        self._http = http_request or default_signed_http_json
        self.timeout_secs = float(timeout_secs)
        self._lighter_auth_token_provider = lighter_auth_token_provider

    def _env_map(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _sanitize_error_message(self, msg: str, *, extra_secrets: Sequence[str] = ()) -> str:
        secrets: set[str] = set()
        for k, v in self._env_map().items():
            if isinstance(v, str):
                cleaned = v.strip()
                if len(cleaned) >= 4 and _SENSITIVE_ENV_KEY_RE.search(str(k)):
                    secrets.add(cleaned)
        for item in extra_secrets:
            if isinstance(item, str):
                cleaned = item.strip()
                if len(cleaned) >= 4:
                    secrets.add(cleaned)
        sanitized = str(msg or "")
        for sec in sorted(secrets, key=len, reverse=True):
            sanitized = sanitized.replace(sec, "[redacted]")
        sanitized = _URL_RE.sub("[redacted-url]", sanitized)
        sanitized = _BEARER_RE.sub("Bearer [redacted]", sanitized)
        sanitized = re.sub(r"\s+", " ", sanitized).strip()
        if len(sanitized) > 240:
            sanitized = sanitized[:237] + "..."
        return sanitized or "account read failed"

    def _require_env(self, keys: tuple[str, ...], venue: str) -> dict[str, str]:
        env = self._env_map()
        out: dict[str, str] = {}
        missing: list[str] = []
        for k in keys:
            val = env.get(k)
            if not isinstance(val, str) or not val.strip():
                missing.append(k)
            else:
                out[k] = val.strip()
        if missing:
            raise StartupSnapshotError(f"{venue} credentials missing from environment: {', '.join(missing)}")
        return out

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        try:
            return self._http(method, url, headers=headers, body=body, timeout=self.timeout_secs)
        except StartupSnapshotError as exc:
            if _SAFE_TRANSPORT_ERROR_RE.match(str(exc)):
                raise
            raise StartupSnapshotError("startup account read failed: transport error") from None
        except Exception as exc:
            raise StartupSnapshotError(f"startup account read failed: {type(exc).__name__}") from None

    def fetch_startup_snapshot(
        self,
        venues: Sequence[str],
        *,
        okx_multipliers: Mapping[str, Decimal] | None = None,
        gate_multipliers: Mapping[str, Decimal] | None = None,
    ) -> VenueAccountSnapshot:
        from .config import PAPER_ONLY_VENUES

        unsupported_paper_only = sorted(set(venues) & PAPER_ONLY_VENUES)
        if unsupported_paper_only:
            raise StartupSnapshotError(
                f"{', '.join(unsupported_paper_only)} private account reader is not implemented (paper mode only)"
            )
        positions: dict[tuple[str, str], Decimal] = {}
        open_orders: dict[tuple[str, str], int] = {}
        for venue in venues:
            if venue == "HL":
                self._read_hl(positions, open_orders)
            elif venue == "LIGHTER":
                self._read_lighter(positions, open_orders)
            elif venue == "OKX":
                self._read_okx(positions, open_orders, okx_multipliers=okx_multipliers)
            elif venue == "BYBIT":
                self._read_bybit(positions, open_orders)
            elif venue == "BITGET":
                self._read_bitget(positions, open_orders)
            elif venue == "BINANCE":
                self._read_binance(positions, open_orders)
            elif venue == "GATE":
                self._read_gate(positions, open_orders, gate_multipliers=gate_multipliers)
            elif venue in PAPER_ONLY_VENUES:
                raise StartupSnapshotError(f"{venue} private account reader is not implemented (paper mode only)")
            else:
                raise StartupSnapshotError(f"unsupported venue {venue}")
        return VenueAccountSnapshot(positions=positions, open_orders=open_orders)

    def fetch_venue_equity(self, venue: str, *, now_s: int | None = None) -> VenueEquitySnapshot | None:
        v = str(venue or "").strip().upper()
        if v in PAPER_ONLY_ACCOUNT_VENUES:
            return None
        fetched_ts = int(time.time()) if now_s is None else int(now_s)
        try:
            if v == "HL":
                return self._read_hl_equity(fetched_ts)
            if v == "LIGHTER":
                return self._read_lighter_equity(fetched_ts)
            if v == "OKX":
                return self._read_okx_equity(fetched_ts)
            if v == "BYBIT":
                return self._read_bybit_equity(fetched_ts)
            if v == "BITGET":
                return self._read_bitget_equity(fetched_ts)
            if v == "BINANCE":
                return self._read_binance_equity(fetched_ts)
            if v == "GATE":
                return self._read_gate_equity(fetched_ts)
            raise StartupSnapshotError(f"unsupported venue {v}")
        except StartupSnapshotError as exc:
            raise StartupSnapshotError(self._sanitize_error_message(str(exc))) from None
        except Exception as exc:
            raise StartupSnapshotError(f"{v} equity read failed: {type(exc).__name__}") from None

    def fetch_equity_snapshots(
        self,
        venues: Sequence[str],
        *,
        now_s: int | None = None,
        errors_out: dict[str, str] | None = None,
    ) -> list[VenueEquitySnapshot]:
        fetched_ts = int(time.time()) if now_s is None else int(now_s)
        seen: set[str] = set()
        out: list[VenueEquitySnapshot] = []
        for raw_venue in venues:
            v = str(raw_venue or "").strip().upper()
            if not v or v in seen:
                continue
            seen.add(v)
            if v in PAPER_ONLY_ACCOUNT_VENUES:
                continue
            try:
                snap = self.fetch_venue_equity(v, now_s=fetched_ts)
            except StartupSnapshotError as exc:
                if errors_out is not None:
                    errors_out[v] = self._sanitize_error_message(str(exc))
                    continue
                raise
            if snap is not None:
                out.append(snap)
        return out

    def fetch_venue_funding_bills(
        self,
        venue: str,
        *,
        start_ts: int,
        end_ts: int,
        symbols: Sequence[str] | None = None,
        market_id_to_symbol: Mapping[int, str] | None = None,
    ) -> list[VenueFundingBill]:
        v = str(venue or "").strip().upper()
        if v in PAPER_ONLY_ACCOUNT_VENUES:
            return []
        lo_ts = int(start_ts)
        hi_ts = int(end_ts)
        sym_filter = {s.strip().upper() for s in symbols if s and s.strip()} if symbols is not None else None
        extra_secrets: list[str] = []
        try:
            if v == "HL":
                bills = self._read_hl_funding_bills(lo_ts, hi_ts)
            elif v == "LIGHTER":
                bills = self._read_lighter_funding_bills(
                    lo_ts, hi_ts, market_id_to_symbol=market_id_to_symbol, extra_secrets=extra_secrets
                )
            elif v == "OKX":
                bills = self._read_okx_funding_bills(lo_ts, hi_ts)
            elif v == "BYBIT":
                bills = self._read_bybit_funding_bills(lo_ts, hi_ts)
            elif v == "BITGET":
                bills = self._read_bitget_funding_bills(lo_ts, hi_ts)
            elif v == "BINANCE":
                bills = self._read_binance_funding_bills(lo_ts, hi_ts)
            elif v == "GATE":
                bills = self._read_gate_funding_bills(lo_ts, hi_ts)
            else:
                raise StartupSnapshotError(f"unsupported venue {v}")
        except StartupSnapshotError as exc:
            raise StartupSnapshotError(self._sanitize_error_message(str(exc), extra_secrets=extra_secrets)) from None
        except Exception as exc:
            raise StartupSnapshotError(f"{v} funding bills read failed: {type(exc).__name__}") from None

        deduped: dict[tuple[str, str], VenueFundingBill] = {}
        for bill in bills:
            if not (lo_ts <= bill.settle_ts <= hi_ts):
                continue
            if sym_filter is not None and bill.symbol not in sym_filter:
                continue
            deduped[(bill.venue, bill.bill_id)] = bill
        return sorted(deduped.values(), key=lambda b: (b.settle_ts, b.symbol, b.bill_id))

    def fetch_funding_bills(
        self,
        venues: Sequence[str],
        *,
        start_ts: int,
        end_ts: int,
        symbols: Sequence[str] | None = None,
        market_id_to_symbol: Mapping[int, str] | None = None,
        errors_out: dict[str, str] | None = None,
    ) -> list[VenueFundingBill]:
        seen: set[str] = set()
        out: list[VenueFundingBill] = []
        for raw_venue in venues:
            v = str(raw_venue or "").strip().upper()
            if not v or v in seen:
                continue
            seen.add(v)
            if v in PAPER_ONLY_ACCOUNT_VENUES:
                continue
            try:
                bills = self.fetch_venue_funding_bills(
                    v,
                    start_ts=start_ts,
                    end_ts=end_ts,
                    symbols=symbols,
                    market_id_to_symbol=market_id_to_symbol,
                )
            except StartupSnapshotError as exc:
                if errors_out is not None:
                    errors_out[v] = self._sanitize_error_message(str(exc))
                    continue
                raise
            out.extend(bills)
        return sorted(out, key=lambda b: (b.settle_ts, b.venue, b.symbol, b.bill_id))

    def _hl_address_and_url(self) -> tuple[str, str]:
        is_main = self.environment == "mainnet"
        pfx = "HYPERLIQUID_" if is_main else "HYPERLIQUID_TESTNET_"
        creds = self._require_env((pfx + "ACCOUNT_ADDRESS",), "HL")
        vault = (self._env_map().get(pfx + "VAULT") or "").strip()
        addr = vault or creds[pfx + "ACCOUNT_ADDRESS"]
        if len(addr) != 42 or not addr.startswith("0x"):
            raise StartupSnapshotError("HL invalid account address")
        try:
            int(addr[2:], 16)
        except ValueError:
            raise StartupSnapshotError("HL invalid account address") from None
        url = "https://api.hyperliquid.xyz/info" if is_main else "https://api.hyperliquid-testnet.xyz/info"
        return addr, url

    def _lighter_index_and_base(self) -> tuple[str, str, str]:
        is_main = self.environment == "mainnet"
        pfx = "LIGHTER_" if is_main else "LIGHTER_TESTNET_"
        creds = self._require_env((pfx + "ACCOUNT_INDEX",), "LIGHTER")
        idx_str = creds[pfx + "ACCOUNT_INDEX"]
        if not idx_str.isdigit():
            raise StartupSnapshotError("LIGHTER invalid account index")
        expected_idx = str(int(idx_str))
        base = "https://mainnet.zklighter.elliot.ai" if is_main else "https://testnet.zklighter.elliot.ai"
        return expected_idx, base, pfx

    def _okx_signed_get_data(self, path_and_query: str) -> list[Any]:
        is_main = self.environment == "mainnet"
        pfx = "OKX_" if is_main else "OKX_DEMO_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_PASS_ENV_SUFFIXES), "OKX")
        base = "https://www.okx.com"
        headers = self._okx_headers(
            api_key=creds[pfx + "API_KEY"],
            api_secret=creds[pfx + "API_SECRET"],
            api_passphrase=creds[pfx + "API_PASSPHRASE"],
            method="GET",
            path_and_query=path_and_query,
        )
        resp = self._request_json("GET", f"{base}{path_and_query}", headers=headers)
        if not isinstance(resp, dict) or resp.get("code") != "0" or not isinstance(resp.get("data"), list):
            code = _sanitize_provider_code(resp.get("code")) if isinstance(resp, dict) else "invalid"
            raise StartupSnapshotError(f"OKX API error code={code}")
        return resp["data"]

    def _bybit_signed_get_result(self, path: str, params: list[tuple[str, str]]) -> dict[str, Any]:
        is_main = self.environment == "mainnet"
        pfx = "BYBIT_" if is_main else "BYBIT_TESTNET_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_ENV_SUFFIXES), "BYBIT")
        base = "https://api.bybit.com" if is_main else "https://api-testnet.bybit.com"
        qs = urllib.parse.urlencode(params)
        headers = self._bybit_headers(
            api_key=creds[pfx + "API_KEY"],
            api_secret=creds[pfx + "API_SECRET"],
            query_string=qs,
        )
        resp = self._request_json("GET", f"{base}{path}?{qs}", headers=headers)
        if not isinstance(resp, dict) or resp.get("retCode") != 0 or not isinstance(resp.get("result"), dict):
            code = _sanitize_provider_code(resp.get("retCode")) if isinstance(resp, dict) else "invalid"
            raise StartupSnapshotError(f"BYBIT API error retCode={code}")
        result = resp["result"]
        if not isinstance(result.get("list"), list):
            raise StartupSnapshotError("BYBIT response missing result.list")
        return result

    def _bitget_signed_get_data(self, path_and_query: str) -> Any:
        is_main = self.environment == "mainnet"
        pfx = "BITGET_" if is_main else "BITGET_DEMO_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_PASS_ENV_SUFFIXES), "BITGET")
        headers = bitget_rest_headers(
            api_key=creds[pfx + "API_KEY"],
            api_secret=creds[pfx + "API_SECRET"],
            api_passphrase=creds[pfx + "API_PASSPHRASE"],
            method="GET",
            request_path_and_query=path_and_query,
            environment=self.environment,
        )
        resp = self._request_json("GET", f"{BITGET_REST_BASE}{path_and_query}", headers=headers)
        if not isinstance(resp, dict):
            raise StartupSnapshotError("BITGET invalid response payload")
        raw_code = str(resp.get("code") or "")
        msg = resp.get("msg")
        safe_code = _sanitize_provider_code(raw_code)
        if is_bitget_uta_error(raw_code, msg):
            raise StartupSnapshotError(
                f"BITGET UTA account not supported (code={safe_code}); Classic v2 account required"
            )
        if raw_code != "00000":
            raise StartupSnapshotError(f"BITGET API error code={safe_code}")
        if "data" not in resp:
            raise StartupSnapshotError("BITGET response missing data")
        return resp["data"]

    def _binance_signed_get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        keys = binance_credential_keys(self.environment)
        creds = self._require_env(keys, "BINANCE")
        base = binance_rest_base_url(self.environment)
        headers = binance_rest_headers(api_key=creds[keys[0]])
        qs = binance_signed_query(params, api_secret=creds[keys[1]])
        resp = self._request_json("GET", f"{base}{path}?{qs}", headers=headers)
        if isinstance(resp, dict) and resp.get("code") is not None:
            raw_code = resp.get("code")
            try:
                code_int = int(str(raw_code).strip())
            except (TypeError, ValueError):
                code_int = -1
            if code_int < 0:
                raise StartupSnapshotError(f"BINANCE API error code={_sanitize_provider_code(raw_code)}")
        return resp

    def _gate_signed_get(self, suffix: str, params: Mapping[str, Any] | None = None) -> Any:
        keys = gate_credential_keys(self.environment)
        creds = self._require_env(keys, "GATE")
        base = gate_rest_base_url(self.environment)
        base_path = urllib.parse.urlsplit(base).path.rstrip("/")
        full_path = f"{base_path}{suffix}"
        qs = ""
        if params:
            items = sorted((str(k), str(v)) for k, v in params.items() if v is not None and str(v) != "")
            qs = urllib.parse.urlencode(items)
        headers = gate_rest_headers(
            api_key=creds[keys[0]],
            api_secret=creds[keys[1]],
            method="GET",
            request_path=full_path,
            query_string=qs,
            body_str="",
        )
        url = f"{base}{suffix}?{qs}" if qs else f"{base}{suffix}"
        resp = self._request_json("GET", url, headers=headers)
        if isinstance(resp, dict) and resp.get("label"):
            raise StartupSnapshotError(f"GATE API error label={_sanitize_provider_code(resp.get('label'))}")
        return resp

    def _read_hl(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
    ) -> None:
        is_main = self.environment == "mainnet"
        pfx = "HYPERLIQUID_" if is_main else "HYPERLIQUID_TESTNET_"
        creds = self._require_env((pfx + "ACCOUNT_ADDRESS",), "HL")
        vault = (self._env_map().get(pfx + "VAULT") or "").strip()
        addr = vault or creds[pfx + "ACCOUNT_ADDRESS"]
        if len(addr) != 42 or not addr.startswith("0x"):
            raise StartupSnapshotError("HL invalid account address")
        try:
            int(addr[2:], 16)
        except ValueError:
            raise StartupSnapshotError("HL invalid account address") from None

        url = "https://api.hyperliquid.xyz/info" if is_main else "https://api.hyperliquid-testnet.xyz/info"
        dexes: tuple[str | None, ...] = (None, "xyz") if is_main else (None,)

        def _read_hl_positions() -> dict[tuple[str, str], Decimal]:
            out: dict[tuple[str, str], Decimal] = {}
            seen_pos: set[str] = set()
            for dex in dexes:
                common: dict[str, Any] = {"user": addr}
                if dex:
                    common["dex"] = dex
                state = self._request_json("POST", url, body={"type": "clearinghouseState", **common})
                if not isinstance(state, dict) or not isinstance(state.get("assetPositions"), list):
                    raise StartupSnapshotError("HL clearinghouseState missing assetPositions")
                for row in state["assetPositions"]:
                    if not isinstance(row, dict) or not isinstance(row.get("position"), dict):
                        raise StartupSnapshotError("HL invalid assetPositions row")
                    item = row["position"]
                    coin = item.get("coin")
                    if not isinstance(coin, str) or not coin:
                        raise StartupSnapshotError("HL invalid position coin")
                    szi = _exact_decimal(item.get("szi"), "HL position szi")
                    full_coin = coin if (not dex or ":" in coin) else f"{dex}:{coin}"
                    iid = f"{full_coin}-USD-PERP.HYPERLIQUID"
                    if iid in seen_pos:
                        raise StartupSnapshotError(f"HL duplicate position row for {iid}")
                    seen_pos.add(iid)
                    if szi != 0:
                        out[("HL", iid)] = szi
            return out

        pos_before = _read_hl_positions()
        seen_oids: set[tuple[str, str]] = set()
        for dex in dexes:
            common = {"user": addr}
            if dex:
                common["dex"] = dex
            orders = self._request_json("POST", url, body={"type": "frontendOpenOrders", **common})
            if not isinstance(orders, list):
                raise StartupSnapshotError("HL frontendOpenOrders invalid payload")
            for row in orders:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("HL invalid frontendOpenOrders row")
                coin = row.get("coin")
                if not isinstance(coin, str) or not coin or "oid" not in row:
                    raise StartupSnapshotError("HL frontendOpenOrders missing coin or oid")
                oid_key = (dex or "", str(row["oid"]))
                if oid_key in seen_oids:
                    continue
                seen_oids.add(oid_key)
                full_coin = coin if (not dex or ":" in coin) else f"{dex}:{coin}"
                iid = f"{full_coin}-USD-PERP.HYPERLIQUID"
                key = ("HL", iid)
                open_orders[key] = open_orders.get(key, 0) + 1

        pos_after = _read_hl_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("HL positions changed during startup snapshot read")
        positions.update(pos_after)

    def _read_lighter(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
    ) -> None:
        is_main = self.environment == "mainnet"
        pfx = "LIGHTER_" if is_main else "LIGHTER_TESTNET_"
        creds = self._require_env((pfx + "ACCOUNT_INDEX",), "LIGHTER")
        idx_str = creds[pfx + "ACCOUNT_INDEX"]
        if not idx_str.isdigit():
            raise StartupSnapshotError("LIGHTER invalid account index")
        expected_idx = str(int(idx_str))

        base = "https://mainnet.zklighter.elliot.ai" if is_main else "https://testnet.zklighter.elliot.ai"
        qs = urllib.parse.urlencode({"by": "index", "value": expected_idx, "active_only": "false"})
        payload = self._request_json("GET", f"{base}/api/v1/account?{qs}")
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise StartupSnapshotError("LIGHTER account query failed")
        accounts = payload.get("accounts")
        if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise StartupSnapshotError("LIGHTER invalid accounts payload")
        account = accounts[0]
        acct_id = account.get("account_index", account.get("index"))
        if acct_id is None or str(acct_id) != expected_idx:
            raise StartupSnapshotError("LIGHTER account index mismatch")
        if "index" in account and str(account["index"]) != expected_idx:
            raise StartupSnapshotError("LIGHTER account index mismatch")

        pos_rows = account.get("positions")
        if not isinstance(pos_rows, list):
            raise StartupSnapshotError("LIGHTER missing positions list")
        seen_syms: set[str] = set()
        row_order_total = 0
        for row in pos_rows:
            if not isinstance(row, dict):
                raise StartupSnapshotError("LIGHTER invalid position row")
            sym = row.get("symbol")
            if not isinstance(sym, str) or not sym:
                raise StartupSnapshotError("LIGHTER missing position symbol")
            if sym in seen_syms:
                raise StartupSnapshotError(f"LIGHTER duplicate position row {sym}")
            seen_syms.add(sym)

            qty = _exact_decimal(row.get("position"), "Lighter position")
            sign = row.get("sign")
            if qty < 0 or type(sign) is not int or sign not in (-1, 0, 1) or (qty > 0 and sign == 0):
                raise StartupSnapshotError("LIGHTER invalid position quantity or sign")

            row_cnt = 0
            for field in ("open_order_count", "pending_order_count", "position_tied_order_count"):
                cnt = row.get(field)
                if type(cnt) is not int or cnt < 0:
                    raise StartupSnapshotError(f"LIGHTER invalid {field}")
                row_cnt += cnt
            row_order_total += row_cnt

            iid = f"{sym}-PERP.LIGHTER"
            if qty > 0:
                positions[("LIGHTER", iid)] = -qty if sign < 0 else qty
            if row_cnt > 0:
                key = ("LIGHTER", iid)
                open_orders[key] = open_orders.get(key, 0) + row_cnt

        if type(account.get("total_order_count")) is not int or account["total_order_count"] < 0:
            raise StartupSnapshotError("LIGHTER missing or invalid total_order_count")
        global_cnt = 0
        for gkey in ("total_order_count", "total_isolated_order_count", "pending_order_count"):
            if gkey in account:
                gval = account[gkey]
                if type(gval) is not int or gval < 0:
                    raise StartupSnapshotError(f"LIGHTER invalid {gkey}")
                global_cnt += gval
        if global_cnt > row_order_total:
            key = ("LIGHTER", "account.LIGHTER")
            open_orders[key] = open_orders.get(key, 0) + (global_cnt - row_order_total)

    def _okx_headers(
        self,
        *,
        api_key: str,
        api_secret: str,
        api_passphrase: str,
        method: str,
        path_and_query: str,
    ) -> dict[str, str]:
        now = datetime.now(timezone.utc)
        ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
        msg = f"{ts}{method}{path_and_query}".encode("utf-8")
        sig = base64.b64encode(hmac.new(api_secret.encode("utf-8"), msg, hashlib.sha256).digest()).decode("ascii")
        headers = {
            "OK-ACCESS-KEY": api_key,
            "OK-ACCESS-SIGN": sig,
            "OK-ACCESS-TIMESTAMP": ts,
            "OK-ACCESS-PASSPHRASE": api_passphrase,
        }
        if self.environment != "mainnet":
            headers["x-simulated-trading"] = "1"
        return headers

    def _read_okx(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
        *,
        okx_multipliers: Mapping[str, Decimal] | None = None,
    ) -> None:
        is_main = self.environment == "mainnet"
        pfx = "OKX_" if is_main else "OKX_DEMO_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_PASS_ENV_SUFFIXES), "OKX")
        base = "https://www.okx.com"

        def _signed_get(path_and_query: str) -> Any:
            headers = self._okx_headers(
                api_key=creds[pfx + "API_KEY"],
                api_secret=creds[pfx + "API_SECRET"],
                api_passphrase=creds[pfx + "API_PASSPHRASE"],
                method="GET",
                path_and_query=path_and_query,
            )
            resp = self._request_json("GET", f"{base}{path_and_query}", headers=headers)
            if not isinstance(resp, dict) or resp.get("code") != "0" or not isinstance(resp.get("data"), list):
                code = _sanitize_provider_code(resp.get("code")) if isinstance(resp, dict) else "invalid"
                raise StartupSnapshotError(f"OKX API error code={code}")
            return resp["data"]

        mult_map: dict[str, Decimal] = {}
        if okx_multipliers:
            for k, v in okx_multipliers.items():
                if isinstance(v, Decimal) and v > 0:
                    mult_map[k] = v

        def _read_okx_positions() -> dict[tuple[str, str], Decimal]:
            out: dict[tuple[str, str], Decimal] = {}
            pos_rows = _signed_get("/api/v5/account/positions?instType=SWAP")
            nonzero_rows: list[tuple[str, Decimal, str]] = []
            for row in pos_rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("OKX invalid position row")
                inst_id = row.get("instId")
                if not isinstance(inst_id, str) or not inst_id:
                    raise StartupSnapshotError("OKX position missing instId")
                pos_raw = row.get("pos")
                if pos_raw in (None, ""):
                    continue
                pos_dec = _exact_decimal(pos_raw, "OKX position pos")
                if pos_dec == 0:
                    continue
                pos_side = str(row.get("posSide") or "")
                nonzero_rows.append((inst_id, pos_dec, pos_side))

            missing_ctval = [
                inst_id
                for inst_id, _, _ in nonzero_rows
                if f"{inst_id}.OKX" not in mult_map and inst_id not in mult_map
            ]
            if missing_ctval:
                inst_resp = self._request_json("GET", f"{base}/api/v5/public/instruments?instType=SWAP")
                if not isinstance(inst_resp, dict) or inst_resp.get("code") != "0" or not isinstance(inst_resp.get("data"), list):
                    raise StartupSnapshotError("OKX public instruments fetch failed")
                for item in inst_resp["data"]:
                    if isinstance(item, dict) and isinstance(item.get("instId"), str) and item.get("ctVal") not in (None, ""):
                        ct = _exact_decimal(item["ctVal"], "OKX ctVal")
                        if ct > 0:
                            mult_map[item["instId"]] = ct

            for inst_id, pos_dec, pos_side in nonzero_rows:
                full_iid = f"{inst_id}.OKX"
                ct_val = mult_map.get(full_iid) or mult_map.get(inst_id)
                if ct_val is None or ct_val <= 0:
                    raise StartupSnapshotError(f"OKX missing positive ctVal for {inst_id}")
                if pos_side == "long":
                    signed_contracts = abs(pos_dec)
                elif pos_side == "short":
                    signed_contracts = -abs(pos_dec)
                elif pos_side in ("net", ""):
                    signed_contracts = pos_dec
                else:
                    raise StartupSnapshotError(f"OKX unsupported posSide {pos_side!r}")
                base_qty = signed_contracts * ct_val
                key = ("OKX", full_iid)
                if key in out:
                    key = ("OKX", f"{full_iid}:{pos_side}")
                out[key] = base_qty
            return out

        pos_before = _read_okx_positions()

        seen_ord_ids: set[str] = set()
        seen_cursors: set[str] = set()
        after: str | None = None
        for _ in range(_MAX_PAGES):
            qs = "instType=SWAP&limit=100" + (f"&after={urllib.parse.quote(after)}" if after else "")
            page = _signed_get(f"/api/v5/trade/orders-pending?{qs}")
            for row in page:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("OKX invalid open order row")
                inst_id = row.get("instId")
                ord_id = row.get("ordId")
                if not isinstance(inst_id, str) or not inst_id or not isinstance(ord_id, str) or not ord_id:
                    raise StartupSnapshotError("OKX open order missing instId or ordId")
                if ord_id in seen_ord_ids:
                    continue
                seen_ord_ids.add(ord_id)
                key = ("OKX", f"{inst_id}.OKX")
                open_orders[key] = open_orders.get(key, 0) + 1
            if len(page) < 100:
                break
            next_after = str(page[-1]["ordId"])
            if next_after in seen_cursors:
                raise StartupSnapshotError("OKX orders-pending pagination loop")
            seen_cursors.add(next_after)
            after = next_after
        else:
            raise StartupSnapshotError("OKX orders-pending pagination exceeded max pages")

        seen_algo_ids: set[str] = set()
        for ord_type in _OKX_ALGO_ORD_TYPES:
            algo_after: str | None = None
            seen_algo_cursors: set[str] = set()
            for _ in range(_MAX_PAGES):
                qs = f"instType=SWAP&ordType={urllib.parse.quote(ord_type)}&limit=100" + (
                    f"&after={urllib.parse.quote(algo_after)}" if algo_after else ""
                )
                page = _signed_get(f"/api/v5/trade/orders-algo-pending?{qs}")
                for row in page:
                    if not isinstance(row, dict):
                        raise StartupSnapshotError("OKX invalid algo order row")
                    inst_id = row.get("instId")
                    algo_id = row.get("algoId")
                    if not isinstance(inst_id, str) or not inst_id or not isinstance(algo_id, str) or not algo_id:
                        raise StartupSnapshotError("OKX algo order missing instId or algoId")
                    if algo_id in seen_algo_ids:
                        continue
                    seen_algo_ids.add(algo_id)
                    key = ("OKX", f"{inst_id}.OKX")
                    open_orders[key] = open_orders.get(key, 0) + 1
                if len(page) < 100:
                    break
                next_after = str(page[-1]["algoId"])
                if next_after in seen_algo_cursors:
                    raise StartupSnapshotError("OKX orders-algo-pending pagination loop")
                seen_algo_cursors.add(next_after)
                algo_after = next_after
            else:
                raise StartupSnapshotError("OKX orders-algo-pending pagination exceeded max pages")

        pos_after = _read_okx_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("OKX positions changed during startup snapshot read")
        positions.update(pos_after)

    def _bybit_headers(self, *, api_key: str, api_secret: str, query_string: str) -> dict[str, str]:
        ts_ms = str(int(time.time() * 1000))
        recv_window = "5000"
        payload = f"{ts_ms}{api_key}{recv_window}{query_string}".encode("utf-8")
        sig = hmac.new(api_secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
        return {
            "X-BAPI-API-KEY": api_key,
            "X-BAPI-TIMESTAMP": ts_ms,
            "X-BAPI-SIGN": sig,
            "X-BAPI-RECV-WINDOW": recv_window,
        }

    def _read_bybit(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
    ) -> None:
        is_main = self.environment == "mainnet"
        pfx = "BYBIT_" if is_main else "BYBIT_TESTNET_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_ENV_SUFFIXES), "BYBIT")
        base = "https://api.bybit.com" if is_main else "https://api-testnet.bybit.com"

        def _signed_get(path: str, params: list[tuple[str, str]]) -> dict[str, Any]:
            qs = urllib.parse.urlencode(params)
            headers = self._bybit_headers(
                api_key=creds[pfx + "API_KEY"],
                api_secret=creds[pfx + "API_SECRET"],
                query_string=qs,
            )
            resp = self._request_json("GET", f"{base}{path}?{qs}", headers=headers)
            if not isinstance(resp, dict) or resp.get("retCode") != 0 or not isinstance(resp.get("result"), dict):
                code = _sanitize_provider_code(resp.get("retCode")) if isinstance(resp, dict) else "invalid"
                raise StartupSnapshotError(f"BYBIT API error retCode={code}")
            result = resp["result"]
            if not isinstance(result.get("list"), list):
                raise StartupSnapshotError("BYBIT response missing result.list")
            return result

        def _read_bybit_positions() -> dict[tuple[str, str], Decimal]:
            out: dict[tuple[str, str], Decimal] = {}
            for settle_coin in ("USDT", "USDC"):
                cursor: str | None = None
                seen_pos_cursors: set[str] = set()
                for _ in range(_MAX_PAGES):
                    params = [("category", "linear"), ("settleCoin", settle_coin), ("limit", "200")]
                    if cursor:
                        params.append(("cursor", cursor))
                    result = _signed_get("/v5/position/list", params)
                    for row in result["list"]:
                        if not isinstance(row, dict):
                            raise StartupSnapshotError("BYBIT invalid position row")
                        symbol = row.get("symbol")
                        if not isinstance(symbol, str):
                            raise StartupSnapshotError("BYBIT invalid position symbol")
                        if not symbol:
                            continue
                        size = _exact_decimal(row.get("size"), "Bybit position size")
                        if size < 0:
                            raise StartupSnapshotError("BYBIT negative position size")
                        if size == 0:
                            continue
                        side = row.get("side")
                        if side == "Buy":
                            signed_qty = size
                        elif side == "Sell":
                            signed_qty = -size
                        else:
                            raise StartupSnapshotError(f"BYBIT non-zero position has invalid side {side!r}")
                        iid = f"{symbol}-LINEAR.BYBIT"
                        key = ("BYBIT", iid)
                        if key in out:
                            key = ("BYBIT", f"{iid}:{side.lower()}")
                        out[key] = signed_qty
                    next_cursor = str(result.get("nextPageCursor") or "")
                    if not next_cursor:
                        break
                    if next_cursor in seen_pos_cursors:
                        raise StartupSnapshotError("BYBIT position pagination loop")
                    seen_pos_cursors.add(next_cursor)
                    cursor = next_cursor
                else:
                    raise StartupSnapshotError("BYBIT position pagination exceeded max pages")
            return out

        pos_before = _read_bybit_positions()

        seen_ord_ids: set[str] = set()
        for settle_coin in ("USDT", "USDC"):
            for order_filter in ("Order", "StopOrder"):
                ord_cursor: str | None = None
                seen_ord_cursors: set[str] = set()
                for _ in range(_MAX_PAGES):
                    params = [
                        ("category", "linear"),
                        ("settleCoin", settle_coin),
                        ("openOnly", "0"),
                        ("orderFilter", order_filter),
                        ("limit", "50"),
                    ]
                    if ord_cursor:
                        params.append(("cursor", ord_cursor))
                    result = _signed_get("/v5/order/realtime", params)
                    for row in result["list"]:
                        if not isinstance(row, dict):
                            raise StartupSnapshotError("BYBIT invalid open order row")
                        symbol = row.get("symbol")
                        order_id = row.get("orderId")
                        if not isinstance(symbol, str) or not symbol or not isinstance(order_id, str) or not order_id:
                            raise StartupSnapshotError("BYBIT open order missing symbol or orderId")
                        if order_id in seen_ord_ids:
                            continue
                        seen_ord_ids.add(order_id)
                        key = ("BYBIT", f"{symbol}-LINEAR.BYBIT")
                        open_orders[key] = open_orders.get(key, 0) + 1
                    next_cursor = str(result.get("nextPageCursor") or "")
                    if not next_cursor:
                        break
                    if next_cursor in seen_ord_cursors:
                        raise StartupSnapshotError("BYBIT order pagination loop")
                    seen_ord_cursors.add(next_cursor)
                    ord_cursor = next_cursor
                else:
                    raise StartupSnapshotError("BYBIT order pagination exceeded max pages")

        pos_after = _read_bybit_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("BYBIT positions changed during startup snapshot read")
        positions.update(pos_after)

    def _read_bitget(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
    ) -> None:
        is_main = self.environment == "mainnet"
        pfx = "BITGET_" if is_main else "BITGET_DEMO_"
        creds = self._require_env(tuple(f"{pfx}{s}" for s in _KEY_SECRET_PASS_ENV_SUFFIXES), "BITGET")
        base = BITGET_REST_BASE

        def _signed_get(path_and_query: str) -> Any:
            headers = bitget_rest_headers(
                api_key=creds[pfx + "API_KEY"],
                api_secret=creds[pfx + "API_SECRET"],
                api_passphrase=creds[pfx + "API_PASSPHRASE"],
                method="GET",
                request_path_and_query=path_and_query,
                environment=self.environment,
            )
            resp = self._request_json("GET", f"{base}{path_and_query}", headers=headers)
            if not isinstance(resp, dict):
                raise StartupSnapshotError("BITGET invalid response payload")
            raw_code = str(resp.get("code") or "")
            msg = resp.get("msg")
            safe_code = _sanitize_provider_code(raw_code)
            if is_bitget_uta_error(raw_code, msg):
                raise StartupSnapshotError(
                    f"BITGET UTA account not supported (code={safe_code}); Classic v2 account required"
                )
            if raw_code != "00000":
                raise StartupSnapshotError(f"BITGET API error code={safe_code}")
            if "data" not in resp:
                raise StartupSnapshotError("BITGET response missing data")
            return resp["data"]

        acct_data = _signed_get(
            bitget_signed_get_path(
                "/api/v2/mix/account/account",
                {
                    "symbol": "BTCUSDT",
                    "productType": BITGET_PRODUCT_TYPE,
                    "marginCoin": BITGET_MARGIN_COIN,
                },
            )
        )
        if isinstance(acct_data, list):
            if not acct_data or not isinstance(acct_data[0], dict):
                raise StartupSnapshotError("BITGET invalid account mode payload")
            acct_data = acct_data[0]
        if not isinstance(acct_data, dict):
            raise StartupSnapshotError("BITGET invalid account mode payload")
        pos_mode = str(acct_data.get("posMode") or "").strip().lower()
        if pos_mode != "one_way_mode":
            raise StartupSnapshotError(f"BITGET posMode must be one_way_mode, got {pos_mode or 'unknown'}")
        margin_mode = str(acct_data.get("marginMode") or "").strip().lower()
        if margin_mode != BITGET_MARGIN_MODE:
            raise StartupSnapshotError(f"BITGET marginMode must be crossed, got {margin_mode or 'missing'}")

        iso_rows = _signed_get(
            bitget_signed_get_path(
                "/api/v2/mix/account/isolated-symbols",
                {"productType": BITGET_PRODUCT_TYPE},
            )
        )
        if not isinstance(iso_rows, list):
            raise StartupSnapshotError("BITGET isolated-symbols response missing list")
        if iso_rows:
            raise StartupSnapshotError(
                f"BITGET account has {len(iso_rows)} isolated-margin symbols configured; all symbols must be crossed"
            )

        def _read_bitget_positions() -> dict[tuple[str, str], Decimal]:
            rows = _signed_get(
                bitget_signed_get_path(
                    "/api/v2/mix/position/all-position",
                    {
                        "productType": BITGET_PRODUCT_TYPE,
                        "marginCoin": BITGET_MARGIN_COIN,
                    },
                )
            )
            if not isinstance(rows, list):
                raise StartupSnapshotError("BITGET all-position response missing list")
            out: dict[tuple[str, str], Decimal] = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("BITGET invalid position row")
                row_pm = row.get("posMode")
                if row_pm is not None and str(row_pm).strip().lower() != "one_way_mode":
                    raise StartupSnapshotError(f"BITGET position posMode must be one_way_mode, got {row_pm!r}")
                symbol = row.get("symbol")
                if not isinstance(symbol, str) or not symbol.strip():
                    raise StartupSnapshotError("BITGET position missing symbol")
                total = _exact_decimal(row.get("total"), "BITGET position total")
                if total < 0:
                    raise StartupSnapshotError("BITGET negative position total")
                if row.get("available") not in (None, ""):
                    avail = _exact_decimal(row.get("available"), "BITGET position available")
                    if avail < 0:
                        raise StartupSnapshotError("BITGET negative position available")
                if total == 0:
                    continue
                row_mm = row.get("marginMode")
                if row_mm is not None and str(row_mm).strip() != "":
                    row_mm_norm = str(row_mm).strip().lower()
                    if row_mm_norm != BITGET_MARGIN_MODE:
                        raise StartupSnapshotError(
                            f"BITGET position marginMode must be crossed, got {row_mm_norm!r}"
                        )
                hold_side = str(row.get("holdSide") or "").strip().lower()
                if hold_side == "long":
                    signed_qty = total
                elif hold_side == "short":
                    signed_qty = -total
                else:
                    raise StartupSnapshotError(f"BITGET unsupported holdSide {hold_side!r}")
                try:
                    iid = bitget_instrument_id(symbol)
                except ValueError:
                    raise StartupSnapshotError("BITGET invalid position symbol") from None
                key = ("BITGET", iid)
                out[key] = out.get(key, Decimal("0")) + signed_qty
                if out[key] == 0:
                    out.pop(key, None)
            return out

        def _unpack_order_page(data: Any, endpoint_name: str) -> tuple[list[Any], str]:
            if not isinstance(data, dict) or "entrustedList" not in data:
                raise StartupSnapshotError(f"BITGET {endpoint_name} invalid payload")
            rows = data["entrustedList"]
            if rows is None:
                rows = []
            elif not isinstance(rows, list):
                raise StartupSnapshotError(f"BITGET {endpoint_name} invalid entrustedList")
            end_id = str(data.get("endId") or "")
            return rows, end_id

        pos_before = _read_bitget_positions()

        seen_ord_ids: set[str] = set()
        for order_status in _BITGET_PENDING_STATUSES:
            seen_cursors: set[str] = set()
            id_less_than: str | None = None
            for _ in range(_MAX_PAGES):
                ord_params: dict[str, Any] = {
                    "productType": BITGET_PRODUCT_TYPE,
                    "status": order_status,
                    "limit": "100",
                }
                if id_less_than:
                    ord_params["idLessThan"] = id_less_than
                data = _signed_get(bitget_signed_get_path("/api/v2/mix/order/orders-pending", ord_params))
                page_rows, end_id = _unpack_order_page(data, "orders-pending")
                for row in page_rows:
                    if not isinstance(row, dict):
                        raise StartupSnapshotError("BITGET invalid open order row")
                    symbol = row.get("symbol")
                    ord_id = row.get("orderId")
                    if not isinstance(symbol, str) or not symbol.strip() or not isinstance(ord_id, str) or not ord_id:
                        raise StartupSnapshotError("BITGET open order missing symbol or orderId")
                    if ord_id in seen_ord_ids:
                        continue
                    seen_ord_ids.add(ord_id)
                    try:
                        iid = bitget_instrument_id(symbol)
                    except ValueError:
                        raise StartupSnapshotError("BITGET open order invalid symbol") from None
                    key = ("BITGET", iid)
                    open_orders[key] = open_orders.get(key, 0) + 1
                if len(page_rows) < 100 or not end_id:
                    break
                if end_id in seen_cursors:
                    raise StartupSnapshotError("BITGET orders-pending pagination loop")
                seen_cursors.add(end_id)
                id_less_than = end_id
            else:
                raise StartupSnapshotError("BITGET orders-pending pagination exceeded max pages")

        seen_plan_ids: set[str] = set()
        for plan_type in _BITGET_PLAN_TYPES:
            plan_cursor: str | None = None
            seen_plan_cursors: set[str] = set()
            for _ in range(_MAX_PAGES):
                plan_params: dict[str, Any] = {
                    "productType": BITGET_PRODUCT_TYPE,
                    "planType": plan_type,
                    "limit": "100",
                }
                if plan_cursor:
                    plan_params["idLessThan"] = plan_cursor
                data = _signed_get(bitget_signed_get_path("/api/v2/mix/order/orders-plan-pending", plan_params))
                page_rows, end_id = _unpack_order_page(data, "orders-plan-pending")
                for row in page_rows:
                    if not isinstance(row, dict):
                        raise StartupSnapshotError("BITGET invalid plan order row")
                    symbol = row.get("symbol")
                    plan_id = row.get("orderId") or row.get("planOrderId")
                    if (
                        not isinstance(symbol, str)
                        or not symbol.strip()
                        or not isinstance(plan_id, str)
                        or not plan_id
                    ):
                        raise StartupSnapshotError("BITGET plan order missing symbol or orderId")
                    if plan_id in seen_plan_ids:
                        continue
                    seen_plan_ids.add(plan_id)
                    try:
                        iid = bitget_instrument_id(symbol)
                    except ValueError:
                        raise StartupSnapshotError("BITGET plan order invalid symbol") from None
                    key = ("BITGET", iid)
                    open_orders[key] = open_orders.get(key, 0) + 1
                if len(page_rows) < 100 or not end_id:
                    break
                if end_id in seen_plan_cursors:
                    raise StartupSnapshotError("BITGET orders-plan-pending pagination loop")
                seen_plan_cursors.add(end_id)
                plan_cursor = end_id
            else:
                raise StartupSnapshotError("BITGET orders-plan-pending pagination exceeded max pages")

        pos_after = _read_bitget_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("BITGET positions changed during startup snapshot read")
        positions.update(pos_after)

    def verify_binance_can_trade(self) -> None:
        """Verify Binance USDT-M Futures account has trading enabled (canTrade=true)."""
        acct = self._binance_signed_get("/fapi/v2/account")
        if not isinstance(acct, dict):
            raise StartupSnapshotError("BINANCE invalid account payload")
        if acct.get("canTrade") is not True:
            raise StartupSnapshotError("BINANCE account trading disabled (canTrade=false)")

    def _read_binance(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
    ) -> None:
        dual_resp = self._binance_signed_get("/fapi/v1/positionSide/dual")
        if not isinstance(dual_resp, dict) or not isinstance(dual_resp.get("dualSidePosition"), bool):
            raise StartupSnapshotError("BINANCE invalid positionSide/dual payload")
        if dual_resp["dualSidePosition"] is not False:
            raise StartupSnapshotError("BINANCE position mode must be one-way (dualSidePosition=false)")

        def _read_binance_positions() -> dict[tuple[str, str], Decimal]:
            rows = self._binance_signed_get("/fapi/v2/positionRisk")
            if not isinstance(rows, list):
                raise StartupSnapshotError("BINANCE positionRisk missing list")
            out: dict[tuple[str, str], Decimal] = {}
            seen_syms: set[str] = set()
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("BINANCE invalid positionRisk row")
                symbol = row.get("symbol")
                if not isinstance(symbol, str) or not symbol.strip():
                    raise StartupSnapshotError("BINANCE positionRisk missing symbol")
                sym_u = symbol.strip().upper()
                amt = _exact_decimal(row.get("positionAmt"), "BINANCE positionAmt")
                pos_side = str(row.get("positionSide") or "BOTH").strip().upper()
                if amt == 0:
                    continue
                if pos_side != "BOTH":
                    raise StartupSnapshotError(f"BINANCE non-one-way positionSide {pos_side!r}")
                if sym_u in seen_syms:
                    raise StartupSnapshotError(f"BINANCE duplicate position row for {sym_u}")
                seen_syms.add(sym_u)
                try:
                    iid = binance_instrument_id(sym_u)
                except ValueError:
                    raise StartupSnapshotError("BINANCE invalid position symbol") from None
                out[("BINANCE", iid)] = amt
            return out

        pos_before = _read_binance_positions()
        ord_rows = self._binance_signed_get("/fapi/v1/openOrders")
        if not isinstance(ord_rows, list):
            raise StartupSnapshotError("BINANCE openOrders missing list")
        seen_ord_ids: set[tuple[str, str]] = set()
        for row in ord_rows:
            if not isinstance(row, dict):
                raise StartupSnapshotError("BINANCE invalid openOrders row")
            symbol = row.get("symbol")
            raw_oid = row.get("orderId")
            if not isinstance(symbol, str) or not symbol.strip() or raw_oid is None or isinstance(raw_oid, bool):
                raise StartupSnapshotError("BINANCE openOrders missing symbol or orderId")
            oid_str = str(raw_oid).strip()
            if not oid_str:
                raise StartupSnapshotError("BINANCE openOrders empty orderId")
            sym_u = symbol.strip().upper()
            dedup_key = (sym_u, oid_str)
            if dedup_key in seen_ord_ids:
                continue
            seen_ord_ids.add(dedup_key)
            try:
                iid = binance_instrument_id(sym_u)
            except ValueError:
                raise StartupSnapshotError("BINANCE openOrders invalid symbol") from None
            key = ("BINANCE", iid)
            open_orders[key] = open_orders.get(key, 0) + 1

        algo_resp = self._binance_signed_get("/fapi/v1/openAlgoOrders")
        if isinstance(algo_resp, list):
            algo_rows = algo_resp
        elif isinstance(algo_resp, dict) and isinstance(algo_resp.get("orders"), list):
            algo_rows = algo_resp["orders"]
        else:
            raise StartupSnapshotError("BINANCE openAlgoOrders invalid payload")
        inactive_algo_statuses = frozenset({"CANCELED", "CANCELLED", "FILLED", "EXPIRED", "FINISHED", "REJECTED"})
        for row in algo_rows:
            if not isinstance(row, dict):
                raise StartupSnapshotError("BINANCE invalid openAlgoOrders row")
            algo_status = str(row.get("algoStatus") or row.get("status") or "").strip().upper()
            if algo_status in inactive_algo_statuses:
                continue
            symbol = row.get("symbol")
            raw_aid = row.get("algoId")
            if not isinstance(symbol, str) or not symbol.strip() or raw_aid is None or isinstance(raw_aid, bool):
                raise StartupSnapshotError("BINANCE openAlgoOrders missing symbol or algoId")
            aid_str = str(raw_aid).strip()
            if not aid_str:
                raise StartupSnapshotError("BINANCE openAlgoOrders empty algoId")
            sym_u = symbol.strip().upper()
            dedup_key = (sym_u, f"algo:{aid_str}")
            if dedup_key in seen_ord_ids:
                continue
            seen_ord_ids.add(dedup_key)
            try:
                iid = binance_instrument_id(sym_u)
            except ValueError:
                raise StartupSnapshotError("BINANCE openAlgoOrders invalid symbol") from None
            key = ("BINANCE", iid)
            open_orders[key] = open_orders.get(key, 0) + 1

        pos_after = _read_binance_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("BINANCE positions changed during startup snapshot read")
        positions.update(pos_after)

    def _read_gate(
        self,
        positions: dict[tuple[str, str], Decimal],
        open_orders: dict[tuple[str, str], int],
        *,
        gate_multipliers: Mapping[str, Decimal] | None = None,
    ) -> None:
        acct = self._gate_signed_get("/accounts")
        if not isinstance(acct, dict):
            raise StartupSnapshotError("GATE accounts invalid payload")
        if acct.get("in_dual_mode") is not False:
            raise StartupSnapshotError("GATE account must be in single mode (in_dual_mode=false)")
        pos_mode = acct.get("position_mode")
        if pos_mode is not None and str(pos_mode).strip() != "" and str(pos_mode).strip().lower() != "single":
            raise StartupSnapshotError(f"GATE position_mode must be single, got {pos_mode!r}")
        ccy = str(acct.get("currency") or "").strip().upper()
        if ccy != "USDT":
            raise StartupSnapshotError(f"GATE account currency must be USDT, got {ccy or 'missing'}")

        base = gate_rest_base_url(self.environment)
        mult_map: dict[str, Decimal] = {}
        if gate_multipliers:
            for k, v in gate_multipliers.items():
                key_u = str(k or "").strip().upper()
                if key_u and isinstance(v, Decimal) and v > 0:
                    mult_map[key_u] = v

        def _read_gate_positions() -> dict[tuple[str, str], Decimal]:
            rows = self._gate_signed_get("/positions")
            if not isinstance(rows, list):
                raise StartupSnapshotError("GATE positions missing list")
            nonzero_rows: list[tuple[str, Decimal]] = []
            seen_modes: dict[str, set[str]] = {}
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("GATE invalid position row")
                contract = row.get("contract")
                if not isinstance(contract, str) or not contract.strip():
                    raise StartupSnapshotError("GATE position missing contract")
                raw_sym = contract.strip().upper()
                mode_raw = str(row.get("mode") or "single").strip().lower()
                if mode_raw in ("dual_long", "dual_short"):
                    raise StartupSnapshotError(f"GATE position mode must be single, got {mode_raw!r}")
                size_dec = _exact_decimal(row.get("size"), "GATE position size")
                if size_dec == 0:
                    continue
                seen_modes.setdefault(raw_sym, set()).add(mode_raw)
                nonzero_rows.append((raw_sym, size_dec))

            missing_mult = [
                raw_sym
                for raw_sym, _ in nonzero_rows
                if f"{raw_sym}-PERP.GATE" not in mult_map and raw_sym not in mult_map
            ]
            if missing_mult:
                contracts_resp = self._request_json("GET", f"{base}/contracts", headers=GATE_DECIMAL_HEADER)
                if not isinstance(contracts_resp, list):
                    raise StartupSnapshotError("GATE public contracts fetch failed")
                parsed_contracts = parse_gate_contracts(contracts_resp)
                for r_sym, (spec, _meta) in parsed_contracts.items():
                    if spec.contract_multiplier > 0:
                        mult_map[r_sym] = spec.contract_multiplier
                        mult_map[spec.instrument_id] = spec.contract_multiplier

            out: dict[tuple[str, str], Decimal] = {}
            for raw_sym, size_dec in nonzero_rows:
                try:
                    iid = gate_instrument_id(raw_sym)
                except ValueError:
                    raise StartupSnapshotError("GATE invalid position contract") from None
                mult = mult_map.get(iid) or mult_map.get(raw_sym)
                if mult is None or mult <= 0:
                    raise StartupSnapshotError(f"GATE missing positive quanto_multiplier for {raw_sym}")
                key = ("GATE", iid)
                out[key] = out.get(key, Decimal("0")) + (size_dec * mult)
                if out[key] == 0:
                    out.pop(key, None)
            return out

        pos_before = _read_gate_positions()

        seen_ord_ids: set[str] = set()
        for endpoint in ("/orders", "/price_orders"):
            offset = 0
            seen_first_ids: set[str] = set()
            for _ in range(_MAX_PAGES):
                page = self._gate_signed_get(
                    endpoint,
                    {"status": "open", "limit": "100", "offset": str(offset)},
                )
                if not isinstance(page, list):
                    raise StartupSnapshotError(f"GATE {endpoint.lstrip('/')} missing list")
                if not page:
                    break
                first_id = str(page[0].get("id_string") or page[0].get("id") or "") if isinstance(page[0], dict) else ""
                if first_id and first_id in seen_first_ids:
                    raise StartupSnapshotError(f"GATE {endpoint.lstrip('/')} pagination loop")
                if first_id:
                    seen_first_ids.add(first_id)
                for row in page:
                    if not isinstance(row, dict):
                        raise StartupSnapshotError(f"GATE invalid {endpoint.lstrip('/')} row")
                    raw_contract = row.get("contract")
                    if not raw_contract and isinstance(row.get("initial"), dict):
                        raw_contract = row["initial"].get("contract")
                    raw_oid = row.get("id_string") if row.get("id_string") not in (None, "") else row.get("id")
                    if (
                        not isinstance(raw_contract, str)
                        or not raw_contract.strip()
                        or raw_oid is None
                        or isinstance(raw_oid, bool)
                    ):
                        raise StartupSnapshotError(f"GATE {endpoint.lstrip('/')} missing contract or id")
                    oid_str = f"{endpoint}:{str(raw_oid).strip()}"
                    if oid_str in seen_ord_ids:
                        continue
                    seen_ord_ids.add(oid_str)
                    try:
                        iid = gate_instrument_id(raw_contract)
                    except ValueError:
                        raise StartupSnapshotError(f"GATE {endpoint.lstrip('/')} invalid contract") from None
                    key = ("GATE", iid)
                    open_orders[key] = open_orders.get(key, 0) + 1
                if len(page) < 100:
                    break
                offset += len(page)
            else:
                raise StartupSnapshotError(f"GATE {endpoint.lstrip('/')} pagination exceeded max pages")

        seen_trail_first_ids: set[str] = set()
        total_trail_fetched = 0
        for page_num in range(1, _MAX_PAGES + 1):
            trail_resp = self._gate_signed_get(
                "/autoorder/v1/trail/list",
                {"is_finished": "false", "page_num": str(page_num), "page_size": "100"},
            )
            reported_total: int | None = None
            if isinstance(trail_resp, dict):
                if "code" in trail_resp:
                    raw_code = trail_resp.get("code")
                    if isinstance(raw_code, bool) or str(raw_code).strip() != "0":
                        raise StartupSnapshotError(f"GATE trail/list API error code={_sanitize_provider_code(raw_code)}")
                data = trail_resp.get("data")
                if isinstance(data, dict):
                    if "orders" not in data:
                        raise StartupSnapshotError("GATE trail/list missing data.orders")
                    raw_total = data.get("total")
                    if raw_total is not None:
                        if isinstance(raw_total, bool):
                            raise StartupSnapshotError("GATE trail/list invalid total")
                        try:
                            reported_total = int(str(raw_total).strip())
                        except ValueError:
                            raise StartupSnapshotError("GATE trail/list invalid total") from None
                        if reported_total < 0:
                            raise StartupSnapshotError("GATE trail/list negative total")
                    raw_orders = data["orders"]
                    if raw_orders is None:
                        if reported_total is not None and total_trail_fetched < reported_total:
                            raise StartupSnapshotError("GATE trail/list missing orders for remaining total")
                        trail_rows = []
                    elif isinstance(raw_orders, list):
                        trail_rows = raw_orders
                    else:
                        raise StartupSnapshotError("GATE trail/list invalid orders list")
                elif "data" not in trail_resp and "orders" in trail_resp:
                    if isinstance(trail_resp["orders"], list):
                        trail_rows = trail_resp["orders"]
                    else:
                        raise StartupSnapshotError("GATE trail/list invalid orders list")
                elif isinstance(data, list):
                    trail_rows = data
                else:
                    raise StartupSnapshotError("GATE trail/list missing data.orders")
            elif isinstance(trail_resp, list):
                trail_rows = trail_resp
            else:
                raise StartupSnapshotError("GATE trail/list invalid payload")

            if not trail_rows:
                break
            total_trail_fetched += len(trail_rows)
            first_row = trail_rows[0]
            first_tid = ""
            if isinstance(first_row, dict):
                raw_first = (
                    first_row.get("order_id")
                    if first_row.get("order_id") not in (None, "")
                    else (
                        first_row.get("id_string")
                        if first_row.get("id_string") not in (None, "")
                        else first_row.get("id")
                    )
                )
                if raw_first not in (None, "") and not isinstance(raw_first, bool):
                    first_tid = str(raw_first).strip()
            if first_tid and first_tid in seen_trail_first_ids:
                raise StartupSnapshotError("GATE trail/list pagination loop")
            if first_tid:
                seen_trail_first_ids.add(first_tid)

            for row in trail_rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("GATE invalid trail/list row")
                is_fin = row.get("is_finished")
                if is_fin is True or (isinstance(is_fin, str) and is_fin.strip().lower() == "true"):
                    continue
                st = str(row.get("status") or "").strip().lower()
                if st in {"finished", "cancelled", "canceled", "triggered", "expired", "failed"}:
                    continue
                raw_contract = row.get("contract")
                if not raw_contract and isinstance(row.get("initial"), dict):
                    raw_contract = row["initial"].get("contract")
                raw_oid = (
                    row.get("order_id")
                    if row.get("order_id") not in (None, "")
                    else (
                        row.get("id_string")
                        if row.get("id_string") not in (None, "")
                        else row.get("id")
                    )
                )
                if (
                    not isinstance(raw_contract, str)
                    or not raw_contract.strip()
                    or raw_oid is None
                    or isinstance(raw_oid, bool)
                    or not str(raw_oid).strip()
                ):
                    raise StartupSnapshotError("GATE trail/list missing contract or order_id")
                oid_str = f"trail:{str(raw_oid).strip()}"
                if oid_str in seen_ord_ids:
                    continue
                seen_ord_ids.add(oid_str)
                try:
                    iid = gate_instrument_id(raw_contract)
                except ValueError:
                    raise StartupSnapshotError("GATE trail/list invalid contract") from None
                key = ("GATE", iid)
                open_orders[key] = open_orders.get(key, 0) + 1
            if len(trail_rows) < 100:
                break
        else:
            raise StartupSnapshotError("GATE trail/list pagination exceeded max pages")

        pos_after = _read_gate_positions()
        if pos_before != pos_after:
            raise StartupSnapshotError("GATE positions changed during startup snapshot read")
        positions.update(pos_after)

    def _hl_abstraction_mode(self, addr: str, url: str) -> str:
        try:
            resp = self._request_json("POST", url, body={"type": "userAbstraction", "user": addr})
        except StartupSnapshotError:
            return "default"
        if isinstance(resp, str):
            return resp.strip().lower() or "default"
        if isinstance(resp, dict):
            raw = resp.get("userAbstraction") or resp.get("abstraction") or resp.get("mode")
            if isinstance(raw, str):
                return raw.strip().lower() or "default"
        return "default"

    def _read_hl_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        addr, url = self._hl_address_and_url()
        dexes: tuple[str | None, ...] = (None, "xyz") if self.environment == "mainnet" else (None,)
        mode = self._hl_abstraction_mode(addr, url)
        is_unified = mode in ("unifiedaccount", "portfoliomargin")

        sum_equity = Decimal("0")
        sum_wallet = Decimal("0")
        sum_margin_used = Decimal("0")
        has_margin_used = False
        sum_withdrawable = Decimal("0")
        all_have_withdrawable = True
        sum_upl = Decimal("0")

        for dex in dexes:
            req_body: dict[str, Any] = {"type": "clearinghouseState", "user": addr}
            if dex:
                req_body["dex"] = dex
            state = self._request_json("POST", url, body=req_body)
            if not isinstance(state, dict):
                raise StartupSnapshotError("HL clearinghouseState invalid payload")
            ms = state.get("marginSummary")
            if ms is None:
                ms = state.get("crossMarginSummary")
            if not isinstance(ms, dict):
                raise StartupSnapshotError("HL clearinghouseState missing marginSummary")
            dex_equity = _exact_decimal(ms.get("accountValue"), "HL accountValue")
            dex_margin_used = _opt_decimal(ms.get("totalMarginUsed"), "HL totalMarginUsed")
            dex_withdrawable = _opt_decimal(state.get("withdrawable"), "HL withdrawable")
            dex_raw_usd = _opt_decimal(ms.get("totalRawUsd"), "HL totalRawUsd")

            dex_has_upl = False
            dex_upl = Decimal("0")
            asset_positions = state.get("assetPositions")
            if isinstance(asset_positions, list):
                for row in asset_positions:
                    if isinstance(row, dict) and isinstance(row.get("position"), dict):
                        pos_item = row["position"]
                        if pos_item.get("unrealizedPnl") not in (None, ""):
                            dex_upl += _exact_decimal(pos_item.get("unrealizedPnl"), "HL unrealizedPnl")
                            dex_has_upl = True

            sum_equity += dex_equity
            if dex_margin_used is not None:
                sum_margin_used += dex_margin_used
                has_margin_used = True
            if dex_withdrawable is None:
                all_have_withdrawable = False
            else:
                sum_withdrawable += dex_withdrawable
            sum_upl += dex_upl

            if dex_has_upl:
                dex_wallet = dex_equity - dex_upl
            elif dex_raw_usd is not None and dex_raw_usd >= 0:
                dex_wallet = dex_raw_usd
            else:
                dex_wallet = dex_equity
            sum_wallet += dex_wallet

        if is_unified:
            spot = self._request_json("POST", url, body={"type": "spotClearinghouseState", "user": addr})
            if not isinstance(spot, dict) or not isinstance(spot.get("balances"), list):
                raise StartupSnapshotError("HL spotClearinghouseState invalid payload")
            spot_total = Decimal("0")
            spot_hold = Decimal("0")
            for row in spot["balances"]:
                if not isinstance(row, dict):
                    continue
                coin = str(row.get("coin") or "").strip().upper()
                if coin == "USDC":
                    spot_total += _exact_decimal(row.get("total"), "HL spot USDC total")
                    hold_val = _opt_decimal(row.get("hold"), "HL spot USDC hold")
                    if hold_val is not None:
                        spot_hold += hold_val
                elif mode == "portfoliomargin":
                    bal_total = _opt_decimal(row.get("total"), "HL spot balance total")
                    if bal_total is not None and bal_total > Decimal("0"):
                        raise StartupSnapshotError("HL portfolioMargin non-USDC collateral valuation unavailable")
            equity_usd = spot_total
            wallet_balance_usd = spot_total - sum_upl
            used_margin_usd = max(sum_margin_used, spot_hold)
            available_margin_usd = max(Decimal("0"), equity_usd - used_margin_usd)
            margin_ratio = _calc_margin_ratio(
                equity_usd=equity_usd,
                available_margin_usd=available_margin_usd,
                used_margin_usd=used_margin_usd,
            )
        else:
            equity_usd = sum_equity
            wallet_balance_usd = sum_wallet
            if all_have_withdrawable:
                available_margin_usd = sum_withdrawable
            elif has_margin_used:
                available_margin_usd = max(Decimal("0"), equity_usd - sum_margin_used)
            else:
                available_margin_usd = equity_usd
            margin_ratio = _calc_margin_ratio(
                equity_usd=equity_usd,
                available_margin_usd=available_margin_usd,
                used_margin_usd=(sum_margin_used if has_margin_used else None),
            )

        return VenueEquitySnapshot(
            venue="HL",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_lighter_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        expected_idx, base, _ = self._lighter_index_and_base()
        qs = urllib.parse.urlencode({"by": "index", "value": expected_idx, "active_only": "false"})
        payload = self._request_json("GET", f"{base}/api/v1/account?{qs}")
        if not isinstance(payload, dict) or payload.get("code") != 200:
            raise StartupSnapshotError("LIGHTER account query failed")
        accounts = payload.get("accounts")
        if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
            raise StartupSnapshotError("LIGHTER invalid accounts payload")
        acct = accounts[0]
        acct_id = acct.get("account_index", acct.get("index"))
        if acct_id is None or str(acct_id) != expected_idx:
            raise StartupSnapshotError("LIGHTER account index mismatch")
        if "index" in acct and str(acct["index"]) != expected_idx:
            raise StartupSnapshotError("LIGHTER account index mismatch")

        collateral = _opt_decimal(acct.get("collateral"), "LIGHTER collateral")
        total_asset_value = _opt_decimal(acct.get("total_asset_value"), "LIGHTER total_asset_value")
        cross_asset_value = _opt_decimal(acct.get("cross_asset_value"), "LIGHTER cross_asset_value")
        avail_bal = _opt_decimal(acct.get("available_balance"), "LIGHTER available_balance")
        if total_asset_value is not None:
            equity_usd = total_asset_value
        elif cross_asset_value is not None:
            equity_usd = cross_asset_value
        elif collateral is not None:
            equity_usd = collateral
        else:
            raise StartupSnapshotError("LIGHTER account missing equity fields")

        wallet_balance_usd = collateral if collateral is not None else equity_usd
        available_margin_usd = avail_bal if avail_bal is not None else equity_usd
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
        )
        return VenueEquitySnapshot(
            venue="LIGHTER",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_okx_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        data = self._okx_signed_get_data("/api/v5/account/balance")
        if not data or not isinstance(data[0], dict):
            raise StartupSnapshotError("OKX balance missing data")
        acct = data[0]
        details = acct.get("details") if isinstance(acct.get("details"), list) else []

        details_wallet_usd = Decimal("0")
        has_details_wallet = False
        details_avail_usd = Decimal("0")
        has_details_avail = False
        fallback_eq = Decimal("0")
        has_fallback_eq = False
        for item in details:
            if not isinstance(item, dict):
                continue
            ccy = str(item.get("ccy") or "").strip().upper()
            is_stable = ccy in _STABLECOIN_CCYS
            eq_usd = _opt_decimal(item.get("eqUsd"), "OKX detail eqUsd")
            eq_coin = _opt_decimal(item.get("eq"), "OKX detail eq")
            cash_bal = _opt_decimal(item.get("cashBal"), "OKX cashBal")
            upl_coin = _opt_decimal(item.get("upl"), "OKX detail upl")
            upl_usd = _opt_decimal(item.get("uplUsd"), "OKX detail uplUsd")

            unit_usd: Decimal | None = None
            if eq_usd is not None and eq_coin is not None and eq_coin != Decimal("0"):
                ratio = eq_usd / eq_coin
                if ratio > Decimal("0"):
                    unit_usd = ratio
            elif is_stable:
                unit_usd = Decimal("1")

            item_eq_usd = eq_usd if eq_usd is not None else (eq_coin if is_stable else None)
            if item_eq_usd is not None:
                fallback_eq += item_eq_usd
                has_fallback_eq = True

            item_wallet_usd: Decimal | None = None
            if cash_bal is not None and unit_usd is not None:
                item_wallet_usd = cash_bal * unit_usd
            elif item_eq_usd is not None:
                if upl_usd is not None:
                    item_wallet_usd = item_eq_usd - upl_usd
                elif upl_coin is not None and unit_usd is not None:
                    item_wallet_usd = item_eq_usd - (upl_coin * unit_usd)
                else:
                    item_wallet_usd = item_eq_usd
            if item_wallet_usd is not None:
                details_wallet_usd += item_wallet_usd
                has_details_wallet = True

            d_avail = _opt_decimal(item.get("availEq"), "OKX detail availEq")
            if d_avail is None:
                d_avail = _opt_decimal(item.get("availBal"), "OKX detail availBal")
            if d_avail is not None and unit_usd is not None:
                details_avail_usd += d_avail * unit_usd
                has_details_avail = True

        equity_usd = _opt_decimal(acct.get("totalEq"), "OKX totalEq")
        if equity_usd is None:
            equity_usd = _opt_decimal(acct.get("adjEq"), "OKX adjEq")
        if equity_usd is None:
            if not has_fallback_eq:
                raise StartupSnapshotError("OKX balance missing totalEq")
            equity_usd = fallback_eq

        imr = _opt_decimal(acct.get("imr"), "OKX imr")
        avail_top = _opt_decimal(acct.get("availEq"), "OKX availEq")
        if avail_top is not None:
            available_margin_usd = avail_top
        elif has_details_avail:
            available_margin_usd = details_avail_usd
        elif imr is not None:
            available_margin_usd = max(Decimal("0"), equity_usd - imr)
        else:
            available_margin_usd = equity_usd

        wallet_balance_usd = details_wallet_usd if has_details_wallet else equity_usd
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            used_margin_usd=imr,
        )
        return VenueEquitySnapshot(
            venue="OKX",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_bybit_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        result = self._bybit_signed_get_result("/v5/account/wallet-balance", [("accountType", "UNIFIED")])
        rows = result["list"]
        if not rows or not isinstance(rows[0], dict):
            raise StartupSnapshotError("BYBIT wallet-balance missing account row")
        acct = rows[0]
        equity_usd = _exact_decimal(acct.get("totalEquity"), "BYBIT totalEquity")
        wb = _opt_decimal(acct.get("totalWalletBalance"), "BYBIT totalWalletBalance")
        wallet_balance_usd = wb if wb is not None else equity_usd
        total_im = _opt_decimal(acct.get("totalInitialMargin"), "BYBIT totalInitialMargin")
        avail = _opt_decimal(acct.get("totalAvailableBalance"), "BYBIT totalAvailableBalance")
        if avail is not None:
            available_margin_usd = avail
        elif total_im is not None:
            available_margin_usd = max(Decimal("0"), equity_usd - total_im)
        else:
            available_margin_usd = equity_usd
        im_rate = _opt_decimal(acct.get("accountIMRate"), "BYBIT accountIMRate")
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            used_margin_usd=total_im,
            explicit_ratio=im_rate,
        )
        return VenueEquitySnapshot(
            venue="BYBIT",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_bitget_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        data = self._bitget_signed_get_data(
            bitget_signed_get_path(
                "/api/v2/mix/account/accounts",
                {"productType": BITGET_PRODUCT_TYPE},
            )
        )
        target_row: dict[str, Any] | None = None
        if isinstance(data, list):
            for item in data:
                if not isinstance(item, dict):
                    continue
                if str(item.get("marginCoin") or "").strip().upper() == BITGET_MARGIN_COIN:
                    target_row = item
                    break
            if target_row is None and len(data) == 1 and isinstance(data[0], dict) and not data[0].get("marginCoin"):
                target_row = data[0]
        elif isinstance(data, dict):
            mc = str(data.get("marginCoin") or "").strip().upper()
            if not mc or mc == BITGET_MARGIN_COIN:
                target_row = data
        if target_row is None:
            raise StartupSnapshotError("BITGET USDT account row missing")

        equity_usd = _opt_decimal(target_row.get("accountEquity"), "BITGET accountEquity")
        if equity_usd is None:
            equity_usd = _opt_decimal(target_row.get("usdtEquity"), "BITGET usdtEquity")
        if equity_usd is None:
            raise StartupSnapshotError("BITGET account missing accountEquity")
        upl = _opt_decimal(target_row.get("unrealizedPL"), "BITGET unrealizedPL")
        if upl is None:
            upl = _opt_decimal(target_row.get("crossedUnrealizedPL"), "BITGET crossedUnrealizedPL")
        wallet_balance_usd = equity_usd - (upl if upl is not None else Decimal("0"))

        available_margin_usd = _opt_decimal(target_row.get("crossedMaxAvailable"), "BITGET crossedMaxAvailable")
        if available_margin_usd is None:
            available_margin_usd = _opt_decimal(target_row.get("available"), "BITGET available")
        if available_margin_usd is None:
            raise StartupSnapshotError("BITGET account missing available margin")
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
        )
        return VenueEquitySnapshot(
            venue="BITGET",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_binance_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        acct = self._binance_signed_get("/fapi/v2/account")
        if not isinstance(acct, dict):
            raise StartupSnapshotError("BINANCE account invalid payload")
        total_wallet = _opt_decimal(acct.get("totalWalletBalance"), "BINANCE totalWalletBalance")
        total_upl = _opt_decimal(acct.get("totalUnrealizedProfit"), "BINANCE totalUnrealizedProfit")
        equity_usd = _opt_decimal(acct.get("totalMarginBalance"), "BINANCE totalMarginBalance")
        if equity_usd is None:
            if total_wallet is None:
                raise StartupSnapshotError("BINANCE account missing totalMarginBalance")
            equity_usd = total_wallet + (total_upl if total_upl is not None else Decimal("0"))
        wallet_balance_usd = (
            total_wallet
            if total_wallet is not None
            else equity_usd - (total_upl if total_upl is not None else Decimal("0"))
        )
        total_im = _opt_decimal(acct.get("totalInitialMargin"), "BINANCE totalInitialMargin")
        avail = _opt_decimal(acct.get("availableBalance"), "BINANCE availableBalance")
        if avail is not None:
            available_margin_usd = avail
        elif total_im is not None:
            available_margin_usd = max(Decimal("0"), equity_usd - total_im)
        else:
            available_margin_usd = equity_usd
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            used_margin_usd=total_im,
        )
        return VenueEquitySnapshot(
            venue="BINANCE",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_gate_equity(self, fetched_ts: int) -> VenueEquitySnapshot:
        acct = self._gate_signed_get("/accounts")
        if not isinstance(acct, dict):
            raise StartupSnapshotError("GATE accounts invalid payload")
        ccy = str(acct.get("currency") or "").strip().upper()
        if ccy and ccy != "USDT":
            raise StartupSnapshotError(f"GATE account currency must be USDT, got {ccy}")
        total_wallet = _opt_decimal(acct.get("total"), "GATE total")
        upl = _opt_decimal(acct.get("unrealised_pnl"), "GATE unrealised_pnl")
        cross_margin_bal = _opt_decimal(acct.get("cross_margin_balance"), "GATE cross_margin_balance")
        is_cross_only_equity = total_wallet is None
        if total_wallet is not None:
            equity_usd = total_wallet + (upl if upl is not None else Decimal("0"))
            wallet_balance_usd = total_wallet
        elif cross_margin_bal is not None:
            equity_usd = cross_margin_bal
            wallet_balance_usd = cross_margin_bal - (upl if upl is not None else Decimal("0"))
        else:
            raise StartupSnapshotError("GATE account missing total equity fields")

        available_margin_usd = _opt_decimal(acct.get("available"), "GATE available")
        if available_margin_usd is None:
            available_margin_usd = _opt_decimal(acct.get("cross_available"), "GATE cross_available")
        cross_im = _opt_decimal(acct.get("cross_initial_margin"), "GATE cross_initial_margin")
        cross_om = _opt_decimal(acct.get("cross_order_margin"), "GATE cross_order_margin")
        iso_pm = _opt_decimal(acct.get("isolated_position_margin"), "GATE isolated_position_margin")
        pos_margin = _opt_decimal(acct.get("position_margin"), "GATE position_margin")
        ord_margin = _opt_decimal(acct.get("order_margin"), "GATE order_margin")

        legacy_used: Decimal | None = None
        if pos_margin is not None and ord_margin is not None:
            legacy_used = pos_margin + ord_margin

        cross_used: Decimal | None = None
        if cross_im is not None and (cross_om is not None or ord_margin is not None):
            cross_om_eff = cross_om if cross_om is not None else ord_margin
            assert cross_om_eff is not None
            cross_used = cross_im + cross_om_eff

        used_margin: Decimal | None = None
        if is_cross_only_equity:
            used_margin = cross_used
        else:
            lower_bound: Decimal | None = None
            if cross_used is not None:
                lower_bound = cross_used + (iso_pm if iso_pm is not None else Decimal("0"))
            elif iso_pm is not None and ord_margin is not None:
                lower_bound = iso_pm + ord_margin

            if available_margin_usd is None:
                cands = [v for v in (legacy_used, lower_bound) if v is not None]
                if cands and (
                    legacy_used is not None
                    or iso_pm is not None
                    or acct.get("in_cross_margin_mode") is True
                ):
                    used_margin = max(cands)
                elif cross_used is not None:
                    used_margin = cross_used
            else:
                derived_used = max(Decimal("0"), equity_usd - available_margin_usd)
                if legacy_used is not None and (
                    iso_pm is not None or acct.get("in_cross_margin_mode") is True
                ):
                    used_margin = max(legacy_used, lower_bound if lower_bound is not None else Decimal("0"))
                elif iso_pm is not None or acct.get("in_cross_margin_mode") is True:
                    cands = [v for v in (legacy_used, lower_bound) if v is not None]
                    if cands:
                        used_margin = max(cands)
                else:
                    cands = [v for v in (legacy_used, lower_bound, cross_used) if v is not None]
                    if cands:
                        used_margin = max([*cands, derived_used])
        if available_margin_usd is None:
            if used_margin is not None:
                available_margin_usd = max(Decimal("0"), equity_usd - used_margin)
            else:
                raise StartupSnapshotError("GATE account missing available margin")
        margin_ratio = _calc_margin_ratio(
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            used_margin_usd=used_margin,
        )
        return VenueEquitySnapshot(
            venue="GATE",
            wallet_balance_usd=wallet_balance_usd,
            equity_usd=equity_usd,
            available_margin_usd=available_margin_usd,
            margin_ratio=margin_ratio,
            fetched_ts=fetched_ts,
        )

    def _read_hl_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        addr, url = self._hl_address_and_url()
        cur_start_ms = int(start_ts) * 1000
        end_ms = int(end_ts) * 1000
        out: list[VenueFundingBill] = []
        seen_bill_ids: set[str] = set()
        for _ in range(_MAX_PAGES):
            rows = self._request_json(
                "POST",
                url,
                body={
                    "type": "userFunding",
                    "user": addr,
                    "startTime": cur_start_ms,
                    "endTime": end_ms,
                },
            )
            if not isinstance(rows, list):
                raise StartupSnapshotError("HL userFunding invalid payload")
            max_row_ms: int | None = None
            new_bills = 0
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("HL userFunding invalid row")
                delta = row.get("delta")
                if not isinstance(delta, dict):
                    raise StartupSnapshotError("HL userFunding missing delta")
                ts_s = _parse_ts_secs(row.get("time"), "HL funding time")
                raw_time_int = int(Decimal(str(row.get("time")).strip()))
                row_ms = raw_time_int if raw_time_int > 10_000_000_000 else ts_s * 1000
                if max_row_ms is None or row_ms > max_row_ms:
                    max_row_ms = row_ms
                dtype = delta.get("type")
                if dtype is not None and str(dtype).strip().lower() != "funding":
                    continue
                coin = delta.get("coin")
                if not isinstance(coin, str) or not coin.strip():
                    raise StartupSnapshotError("HL userFunding missing coin")
                coin_s = coin.strip()
                sym = coin_s.split(":", 1)[1].upper() if ":" in coin_s else coin_s.upper()
                iid = f"{coin_s}-USD-PERP.HYPERLIQUID"
                funding_usd = _exact_decimal(delta.get("usdc"), "HL funding usdc")
                funding_rate = _opt_decimal(delta.get("fundingRate"), "HL fundingRate")
                pos_qty = _opt_decimal(delta.get("szi"), "HL funding szi")
                bill_id = f"{row.get('hash') or 'hl'}:{coin_s}:{row.get('time')}"
                if bill_id in seen_bill_ids:
                    continue
                seen_bill_ids.add(bill_id)
                new_bills += 1
                out.append(
                    VenueFundingBill(
                        venue="HL",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        funding_rate=funding_rate,
                        position_qty=pos_qty,
                        asset="USDC",
                    )
                )
            if len(rows) < _HL_USER_FUNDING_PAGE_LIMIT or max_row_ms is None or max_row_ms >= end_ms:
                break
            if new_bills == 0 and max_row_ms <= cur_start_ms:
                break
            next_start_ms = max_row_ms if max_row_ms > cur_start_ms else (max_row_ms + 1)
            if next_start_ms > end_ms:
                break
            cur_start_ms = next_start_ms
        else:
            raise StartupSnapshotError("HL userFunding pagination exceeded max pages")
        return out

    def _read_lighter_funding_bills(
        self,
        start_ts: int,
        end_ts: int,
        *,
        market_id_to_symbol: Mapping[int, str] | None = None,
        extra_secrets: list[str] | None = None,
    ) -> list[VenueFundingBill]:
        expected_idx, base, pfx = self._lighter_index_and_base()
        auth_token: str | None = None
        if self._lighter_auth_token_provider is not None:
            raw_tok = self._lighter_auth_token_provider()
            if isinstance(raw_tok, str) and raw_tok.strip():
                auth_token = raw_tok.strip()
        if auth_token is None:
            env_tok = self._env_map().get(pfx + "AUTH_TOKEN")
            if isinstance(env_tok, str) and env_tok.strip():
                auth_token = env_tok.strip()
        if auth_token and extra_secrets is not None:
            extra_secrets.append(auth_token)
        req_headers = {"Authorization": auth_token} if auth_token else None

        out: list[VenueFundingBill] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        prev_page_first_ts: int | None = None
        for _ in range(_MAX_PAGES):
            params: list[tuple[str, str]] = [
                ("account_index", expected_idx),
                ("limit", "100"),
                ("side", "all"),
                ("start_timestamp", str(int(start_ts))),
                ("end_timestamp", str(int(end_ts))),
            ]
            if cursor:
                params.append(("cursor", cursor))
            qs = urllib.parse.urlencode(params)
            payload = self._request_json("GET", f"{base}/api/v1/positionFunding?{qs}", headers=req_headers)
            if not isinstance(payload, dict) or payload.get("code") != 200:
                raise StartupSnapshotError("LIGHTER positionFunding query failed")
            rows = payload.get("position_fundings")
            if rows is None:
                rows = []
            if not isinstance(rows, list):
                raise StartupSnapshotError("LIGHTER invalid position_fundings payload")
            page_timestamps: list[int] = []
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("LIGHTER invalid position_fundings row")
                sym_raw = row.get("symbol")
                raw_mid = row.get("market_id", row.get("market_index"))
                mid_int: int | None = None
                if raw_mid is not None and not isinstance(raw_mid, bool):
                    try:
                        mid_int = int(raw_mid)
                    except (TypeError, ValueError):
                        mid_int = None
                if isinstance(sym_raw, str) and sym_raw.strip():
                    sym = sym_raw.strip().upper()
                    iid: str | None = f"{sym}-PERP.LIGHTER"
                elif mid_int is not None:
                    mapped = (market_id_to_symbol or {}).get(mid_int)
                    if isinstance(mapped, str) and mapped.strip():
                        sym = mapped.strip().upper()
                        iid = f"{sym}-PERP.LIGHTER"
                    else:
                        sym = f"MARKET_{mid_int}"
                        iid = None
                else:
                    raise StartupSnapshotError("LIGHTER funding row missing symbol and market_id")

                ts_s = _parse_ts_secs(row.get("timestamp"), "LIGHTER funding timestamp")
                page_timestamps.append(ts_s)
                raw_change = row.get("change")
                if raw_change in (None, ""):
                    raw_change = row.get("funding_amount")
                funding_usd = _exact_decimal(raw_change, "LIGHTER funding change")
                raw_rate = row.get("rate")
                if raw_rate in (None, ""):
                    raw_rate = row.get("funding_rate")
                funding_rate = _opt_decimal(raw_rate, "LIGHTER funding rate")
                pos_qty = _opt_decimal(row.get("position_size"), "LIGHTER position_size")
                fid = row.get("funding_id")
                bill_id = str(fid) if fid not in (None, "") else f"lighter:{mid_int if mid_int is not None else sym}:{ts_s}"
                out.append(
                    VenueFundingBill(
                        venue="LIGHTER",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        funding_rate=funding_rate,
                        position_qty=pos_qty,
                        asset="USDC",
                    )
                )
            newest_first = (
                (len(page_timestamps) >= 2 and page_timestamps[0] >= page_timestamps[-1])
                or (
                    len(page_timestamps) == 1
                    and (prev_page_first_ts is None or page_timestamps[0] <= prev_page_first_ts)
                )
            )
            if page_timestamps and newest_first and min(page_timestamps) < int(start_ts):
                break
            if page_timestamps:
                prev_page_first_ts = page_timestamps[0]
            next_cursor = str(payload.get("next_cursor") or "")
            if not rows or not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise StartupSnapshotError("LIGHTER positionFunding pagination loop")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise StartupSnapshotError("LIGHTER positionFunding pagination exceeded max pages")
        return out

    def _read_okx_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        out: list[VenueFundingBill] = []
        after: str | None = None
        seen_cursors: set[str] = set()
        begin_ms = str(int(start_ts) * 1000)
        end_ms = str(int(end_ts) * 1000)
        for _ in range(_MAX_PAGES):
            qs = (
                f"instType=SWAP&type=8&begin={urllib.parse.quote(begin_ms)}"
                f"&end={urllib.parse.quote(end_ms)}&limit=100"
                + (f"&after={urllib.parse.quote(after)}" if after else "")
            )
            page = self._okx_signed_get_data(f"/api/v5/account/bills?{qs}")
            for row in page:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("OKX invalid bill row")
                btype = str(row.get("type") or "").strip()
                sub_type = str(row.get("subType") or "").strip()
                if btype != "8" and sub_type not in ("173", "174"):
                    continue
                ccy = str(row.get("ccy") or "").strip().upper()
                if ccy and ccy not in _STABLECOIN_CCYS:
                    continue
                inst_id = row.get("instId")
                if not isinstance(inst_id, str) or not inst_id.strip():
                    continue
                inst_s = inst_id.strip()
                sym = inst_s.split("-", 1)[0].upper()
                iid = f"{inst_s}.OKX"
                raw_chg = row.get("balChg")
                if raw_chg in (None, ""):
                    raw_chg = row.get("pnl")
                funding_usd = _exact_decimal(raw_chg, "OKX funding balChg")
                ts_s = _parse_ts_secs(row.get("ts"), "OKX bill ts")
                bill_id = str(row.get("billId") or f"okx:{inst_s}:{ts_s}")
                out.append(
                    VenueFundingBill(
                        venue="OKX",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        asset=ccy or "USDT",
                    )
                )
            if len(page) < 100:
                break
            next_after = str(page[-1].get("billId") or "")
            if not next_after:
                break
            if next_after in seen_cursors:
                raise StartupSnapshotError("OKX bills pagination loop")
            seen_cursors.add(next_after)
            after = next_after
        else:
            raise StartupSnapshotError("OKX bills pagination exceeded max pages")
        return out

    def _read_bybit_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        out: list[VenueFundingBill] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()
        start_ms = str(int(start_ts) * 1000)
        end_ms = str(int(end_ts) * 1000)
        for _ in range(_MAX_PAGES):
            params: list[tuple[str, str]] = [
                ("accountType", "UNIFIED"),
                ("category", "linear"),
                ("type", "SETTLEMENT"),
                ("startTime", start_ms),
                ("endTime", end_ms),
                ("limit", "50"),
            ]
            if cursor:
                params.append(("cursor", cursor))
            result = self._bybit_signed_get_result("/v5/account/transaction-log", params)
            for row in result["list"]:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("BYBIT invalid transaction-log row")
                if str(row.get("type") or "").strip().upper() != "SETTLEMENT":
                    continue
                raw_sym = str(row.get("symbol") or "").strip().upper()
                if not raw_sym:
                    continue
                ccy = str(row.get("currency") or "USDT").strip().upper()
                if ccy and ccy not in _STABLECOIN_CCYS:
                    continue
                if raw_sym.endswith("USDT") and len(raw_sym) > 4:
                    sym = raw_sym[:-4]
                elif raw_sym.endswith("USDC") and len(raw_sym) > 4:
                    sym = raw_sym[:-4]
                elif raw_sym.endswith("PERP") and len(raw_sym) > 4:
                    sym = raw_sym[:-4]
                else:
                    sym = raw_sym
                iid = f"{raw_sym}-LINEAR.BYBIT"
                raw_fund = row.get("funding")
                if raw_fund in (None, ""):
                    raw_fund = row.get("change")
                funding_usd = _exact_decimal(raw_fund, "BYBIT transaction-log funding")
                funding_rate = _opt_decimal(row.get("fundingRate"), "BYBIT fundingRate")
                pos_qty = _opt_decimal(row.get("size"), "BYBIT size")
                ts_s = _parse_ts_secs(row.get("transactionTime"), "BYBIT transactionTime")
                bill_id = str(row.get("id") or f"bybit:{raw_sym}:{ts_s}")
                out.append(
                    VenueFundingBill(
                        venue="BYBIT",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        funding_rate=funding_rate,
                        position_qty=pos_qty,
                        asset=ccy or "USDT",
                    )
                )
            next_cursor = str(result.get("nextPageCursor") or "")
            if not next_cursor:
                break
            if next_cursor in seen_cursors:
                raise StartupSnapshotError("BYBIT transaction-log pagination loop")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        else:
            raise StartupSnapshotError("BYBIT transaction-log pagination exceeded max pages")
        return out

    def _read_bitget_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        out: list[VenueFundingBill] = []
        id_less_than: str | None = None
        seen_cursors: set[str] = set()
        start_ms = str(int(start_ts) * 1000)
        end_ms = str(int(end_ts) * 1000)
        for _ in range(_MAX_PAGES):
            params: dict[str, Any] = {
                "productType": BITGET_PRODUCT_TYPE,
                "businessType": "contract_settle_fee",
                "startTime": start_ms,
                "endTime": end_ms,
                "limit": "100",
            }
            if id_less_than:
                params["idLessThan"] = id_less_than
            data = self._bitget_signed_get_data(bitget_signed_get_path("/api/v2/mix/account/bill", params))
            if isinstance(data, dict):
                rows = data.get("bills")
                if rows is None:
                    rows = []
                if not isinstance(rows, list):
                    raise StartupSnapshotError("BITGET account bill invalid bills list")
                end_id = str(data.get("endId") or "")
            elif isinstance(data, list):
                rows = data
                end_id = ""
            else:
                raise StartupSnapshotError("BITGET account bill invalid payload")
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("BITGET invalid bill row")
                biz = str(row.get("businessType") or row.get("billType") or "").strip().lower()
                if biz and biz != "contract_settle_fee" and "funding" not in biz:
                    continue
                raw_sym = str(row.get("symbol") or "").strip().upper()
                if not raw_sym:
                    continue
                ccy = str(row.get("coin") or row.get("marginCoin") or "USDT").strip().upper()
                if ccy and ccy not in _STABLECOIN_CCYS:
                    continue
                sym = raw_sym[:-4] if raw_sym.endswith("USDT") and len(raw_sym) > 4 else raw_sym
                try:
                    iid = bitget_instrument_id(raw_sym)
                except ValueError:
                    raise StartupSnapshotError("BITGET funding bill invalid symbol") from None
                funding_usd = _exact_decimal(row.get("amount"), "BITGET bill amount")
                ts_s = _parse_ts_secs(row.get("cTime"), "BITGET bill cTime")
                bill_id = str(row.get("billId") or f"bitget:{raw_sym}:{ts_s}")
                out.append(
                    VenueFundingBill(
                        venue="BITGET",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        asset=ccy or "USDT",
                    )
                )
            if len(rows) < 100 or not end_id:
                break
            if end_id in seen_cursors:
                raise StartupSnapshotError("BITGET account bill pagination loop")
            seen_cursors.add(end_id)
            id_less_than = end_id
        else:
            raise StartupSnapshotError("BITGET account bill pagination exceeded max pages")
        return out

    def _read_binance_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        out: list[VenueFundingBill] = []
        seen_bill_ids: set[str] = set()
        cur_start_ms = int(start_ts) * 1000
        end_ms = int(end_ts) * 1000
        page_limit = 1000
        for _ in range(_MAX_PAGES):
            rows = self._binance_signed_get(
                "/fapi/v1/income",
                {
                    "incomeType": "FUNDING_FEE",
                    "startTime": str(cur_start_ms),
                    "endTime": str(end_ms),
                    "limit": str(page_limit),
                },
            )
            if not isinstance(rows, list):
                raise StartupSnapshotError("BINANCE income invalid payload")
            max_row_ms: int | None = None
            new_bills = 0
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("BINANCE invalid income row")
                inc_type = str(row.get("incomeType") or "").strip().upper()
                if inc_type and inc_type != "FUNDING_FEE":
                    continue
                ccy = str(row.get("asset") or "USDT").strip().upper()
                if ccy and ccy not in _STABLECOIN_CCYS:
                    continue
                raw_sym = str(row.get("symbol") or "").strip().upper()
                if not raw_sym:
                    continue
                if raw_sym.endswith("USDT") and len(raw_sym) > 4:
                    sym = raw_sym[:-4]
                elif raw_sym.endswith("USDC") and len(raw_sym) > 4:
                    sym = raw_sym[:-4]
                else:
                    sym = raw_sym
                try:
                    iid = binance_instrument_id(raw_sym)
                except ValueError:
                    raise StartupSnapshotError("BINANCE funding bill invalid symbol") from None
                funding_usd = _exact_decimal(row.get("income"), "BINANCE income amount")
                ts_s = _parse_ts_secs(row.get("time"), "BINANCE income time")
                raw_time_int = int(Decimal(str(row.get("time")).strip()))
                row_ms = raw_time_int if raw_time_int > 10_000_000_000 else ts_s * 1000
                if max_row_ms is None or row_ms > max_row_ms:
                    max_row_ms = row_ms
                tran_id = row.get("tranId")
                bill_id = str(tran_id).strip() if tran_id not in (None, "") else f"binance:{raw_sym}:{row_ms}"
                if bill_id in seen_bill_ids:
                    continue
                seen_bill_ids.add(bill_id)
                new_bills += 1
                out.append(
                    VenueFundingBill(
                        venue="BINANCE",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        asset=ccy or "USDT",
                    )
                )
            if len(rows) < page_limit or max_row_ms is None or max_row_ms >= end_ms:
                break
            if new_bills == 0 and max_row_ms <= cur_start_ms:
                break
            next_start_ms = max_row_ms if max_row_ms > cur_start_ms else (max_row_ms + 1)
            if next_start_ms > end_ms:
                break
            cur_start_ms = next_start_ms
        else:
            raise StartupSnapshotError("BINANCE income pagination exceeded max pages")
        return out

    @staticmethod
    def _extract_gate_contract_from_book_row(row: Mapping[str, Any]) -> str | None:
        raw_contract = row.get("contract")
        if isinstance(raw_contract, str) and raw_contract.strip():
            return raw_contract.strip().upper()
        text = str(row.get("text") or "").strip()
        if not text:
            return None
        for token in re.split(r"[\s:,;]+", text):
            cand = token.strip().upper()
            if cand.endswith("_USDT") and len(cand) > 5:
                return cand
        return None

    def _read_gate_funding_bills(self, start_ts: int, end_ts: int) -> list[VenueFundingBill]:
        out: list[VenueFundingBill] = []
        offset = 0
        seen_first_ids: set[str] = set()
        for _ in range(_MAX_PAGES):
            rows = self._gate_signed_get(
                "/account_book",
                {
                    "type": "fund",
                    "from": str(int(start_ts)),
                    "to": str(int(end_ts)),
                    "limit": "100",
                    "offset": str(offset),
                },
            )
            if not isinstance(rows, list):
                raise StartupSnapshotError("GATE account_book invalid payload")
            if not rows:
                break
            first_id = str(rows[0].get("id") or "") if isinstance(rows[0], dict) else ""
            if first_id and first_id in seen_first_ids:
                raise StartupSnapshotError("GATE account_book pagination loop")
            if first_id:
                seen_first_ids.add(first_id)
            for row in rows:
                if not isinstance(row, dict):
                    raise StartupSnapshotError("GATE invalid account_book row")
                btype = str(row.get("type") or "").strip().lower()
                if btype and btype != "fund":
                    continue
                raw_sym = self._extract_gate_contract_from_book_row(row)
                if not raw_sym:
                    continue
                sym = raw_sym[:-5] if raw_sym.endswith("_USDT") and len(raw_sym) > 5 else raw_sym
                try:
                    iid = gate_instrument_id(raw_sym)
                except ValueError:
                    raise StartupSnapshotError("GATE funding bill invalid contract") from None
                funding_usd = _exact_decimal(row.get("change"), "GATE account_book change")
                ts_s = _parse_ts_secs(row.get("time"), "GATE account_book time")
                raw_id = row.get("id")
                bill_id = str(raw_id).strip() if raw_id not in (None, "") else f"gate:{raw_sym}:{ts_s}"
                out.append(
                    VenueFundingBill(
                        venue="GATE",
                        symbol=sym,
                        instrument_id=iid,
                        bill_id=bill_id,
                        settle_ts=ts_s,
                        funding_usd=funding_usd,
                        asset="USDT",
                    )
                )
            if len(rows) < 100:
                break
            offset += len(rows)
        else:
            raise StartupSnapshotError("GATE account_book pagination exceeded max pages")
        return out
