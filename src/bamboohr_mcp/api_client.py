import json
import re
from typing import Any

import httpx

DEFAULT_API_ROOT = "https://api.bamboohr.com/api/gateway.php"
DEFAULT_BASIC_PASSWORD = "mspbots"


# POST endpoints that only query data; their failures are plain read errors.
_READ_POSTS = re.compile(r"^/api/v[0-9_]+/(datasets/[^/]+/(data|field-options)|time-tracking/break-policies/suggestions)$")


class BambooHRError(Exception):
    """A BambooHR answer that is not a success.

    For a change (any method but GET) a 3xx or 5xx leaves it unknown whether the change was made: `ambiguous`
    is true then and the generated tools report it through `to_envelope`. 429 means nothing was done.
    """

    def __init__(self, status_code: int, message: str, method: str = "GET", path: str = ""):
        self.read_only = method.upper() == "GET" or bool(_READ_POSTS.match(path))
        self.status_code = status_code
        self.method = method.upper()
        self.reason = message
        if status_code == 429 and not self.read_only:
            super().__init__(f"Not executed: BambooHR rate limit reached (HTTP 429). Retry later. {message}".strip())
        else:
            super().__init__(f"BambooHR API error {status_code}: {message}")

    @property
    def ambiguous(self) -> bool:
        return not self.read_only and (self.status_code >= 500 or 300 <= self.status_code < 400)

    @property
    def _code(self) -> str | None:
        return "upstream_error" if self.ambiguous else None

    def to_envelope(self) -> str:
        msg = (f"The change may have been made (BambooHR answered {self.status_code}). "
               "Check the current state before sending it again.")
        err = {"code": "upstream_error", "message": msg, "retryable": False, "http_status": self.status_code}
        return json.dumps({"error": err}, ensure_ascii=False)


class BambooHRClient:
    """Async httpx client for the BambooHR API (gateway.php form).

    Auth is carried per request (stateless — a fresh AsyncClient per call):
      - HTTP Basic: username = API key, password = fixed value (default "mspbots")
      - The company domain is a path segment: {api_root}/{domain}/v1/...
      - `Accept: application/json` forces JSON responses (BambooHR defaults to XML).
    """

    def __init__(
        self,
        api_key: str,
        domain: str,
        api_root: str = DEFAULT_API_ROOT,
        basic_password: str = DEFAULT_BASIC_PASSWORD,
    ):
        self._auth = httpx.BasicAuth(api_key, basic_password)
        self._base_url = f"{api_root.rstrip('/')}/{domain.strip('/')}/v1"
        self._root = f"{api_root.rstrip('/')}/{domain.strip('/')}"

    def _headers(self, *, json_body: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if json_body:
            headers["Content-Type"] = "application/json"
        return headers

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> Any:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            resp = await client.get(
                f"{self._base_url}{path}",
                auth=self._auth,
                headers=self._headers(),
                params=self._clean_params(params),
            )
            self._raise_for_status(resp, floor=400)  # old reads: only >= 400 is an error, as before
            return resp.json() if resp.status_code != 204 else None

    async def post(self, path: str, body: Any = None) -> httpx.Response:
        """POST and return the raw response.

        BambooHR's create-employee returns 201 with an empty body and a
        `Location` header pointing at the new record, so callers need the
        response object rather than a parsed body.
        """
        async with httpx.AsyncClient(follow_redirects=False) as client:
            resp = await client.post(
                f"{self._base_url}{path}",
                auth=self._auth,
                headers=self._headers(json_body=True),
                json=body,
            )
            self._raise_for_status(resp, "POST")
            return resp

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        form_body: dict | None = None,
        content: str | None = None,
        content_type: str | None = None,
        multipart_body: dict | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Generic call for spec-generated tools. `path` is the OpenAPI path (/api/v1/..., /api/v1_1/...,
        /api/v2/...); it maps to {api_root}/{domain}/<version>/... on the gateway."""
        if not path.startswith("/api/"):
            raise ValueError("path must start with /api/")
        if method.upper() == "GET":  # the page size a read tool advertises is sent when the caller gives none
            from .tools import generated_review

            params = {**generated_review.default_params("GET", path), **(params or {})}
        extra_headers = headers or {}
        headers = {**extra_headers, **self._headers()}
        kwargs: dict[str, Any] = {}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            kwargs["json"] = json_body
        elif form_body is not None:
            kwargs["data"] = form_body
        elif multipart_body is not None:
            kwargs["files"] = {k: (None, json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in multipart_body.items()}
        elif content is not None:
            headers["Content-Type"] = content_type or "text/plain"
            kwargs["content"] = content.encode()
        async with httpx.AsyncClient(follow_redirects=False) as client:
            resp = await client.request(
                method,
                f"{self._root}{path[4:]}",
                auth=self._auth,
                headers=headers,
                params=self._clean_params(params),
                **kwargs,
            )
            self._raise_for_status(resp, method, path)
            if resp.status_code == 204 or not resp.content:
                if method.upper() != "GET" and not _READ_POSTS.match(path) and resp.status_code in (201, 202, 204):
                    out = {"ok": True, "http_status": resp.status_code}  # a real empty success, not a blank 200
                    if resp.headers.get("Location"):
                        out["location"] = resp.headers["Location"]
                    return out
                return None
            try:
                return resp.json()
            except ValueError:
                if method.upper() != "GET" and not _READ_POSTS.match(path):
                    return {"raw_response": resp.text}  # a change answered with something that is not JSON confirms nothing
                return resp.text

    def _raise_for_status(self, resp: httpx.Response, method: str = "GET", path: str = "", floor: int = 300) -> None:
        # Redirects are never followed; for changes and generated tools a 3xx is not a success either.
        if resp.status_code >= floor:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            # BambooHR often puts a human-readable reason in this header.
            reason = resp.headers.get("X-BambooHR-Error-Message")
            if reason:
                detail = f"{detail} ({reason})" if detail else reason
            text = re.sub(r"""(?i)(['"]?[\w-]*(?:private_?key|secret|token|password|api_?key)[\w-]*['"]?\s*[:=]\s*)(['"]?)[^'",}\s]+""",
                          r"\1\2[hidden]", str(detail))
            raise BambooHRError(resp.status_code, text, method, path)
