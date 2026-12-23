# Copyright 2026 MSPbots.ai
# SPDX-License-Identifier: Apache-2.0
"""Tools shipped switched off, over HTTP as a gateway or the Context Engine calls this server (all transport mocked)."""
import httpx
import pytest
from starlette.testclient import TestClient

from bamboohr_mcp.__main__ import _build_http_app
from bamboohr_mcp.config import Settings
from bamboohr_mcp.server import create_mcp_server
from bamboohr_mcp.tools import explicit
from bamboohr_mcp.tools.generated_ops import OPS

OPEN = {explicit.HEADER: "1"}
HAND_WRITTEN = {
    "bamboohr_create_employee", "bamboohr_get_employee", "bamboohr_list_employees",
    "bamboohr_list_fields", "bamboohr_list_time_off_requests",
}


@pytest.fixture
def rpc(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "employees": []}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    settings = Settings(auth_mode="env", bamboohr_domain="acme", bamboohr_api_key="k")
    mcp = create_mcp_server(settings, check_grant=explicit.opened)
    with TestClient(_build_http_app(mcp, settings)) as client:

        def call(method, params=None, headers=None):
            r = client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                headers={"Accept": "application/json, text/event-stream", **(headers or {})},
            )
            assert r.status_code == 200, r.text
            return r.json()["result"]

        call.sent = sent
        yield call


def tools(result):
    return {t["name"]: t for t in result["tools"]}


def _plain_server_names():
    import asyncio

    settings = Settings(auth_mode="env", bamboohr_domain="acme", bamboohr_api_key="k")
    return {t.name for t in asyncio.run(create_mcp_server(settings).list_tools())}


def test_listing_without_the_header_is_what_it_was_before(rpc):
    before = tools(rpc("tools/list"))
    assert set(before) == _plain_server_names()  # identical to a server built without check_grant
    assert set(before) >= HAND_WRITTEN
    assert not any(op["name"] in before for op in OPS if op["name"] not in HAND_WRITTEN)


def test_new_tools_are_listed_only_with_the_header_and_all_marked(rpc):
    before = tools(rpc("tools/list"))
    after = tools(rpc("tools/list", headers=OPEN))
    new = set(after) - set(before)
    reads = {op["name"] for op in OPS if op["cls"] == "read" and op["name"] not in HAND_WRITTEN}
    assert new == reads and new
    assert all(after[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: after[n] for n in before} == before
    assert set(tools(rpc("tools/list"))) == set(before)


def test_a_new_tool_is_refused_without_the_header(rpc):
    name = next(op["name"] for op in OPS if op["cls"] == "read" and op["method"] == "GET" and not [p for p in op["params"] if not p.get("local")] and op["name"] not in HAND_WRITTEN)
    refused = rpc("tools/call", {"name": name, "arguments": {}})
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent
    ok = rpc("tools/call", {"name": name, "arguments": {}}, OPEN)
    assert not ok.get("isError")
    assert len(rpc.sent) == 1


@pytest.mark.parametrize("cls", ["write", "high_risk", "restricted_read"])
def test_the_header_does_not_open_writes_or_secrets(rpc, cls):
    names = [op["name"] for op in OPS if op["cls"] == cls and op["name"] not in HAND_WRITTEN]
    assert names
    listed = tools(rpc("tools/list", headers=OPEN))
    assert not set(names) & set(listed)
    for name in names:
        assert rpc("tools/call", {"name": name, "arguments": {"confirm": True}}, OPEN)["isError"]
    assert not rpc.sent
