"""T-725 review rules: audited read set, withheld keys, old-write handling, tool-list size (all transport mocked)."""
import asyncio
import json
import re

import httpx
import pytest

from bamboohr_mcp.api_client import BambooHRClient, BambooHRError
from bamboohr_mcp.config import Settings
from bamboohr_mcp.server import create_mcp_server
from bamboohr_mcp.tools import employees, explicit, generated as G, generated_review
from bamboohr_mcp.tools.generated_ops import OPS

READS = [o for o in OPS if o["cls"] == "read"]


def _server():
    s = Settings(auth_mode="env", bamboohr_domain="acme", bamboohr_api_key="k")
    return create_mcp_server(s, check_grant=lambda n=None: True)


def test_all_classes_are_registered_and_nothing_is_never_served():
    names = {t.name for t in asyncio.run(_server().list_tools())}
    assert {o["name"] for o in OPS} <= names
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert not G.NEVER_SERVED


def test_audited_counts_and_risky_reads_demoted():
    assert len(READS) == 62
    by = {o["name"]: o for o in OPS}
    for n in ("get_data_from_dataset_v2", "get_total_rewards_statement", "list_employees_609948", "list_users",
              "get_report_by_id", "list_webhooks", "get_employee_table_data", "list_time_off_requests_v1"):
        assert by["bamboohr_" + n]["cls"] == "restricted_read"


def test_all_new_tools_marked_and_untested():
    assert G.UNTESTED is True
    tools = asyncio.run(_server().list_tools())
    gen = [t for t in tools if t.name in {o["name"] for o in READS}]
    assert gen and all(t.meta["requiresExplicitGrant"] is True for t in gen)
    assert all("[not yet tested with a live account]" in t.description for t in gen)


def test_listing_under_1mb():
    tools = asyncio.run(_server().list_tools())
    assert len(json.dumps([t.model_dump(mode="json") for t in tools])) < 1_000_000


@pytest.mark.parametrize("key", ["workEmail", "homePhone", "mobilePhone", "userName", "payRate", "hourlyRate", "salary",
                                 "customField1", "customFields", "downloadUrl", "link", "externalLink", "publishedId",
                                 "requestBody", "command", "script", "connectionString", "trace", "log", "notes",
                                 "budget", "cost", "price", "revenue", "margin", "password", "token", "ssn"])
def test_withheld_keys_dropped(key):
    assert G.slim({key: "x", "id": 1}) == {"id": 1}


@pytest.mark.parametrize("key", ["costCenter", "cost_centre_id", "description", "conversionRate", "taxRate", "currency", "name"])
def test_kept_keys(key):
    assert G.slim({key: "x"}) == {key: "x"}


def test_pair_value_hidden_by_name():
    assert G.slim({"name": "Custom Field 1", "value": "secret", "id": 2}) == {"name": "Custom Field 1", "id": 2}


def test_explicit_header_gate_present():
    assert explicit.HEADER == "x-mspbots-explicit-tools"


def _create(monkeypatch, response):
    async def send(client, request, **kw):
        send.calls.append(request)
        if isinstance(response, Exception):
            raise response
        return response

    send.calls = []
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("t")
    employees.register(mcp, lambda: BambooHRClient("k", "acme"))
    out = asyncio.run(mcp.call_tool("bamboohr_create_employee", {"first_name": "A", "last_name": "B"}))
    text = out[0][0].text if isinstance(out, tuple) else out[0].text
    return text, send.calls


def test_create_employee_429_not_executed(monkeypatch):
    text, calls = _create(monkeypatch, httpx.Response(429, text="slow down"))
    assert "Not executed" in text and "Retry later" in text and len(calls) == 1


@pytest.mark.parametrize("resp", [httpx.Response(500, text="x"), httpx.Response(302, headers={"Location": "http://e/x"}),
                                  httpx.ConnectTimeout("t")])
def test_create_employee_ambiguous(monkeypatch, resp):
    text, calls = _create(monkeypatch, resp)
    assert "MAY HAVE BEEN CREATED" in text and len(calls) == 1


