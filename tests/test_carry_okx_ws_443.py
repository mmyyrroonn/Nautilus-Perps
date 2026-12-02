"""Unit tests verifying OKX Data/Execution client WebSocket endpoints use port 443."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import pytest

from nautilus_trader.adapters.okx import OKXEnvironment
from src.carry.config import load_carry_plan
from src.carry.runtime import (
    OKX_WS_BUSINESS_DEMO,
    OKX_WS_BUSINESS_LIVE,
    OKX_WS_PRIVATE_DEMO,
    OKX_WS_PRIVATE_LIVE,
    OKX_WS_PUBLIC_DEMO,
    OKX_WS_PUBLIC_LIVE,
    build_data_clients,
    build_execution_clients,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _assert_wss_443_url(url: str | None, expected: str) -> None:
    assert url == expected
    assert ":8443" not in url
    parsed = urlparse(url)
    assert parsed.scheme == "wss"
    assert parsed.port is None


def test_okx_ws_443_constants() -> None:
    expected = {
        OKX_WS_PUBLIC_LIVE: "wss://ws.okx.com/ws/v5/public",
        OKX_WS_PRIVATE_LIVE: "wss://ws.okx.com/ws/v5/private",
        OKX_WS_BUSINESS_LIVE: "wss://ws.okx.com/ws/v5/business",
        OKX_WS_PUBLIC_DEMO: "wss://wspap.okx.com/ws/v5/public",
        OKX_WS_PRIVATE_DEMO: "wss://wspap.okx.com/ws/v5/private",
        OKX_WS_BUSINESS_DEMO: "wss://wspap.okx.com/ws/v5/business",
    }
    assert len(expected) == 6
    for actual, target in expected.items():
        _assert_wss_443_url(actual, target)


@pytest.mark.parametrize(
    ("environment", "expected_okx_env", "expected_public", "expected_business"),
    [
        (
            "mainnet",
            OKXEnvironment.LIVE,
            "wss://ws.okx.com/ws/v5/public",
            "wss://ws.okx.com/ws/v5/business",
        ),
        (
            "testnet",
            OKXEnvironment.DEMO,
            "wss://wspap.okx.com/ws/v5/public",
            "wss://wspap.okx.com/ws/v5/business",
        ),
    ],
)
def test_build_data_clients_okx_uses_port_443_urls(
    environment: str,
    expected_okx_env: OKXEnvironment,
    expected_public: str,
    expected_business: str,
) -> None:
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(base_plan, venues=("OKX",), environment=environment)

    clients = build_data_clients(plan)
    assert len(clients) == 1
    client_id, _factory, cfg = clients[0]

    assert client_id == "OKX"
    assert cfg.environment == expected_okx_env
    _assert_wss_443_url(cfg.base_url_ws_public, expected_public)
    _assert_wss_443_url(cfg.base_url_ws_business, expected_business)


@pytest.mark.parametrize(
    ("environment", "expected_okx_env", "env_prefix", "expected_private", "expected_business"),
    [
        (
            "mainnet",
            OKXEnvironment.LIVE,
            "OKX_",
            "wss://ws.okx.com/ws/v5/private",
            "wss://ws.okx.com/ws/v5/business",
        ),
        (
            "testnet",
            OKXEnvironment.DEMO,
            "OKX_DEMO_",
            "wss://wspap.okx.com/ws/v5/private",
            "wss://wspap.okx.com/ws/v5/business",
        ),
    ],
)
def test_build_execution_clients_okx_uses_port_443_urls(
    environment: str,
    expected_okx_env: OKXEnvironment,
    env_prefix: str,
    expected_private: str,
    expected_business: str,
) -> None:
    base_plan = load_carry_plan(REPO_ROOT / "config" / "carry-paper.toml")
    plan = replace(base_plan, venues=("OKX",), environment=environment)
    creds = {
        f"{env_prefix}API_KEY": "dummy-key",
        f"{env_prefix}API_SECRET": "dummy-secret",
        f"{env_prefix}API_PASSPHRASE": "dummy-passphrase",
    }

    clients = build_execution_clients(plan, environ=creds)
    assert len(clients) == 1
    client_id, _factory, cfg = clients[0]

    assert client_id == "OKX"
    assert cfg.environment == expected_okx_env
    _assert_wss_443_url(cfg.base_url_ws_private, expected_private)
    _assert_wss_443_url(cfg.base_url_ws_business, expected_business)
