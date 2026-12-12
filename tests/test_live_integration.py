"""Optional live integration tests against real Ethereum RPC & Binance endpoints.

Run manually when network access is available:
    RUN_LIVE_TESTS=1 pytest -v tests/test_live_integration.py
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from bot.checkers.onchain import OnChainChecker, RpcPool
from bot.services.events import EventCandidate, EventService
from tests.conftest import InMemoryDatabase

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_TESTS") != "1",
    reason="Set RUN_LIVE_TESTS=1 to run live Ethereum RPC & Binance integration checks.",
)


@pytest.mark.asyncio
async def test_live_nfxcf_onchain_backfill_from_ethereum_mainnet() -> None:
    """Live Acceptance Test #6 (§7.1, §14 #6): real Ethereum RPC backfill for nFXCF."""
    db = InMemoryDatabase()
    svc = EventService(db=db, notifier=None)
    cand = EventCandidate(
        source="binance_web3_defi",
        source_event_id="live-nfxcf",
        event_type="defi",
        start_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        end_at=datetime(2027, 1, 29, 23, 59, tzinfo=timezone.utc),
        prize_pool_text="50,000 BNB",
        official_url="https://web3.binance.com/en/earn/rwa-plume-nfxcf",
        detail_en={
            "title": "Plume nFXCF",
            "short_title": "Plume nFXCF",
            "how_to_join": "Subscribe 100 USDC",
            "extra_json": {
                "deposit_token": "USDC",
                "min_deposit": "100 USDC",
                "lock_period": "2026-12-01 to 2027-01-29",
            },
        },
        defi_vault={
            "chain_id": 1,
            "receipt_token": "0x066d10e240999aea6798b2e2ca0bdac2923cbdff",
            "receipt_decimals": 6,
            "deposit_token": "USDC",
            "min_deposit": Decimal("100"),
            "start_block": 26531542,
            "last_scanned_block": 0,
            "prize_pool_usd": Decimal("50000"),
            "share_rule": "equal",
        },
    )
    ev, _ = await svc.ingest_candidate(cand, allow_ended=True, notify=False)
    rpc = RpcPool(eth_rpc_url=os.getenv("ETH_RPC_URL", ""))
    try:
        checker = OnChainChecker(rpc_pool=rpc, db=db)
        stats = await checker.scan_event_by_id(ev["id"])
        assert stats["unique_participants"] >= 2976
        assert stats["mint_events"] >= 2983
        ref_matches = [
            m
            for m in db.store.defi_mints.values()
            if m["tx_hash"]
            == "0xdc0680d96dde7278442ebcbb693c36ca9e5eb52a353a360e41075d691f01d583"
        ]
        assert len(ref_matches) == 1
        assert ref_matches[0]["recipient"] == "0x9b391c655e847033ee163a95d441b975ed23c553"
        assert ref_matches[0]["amount_raw"] == Decimal("96825099")
    finally:
        await rpc.close()