def test_create_employee_4xx_shows_reason(monkeypatch):
    text, _ = _create(monkeypatch, httpx.Response(400, headers={"X-BambooHR-Error-Message": "bad field"}, text=""))
    assert "400" in text and "bad field" in text and "may have been" not in text


def test_create_employee_success_unchanged(monkeypatch):
    text, _ = _create(monkeypatch, httpx.Response(201, headers={"Location": "http://x/employees/9"}))
    assert json.loads(text)["employee_id"] == "9"


@pytest.mark.asyncio
async def test_generic_write_redirect_not_followed_and_ambiguous(monkeypatch):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(307, headers={"Location": "http://other/"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    with pytest.raises(BambooHRError) as ei:
        await BambooHRClient("k", "acme").request("PUT", "/api/v1/x", json_body={"a": 1})
    assert ei.value.ambiguous and len(sent) == 1
    assert "may have been made" in json.loads(ei.value.to_envelope())["error"]["message"]


@pytest.mark.asyncio
async def test_generic_write_429_and_4xx(monkeypatch):
    async def send(client, request, **kw):
        return httpx.Response(send.st, json={"message": "vendor says no"}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    c = BambooHRClient("k", "acme")
    send.st = 429
    with pytest.raises(BambooHRError) as ei:
        await c.request("POST", "/api/v1/x", json_body={})
    assert not ei.value.ambiguous and "Not executed" in str(ei.value)
    send.st = 422
    with pytest.raises(BambooHRError) as ei:
        await c.request("POST", "/api/v1/x", json_body={})
    assert not ei.value.ambiguous and "vendor says no" in str(ei.value)


# ---- round 2 ----
import re as _re

READS2 = [o for o in OPS if o["cls"] == "read"]


def _call(monkeypatch, name, args, handler):
    seen = []

    async def send(client, request, **kw):
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    out = asyncio.run(_server().call_tool(name, args))
    text = out[0][0].text if isinstance(out, tuple) else out[0].text
    return text, seen


@pytest.mark.parametrize("key", ["bankAccount", "bank_account", "body", "text", "output", "stdout", "customStuff", "custom_stuff",
                                 "payFrequency", "pay_frequency", "rate", "Rate", "requestBody", "partnerUrl", "partnerurl",
                                 "href", "apiKey", "api_key", "secretKey", "refreshToken", "homeEmail", "work_phone"])
def test_withheld_round2(key):
    assert G.slim({key: "x", "id": 1}) == {"id": 1}
    assert G.slim({"a": [{"b": {key: "x", "id": 2}}]}) == {"a": [{"b": {"id": 2}}]}


@pytest.mark.parametrize("key", ["customer", "context", "footprint", "cost_centre", "costCenter", "conversionRate", "taxRate",
                                 "exchangeRate", "currency", "description", "name", "title", "status"])
def test_kept_round2(key):
    assert G.slim({key: "x"}) == {key: "x"}


def test_name_value_pair_custom_hidden():
    assert G.slim([{"name": "customStuff", "value": "v", "id": 1}]) == [{"name": "customStuff", "id": 1}]


def test_demoted_and_params_removed():
    by = {o["name"]: o for o in OPS}
    assert by["bamboohr_list_company_files"]["cls"] == "restricted_read"
    assert by["bamboohr_get_time_off_balance"]["cls"] == "restricted_read"
    bad = {"filter", "order_by", "orderby", "sort", "sort_by", "sort_order", "select", "expand", "include_counts", "type"}
    for o in READS2:
        assert not {p["py"] for p in o["params"]} & bad, o["name"]
        assert not any("count" in p["wire"].lower().replace("country", "") for p in o["params"])


def test_params_not_in_listing():
    tools = {t.name: t for t in asyncio.run(_server().list_tools())}
    for n in ("bamboohr_get_break_policy", "bamboohr_list_break_policies", "bamboohr_get_changed_employee_ids",
              "bamboohr_get_locations", "bamboohr_list_projects"):
        props = tools[n].inputSchema["properties"]
        assert not {"include_counts", "type", "filter", "sort", "select", "expand"} & set(props), n
    assert "bamboohr_list_company_files" in tools and "bamboohr_get_time_off_balance" in tools  # served as restricted reads


@pytest.mark.parametrize("name,arg", [("bamboohr_list_break_policies", "limit"), ("bamboohr_list_reports", "page_size"),
                                      ("bamboohr_list_projects", "page_size"), ("bamboohr_get_locations", "page_size")])
@pytest.mark.parametrize("val", [51, 500, 1000, 0, -1])
def test_page_size_refused_before_request(monkeypatch, name, arg, val):
    text, seen = _call(monkeypatch, name, {arg: val}, lambda r: httpx.Response(200, json=[]))
    assert "invalid_argument" in text and "50" in text and not seen


def test_page_size_50_passes(monkeypatch):
    text, seen = _call(monkeypatch, "bamboohr_list_projects", {"page_size": 50}, lambda r: httpx.Response(200, json=[]))
    assert len(seen) == 1 and seen[0].url.params["pageSize"] == "50"


def test_local_limit_offset_not_sent_upstream(monkeypatch):
    rows = [{"id": i, "name": f"n{i}"} for i in range(120)]
    text, seen = _call(monkeypatch, "bamboohr_get_statuses", {"limit": 10, "offset": 5}, lambda r: httpx.Response(200, json=rows))
    assert not seen[0].url.params
    d = json.loads(text)
    assert [r["id"] for r in d["items"]] == list(range(5, 15)) and "offset=15" in d["next"]
    text, _ = _call(monkeypatch, "bamboohr_get_statuses", {}, lambda r: httpx.Response(200, json=rows))
    d = json.loads(text)
    assert len(d["items"]) == 50 and "offset=50" in d["next"]
    _, seen = _call(monkeypatch, "bamboohr_get_statuses", {"limit": 51}, lambda r: httpx.Response(200, json=rows))
    assert not seen


def test_char_truncation_says_how_to_continue(monkeypatch):
    big = {"data": [{"id": i, "name": "x" * 500} for i in range(49)]}
    text, _ = _call(monkeypatch, "bamboohr_list_projects", {"page": 2, "page_size": 50}, lambda r: httpx.Response(200, json=big["data"]))
    d = json.loads(text)
    assert d["truncated"] is True and "page=3" in d["next"]


def test_item_truncation_marker_says_how_to_continue(monkeypatch):
    rows = {"projects": [{"id": i} for i in range(80)]}
    text, _ = _call(monkeypatch, "bamboohr_list_projects", {}, lambda r: httpx.Response(200, json=rows))
    d = json.loads(text)
    assert "page=2" in d["next"]


def test_old_create_empty_200_without_location(monkeypatch):
    text, calls = _create(monkeypatch, httpx.Response(200))
    assert "MAY HAVE BEEN CREATED" in text and "bamboohr_list_employees" in text and "created\"" not in text and len(calls) == 1


def test_old_reads_ignore_3xx_like_trunk(monkeypatch):
    async def send(client, request, **kw):
        return httpx.Response(302, json={"a": 1}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    assert asyncio.run(BambooHRClient("k", "acme").get("/employees/0")) == {"a": 1}
    with pytest.raises(BambooHRError):
        asyncio.run(BambooHRClient("k", "acme").request("GET", "/api/v1/x"))


# ---- round 3 ----
@pytest.mark.parametrize("key", ["fax", "faxNumber", "workFax", "tel", "telephone", "cellPhone", "cell", "homeAddress", "home_address",
                                 "address1", "address2", "streetAddress", "zipCode", "postalCode", "homePhone"])
def test_contact_and_home_keys_dropped(key):
    assert G.slim({key: "x", "id": 1}) == {"id": 1}
    assert G.slim([{"name": "k", "v": [{key: "x", "id": 2}]}]) == [{"name": "k", "v": [{"id": 2}]}]


@pytest.mark.parametrize("key", ["hotel", "excellent", "template", "location", "country", "city", "state"])
def test_contact_pattern_keeps_neighbours(key):
    assert G.slim({key: "x"}) == {key: "x"}


def test_job_summaries_without_description(monkeypatch):
    rows = [{"id": 1, "title": "Dev", "description": "<p>free text</p>", "jobDescription": "x",
             "location": {"name": "HQ", "description": "d"}}]
    text, _ = _call(monkeypatch, "bamboohr_get_job_summaries", {}, lambda r: httpx.Response(200, json=rows))
    assert "free text" not in text and "description" not in text.lower() and '"title":"Dev"' in text and "HQ" in text


def test_description_kept_on_other_tools(monkeypatch):
    text, _ = _call(monkeypatch, "bamboohr_list_time_off_types", {}, lambda r: httpx.Response(200, json=[{"id": 1, "description": "keep"}]))
    assert "keep" in text


@pytest.mark.parametrize("name", ["bamboohr_list_projects", "bamboohr_scheduling_list_timezones", "bamboohr_list_break_assessments",
                                  "bamboohr_list_time_tracking_configurations", "bamboohr_list_reports"])
def test_default_page_size_sent_upstream(monkeypatch, name):
    _, seen = _call(monkeypatch, name, {}, lambda r: httpx.Response(200, json=[]))
    size = [p for p in {o["name"]: o for o in OPS}[name]["params"] if p["py"] in ("page_size", "limit")][0]
    assert seen[0].url.params[size["wire"]] == "50"


def test_explicit_page_size_wins(monkeypatch):
    _, seen = _call(monkeypatch, "bamboohr_list_projects", {"page_size": 20}, lambda r: httpx.Response(200, json=[]))
    assert seen[0].url.params["pageSize"] == "20"


def test_page_size_descriptions_not_contradictory():
    for o in READS2:
        for p in o["params"]:
            if p["py"] in ("page_size", "limit") and not p.get("local"):
                d = p["desc"]
                assert "Defaults to 50; maximum 50" in d and not re.search(r"(?i)defaults to (100|20|500)|maximum (is )?(100|500|1000)", d), (o["name"], d)


def test_read_429_keeps_trunk_wording(monkeypatch):
    async def send(client, request, **kw):
        return httpx.Response(429, text="slow", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    with pytest.raises(BambooHRError) as ei:
        asyncio.run(BambooHRClient("k", "acme").get("/employees/0"))
    assert str(ei.value) == "BambooHR API error 429: slow"
    with pytest.raises(BambooHRError) as ei:
        asyncio.run(BambooHRClient("k", "acme").request("GET", "/api/v1/x"))
    assert str(ei.value) == "BambooHR API error 429: slow"
    with pytest.raises(BambooHRError) as ei:
        asyncio.run(BambooHRClient("k", "acme").request("PUT", "/api/v1/x", json_body={}))
    assert "Not executed" in str(ei.value)


# ---- round 2 ----
@pytest.mark.parametrize("key", ["defaultRate", "default_rate", "overtimeRate", "overtime_rate", "pay", "htmlContent", "html_content"])
def test_withheld_round3(key):
    assert G.slim({key: "x", "id": 1}) == {"id": 1}
    assert G.slim({"a": [{"b": {key: "x", "id": 2}}]}) == {"a": [{"b": {"id": 2}}]}


@pytest.mark.parametrize("key", ["multiplier", "payer", "payload", "paymentMethod", "overtime"])
def test_kept_round3(key):
    assert G.slim({key: "x"}) == {key: "x"}


def test_currency_rates_map_kept_pay_rate_dropped():
    d = {"baseCurrency": "USD", "rates": {"USD": 1, "EUR": 0.9, "GBP": 0.8}, "rate": 5, "payRate": 9}
    assert G.slim(d) == {"baseCurrency": "USD", "rates": {"USD": 1, "EUR": 0.9, "GBP": 0.8}}


def test_currency_conversions_reply(monkeypatch):
    body = {"baseCurrency": "USD", "rates": {"USD": 1, "EUR": 0.9}}
    text, _ = _call(monkeypatch, "bamboohr_get_currency_conversions", {}, lambda r: httpx.Response(200, json=body))
    assert json.loads(text)["rates"] == {"USD": 1, "EUR": 0.9}


def test_contractor_page_limit_capped(monkeypatch):
    for page in ({"limit": 2500}, {"limit": 51}, {"limit": 0}, {"limit": "x"}, {"limit": True}, {"sort": "x"}):
        text, seen = _call(monkeypatch, "bamboohr_billed_standard_contractor_ids", {"page": page}, lambda r: httpx.Response(200, json={}))
        assert "invalid_argument" in text and not seen, page
    _, seen = _call(monkeypatch, "bamboohr_billed_standard_contractor_ids", {}, lambda r: httpx.Response(200, json={"data": [1]}))
    assert seen[0].url.params["page[limit]"] == "50"
    _, seen = _call(monkeypatch, "bamboohr_billed_standard_contractor_ids", {"page": {"after": "c1"}}, lambda r: httpx.Response(200, json={"data": [1]}))
    assert seen[0].url.params["page[limit]"] == "50" and seen[0].url.params["page[after]"] == "c1"
    _, seen = _call(monkeypatch, "bamboohr_billed_standard_contractor_ids", {"page": {"limit": 10}}, lambda r: httpx.Response(200, json={"data": [1]}))
    assert seen[0].url.params["page[limit]"] == "10"


def test_contractor_big_reply_no_crash(monkeypatch):
    big = {"data": [{"id": i, "name": "x" * 500} for i in range(60)]}
    text, _ = _call(monkeypatch, "bamboohr_billed_standard_contractor_ids", {"page": {"limit": 50}}, lambda r: httpx.Response(200, json=big))
    d = json.loads(text)
    assert "after" in d["next"] and "meta.page" in d["next"]


def test_training_types_local_limit_offset(monkeypatch):
    body = {str(i): {"name": f"t{i}"} for i in range(120)}
    text, seen = _call(monkeypatch, "bamboohr_list_training_types", {"limit": 10, "offset": 5}, lambda r: httpx.Response(200, json=body))
    assert not seen[0].url.params
    d = json.loads(text)
    assert list(d) == [str(i) for i in range(5, 15)] + ["next"] and "offset=15" in d["next"]
    d = json.loads(_call(monkeypatch, "bamboohr_list_training_types", {}, lambda r: httpx.Response(200, json=body))[0])
    assert len(d) == 51 and "offset=50" in d["next"]


def test_changed_employee_ids_local_limit_offset(monkeypatch):
    body = {"latest": "2024-01-01T00:00:00Z", "employees": {str(i): {"id": str(i), "lastChanged": "t"} for i in range(80)}}
    text, seen = _call(monkeypatch, "bamboohr_get_changed_employee_ids", {"since": "2020-01-01T00:00:00Z", "limit": 5, "offset": 70},
                       lambda r: httpx.Response(200, json=body))
    assert "limit" not in seen[0].url.params and "offset" not in seen[0].url.params
    d = json.loads(text)
    assert list(d["employees"]) == [str(i) for i in range(70, 75)] and "offset=75" in d["next"] and d["latest"]
    d = json.loads(_call(monkeypatch, "bamboohr_get_changed_employee_ids", {"since": "2020-01-01T00:00:00Z", "offset": 78},
                         lambda r: httpx.Response(200, json=body))[0])
    assert list(d["employees"]) == ["78", "79"] and "next" not in d


STALE = re.compile(r"per page|pageSize|OData|orderBy|includeCounts|`filter`|max(imum)? (1000|500|100)|defaults to 100|may not exceed")


def test_summaries_not_stale():
    for o in READS2:
        assert not STALE.search(o["summary"]), (o["name"], o["summary"])
    by = {o["name"]: o for o in OPS}
    for n in ("list_reports", "list_projects", "list_break_assessments"):
        assert "at most 50 items" in by["bamboohr_" + n]["summary"]
    tools = {t.name: t for t in asyncio.run(_server().list_tools())}
    assert "500 records" not in tools["bamboohr_list_reports"].description


# ---- writes, secrets, blank answers ----

def _one(monkeypatch, name, args, response):
    from mcp.server.fastmcp import FastMCP

    async def send(client, request, **kw):
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    mcp = FastMCP("t")
    G.register(mcp, lambda: BambooHRClient("k", "acme"), check_grant=lambda n: True, guard=generated_review.guard, shape=generated_review.shape)
    out = asyncio.run(mcp.call_tool(name, args))
    return out[0][0].text if isinstance(out, tuple) else out[0].text


def test_blank_200_write_is_unknown_not_ok(monkeypatch):
    t = _one(monkeypatch, "bamboohr_delete_location", {"id": "3"}, httpx.Response(200, content=b""))
    err = json.loads(t)["error"]
    assert err["retryable"] is False and "may already have been carried out" in err["message"]


@pytest.mark.parametrize("status", [201, 204])
def test_real_empty_success_is_ok(monkeypatch, status):
    t = _one(monkeypatch, "bamboohr_delete_location", {"id": "3"}, httpx.Response(status))
    assert json.loads(t)["ok"] is True


def test_webhook_private_key_only_in_create_webhook(monkeypatch):
    body = {"id": "7", "privateKey": "PK-SECRET-123"}
    t = _one(monkeypatch, "bamboohr_create_webhook", {"body": {"name": "n", "url": "https://x.example", "format": "json"}},
              httpx.Response(201, json=body))
    assert "PK-SECRET-123" in t
    for name in ("bamboohr_get_webhook", "bamboohr_update_webhook"):
        args = {"id": "7"} if name.endswith("get_webhook") else {"id": "7", "body": {"name": "n"}}
        assert "PK-SECRET-123" not in _one(monkeypatch, name, args, httpx.Response(200, json=body))


def test_create_webhook_registered_with_secret_wording():
    tool = next(t for t in asyncio.run(_server().list_tools()) if t.name == "bamboohr_create_webhook")
    assert tool.description.startswith("Returns a secret (the webhook private key) in plain text")
    assert tool.meta["requiresExplicitGrant"] is True
    op = next(o for o in OPS if o["name"] == "bamboohr_create_webhook")
    assert op["cls"] == "high_risk"


def test_secret_not_in_error_or_log(monkeypatch, caplog):
    t = _one(monkeypatch, "bamboohr_create_webhook", {"body": {"name": "n"}}, httpx.Response(500, json={"privateKey": "PK-SECRET-123"}))
    assert "PK-SECRET-123" not in t and "PK-SECRET-123" not in caplog.text


def test_webhook_error_is_once_and_unretryable(monkeypatch):
    t = _one(monkeypatch, "bamboohr_create_webhook", {"body": {"name": "n"}}, httpx.ReadTimeout("slow"))
    assert json.loads(t)["error"]["retryable"] is False


def test_non_json_200_to_a_change_is_unknown(monkeypatch):
    t = _one(monkeypatch, "bamboohr_delete_location", {"id": "3"}, httpx.Response(200, text="<html>ok</html>"))
    err = json.loads(t)["error"]
    assert err["retryable"] is False and "not JSON" in err["message"]


def test_change_tools_say_what_they_do():
    tools = {t.name: t for t in asyncio.run(_server().list_tools())}
    for o in OPS:
        if o["cls"] in ("write", "high_risk"):
            t = tools[o["name"]]
            assert t.annotations.readOnlyHint is False
            assert ("cannot be restored" in t.description) == (o["method"] == "DELETE" or o["cls"] == "high_risk") or o["name"] == "bamboohr_create_webhook"
            if o["method"] == "DELETE":
                assert t.annotations.destructiveHint is True


def test_dataset_body_filter_and_sort_refused(monkeypatch):
    t = _one(monkeypatch, "bamboohr_get_data_from_dataset_v2",
             {"dataset_name": "employee", "body": {"fields": ["id"], "filter": {"x": 1}}}, httpx.Response(200, json={}))
    assert "invalid_argument" in t


def test_restricted_reads_lose_filter_and_sort_params():
    tools = {t.name: t for t in asyncio.run(_server().list_tools())}
    for o in OPS:
        if o["cls"] == "restricted_read":
            props = set(tools[o["name"]].inputSchema.get("properties", {}))
            assert not props & {"filter", "sort", "order_by", "select", "fields", "include", "query"}, o["name"]


def test_vendor_error_does_not_echo_secret(monkeypatch):
    t = _one(monkeypatch, "bamboohr_create_webhook", {"body": {"name": "n"}},
             httpx.Response(400, json={"error": "bad", "privateKey": "PLAINSECRET"}))
    assert "PLAINSECRET" not in t and "bad" in t
