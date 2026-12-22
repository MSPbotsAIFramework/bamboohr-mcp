import json
from typing import Any

import httpx

DEFAULT_API_ROOT = "https://api.bamboohr.com/api/gateway.php"
DEFAULT_BASIC_PASSWORD = "mspbots"


class BambooHRError(Exception):
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        super().__init__(f"BambooHR API error {status_code}: {message}")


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
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{self._base_url}{path}",
                auth=self._auth,
                headers=self._headers(),
                params=self._clean_params(params),
            )
            self._raise_for_status(resp)
            return resp.json() if resp.status_code != 204 else None

    async def post(self, path: str, body: Any = None) -> httpx.Response:
        """POST and return the raw response.

        BambooHR's create-employee returns 201 with an empty body and a
        `Location` header pointing at the new record, so callers need the
        response object rather than a parsed body.
        """
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{self._base_url}{path}",
                auth=self._auth,
                headers=self._headers(json_body=True),
                json=body,
            )
            self._raise_for_status(resp)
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
        async with httpx.AsyncClient() as client:
            resp = await client.request(
                method,
                f"{self._root}{path[4:]}",
                auth=self._auth,
                headers=headers,
                params=self._clean_params(params),
                **kwargs,
            )
            self._raise_for_status(resp)
            if resp.status_code == 204 or not resp.content:
                return None
            try:
                return resp.json()
            except ValueError:
                return resp.text

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            # BambooHR often puts a human-readable reason in this header.
            reason = resp.headers.get("X-BambooHR-Error-Message")
            if reason:
                detail = f"{detail} ({reason})" if detail else reason
            raise BambooHRError(resp.status_code, str(detail))
