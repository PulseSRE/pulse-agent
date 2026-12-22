"""Scanning does not depend on anyone having Pulse open."""

from __future__ import annotations

import asyncio

import pytest
from fastapi import WebSocketDisconnect

import sre_agent.api.ws_endpoints as ws
from sre_agent.monitor.cluster_monitor import ClusterMonitor


class _Browser:
    """Subscribes, then closes the tab."""

    def __init__(self):
        self.query_params = {"token": "t"}
        self.headers: dict = {}
        self.received = 0

    async def accept(self):
        pass

    async def close(self, *a, **k):
        raise AssertionError(f"refused: {a}")

    async def send_json(self, _message):
        pass

    async def receive_text(self):
        self.received += 1
        if self.received == 1:
            return '{"type": "subscribe_monitor", "trustLevel": 1}'
        raise WebSocketDisconnect


@pytest.fixture
def monitor(monkeypatch):
    m = ClusterMonitor()
    m.scan_interval = 0.01
    m.scans = 0

    async def scan():
        m.scans += 1
        m.active = getattr(m, "active", 0) + 1
        m.most_active = max(getattr(m, "most_active", 0), m.active)
        await asyncio.sleep(0.005)
        m.active -= 1

    monkeypatch.setattr(m, "run_scan", scan)
    monkeypatch.setattr(ws, "_verify_ws_token", lambda _w: "t")

    async def get():
        return m

    monkeypatch.setattr(ws, "get_cluster_monitor", get)
    return m


async def _stop(monitor):
    monitor.running = False
    if monitor._loop_task:
        await asyncio.wait_for(monitor._loop_task, 2)


@pytest.mark.asyncio
async def test_closing_the_last_tab_does_not_stop_scanning(monitor):
    monitor.ensure_running()
    await ws.websocket_monitor(_Browser())
    assert monitor.subscriber_count == 0
    before = monitor.scans
    await asyncio.sleep(0.1)
    assert monitor.running
    assert monitor.scans > before
    await _stop(monitor)


@pytest.mark.asyncio
async def test_many_clients_share_one_loop(monitor):
    await asyncio.gather(*(ws.websocket_monitor(_Browser()) for _ in range(5)))
    await asyncio.sleep(0.05)
    assert monitor.most_active == 1
    await _stop(monitor)


@pytest.mark.asyncio
async def test_a_failed_first_scan_does_not_end_the_loop(monitor, monkeypatch):
    calls = []

    async def scan():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("API server not up yet")

    real_sleep = asyncio.sleep
    monkeypatch.setattr(monitor, "run_scan", scan)
    monkeypatch.setattr("sre_agent.monitor.cluster_monitor.asyncio.sleep", lambda _s: real_sleep(0))
    monitor.ensure_running()
    for _ in range(20):
        await real_sleep(0)
    assert len(calls) > 1
    await _stop(monitor)
