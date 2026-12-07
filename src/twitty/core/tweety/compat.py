"""Runtime compatibility shims for tweety-ns 2.4.1 against current X web layout.

Fixes two upstream issues in tweety-ns 2.4.1:
1. X's logged-out landing page (`/?mx=2` without cookies) now serves `x-web`
   without the `responsive-web` webpack chunk map (`ondemand.s`), so
   `Request._init_local_api()` must fetch `get_home_html()` while keeping
   authenticated cookies instead of stripping them first.
2. X's webpack chunk map splits chunk id -> name (`59924:"ondemand.s"`) and
   chunk id -> hash (`59924:"<hex>"`), which breaks tweety's single-regex
   `ON_DEMAND_FILE_REGEX` (`'ondemand.s':'<hash>'`).

Also prefetches `ondemand.s.<hash>a.js` asynchronously inside `_init_local_api`
so `TransactionGenerator` does not block the asyncio event loop with a
synchronous HTTP call.
"""

from __future__ import annotations

import re

import httpx
from tweety import http as _tweety_http
from tweety import transaction as _tweety_tx

_PATCHED = False

_CHUNK_ID_RE = re.compile(r"""(\d+):\s*["']ondemand\.s["']""")
_ONDEMAND_TIMEOUT = 15.0


def _extract_ondemand_hash(html_text: str) -> str | None:
    # 1. Legacy single-map format: 'ondemand.s':'<hash>'
    legacy = _tweety_tx.ON_DEMAND_FILE_REGEX.search(html_text)
    if legacy:
        return legacy.group(1)

    # 2. Current two-map webpack format: <id>:"ondemand.s" ... <id>:"<hex>"
    id_match = _CHUNK_ID_RE.search(html_text)
    if id_match:
        cid = id_match.group(1)
        hash_match = re.search(rf"""\b{cid}:\s*["']([a-f0-9]+)["']""", html_text)
        if hash_match:
            return hash_match.group(1)
    return None


def _ondemand_url(file_hash: str) -> str:
    return f"https://abs.twimg.com/responsive-web/client-web/ondemand.s.{file_hash}a.js"


def _patched_get_indices(self, home_page_html=None):
    key_byte_indices: list[str] = []
    response = self.validate_response(home_page_html) or self.home_page_html
    js_text = getattr(response, "_twitty_ondemand_js", None)
    if js_text is None:
        file_hash = _extract_ondemand_hash(str(response))
        if file_hash:
            on_demand_resp = httpx.get(_ondemand_url(file_hash), timeout=_ONDEMAND_TIMEOUT)
            on_demand_resp.raise_for_status()
            js_text = on_demand_resp.text
    if js_text:
        for item in _tweety_tx.INDICES_REGEX.finditer(str(js_text)):
            key_byte_indices.append(item.group(2))
    if not key_byte_indices:
        raise Exception("Couldn't get animation key indices")
    nums = list(map(int, key_byte_indices))
    return nums[0], nums[1:]


async def _patched_init_local_api(self) -> None:
    if not self._transaction:
        if self._cookie:
            self._session.cookies.update(self._cookie)
        home_page_html = await self.get_home_html()
        file_hash = _extract_ondemand_hash(str(home_page_html))
        if file_hash:
            js_resp = await self._session.get(
                _ondemand_url(file_hash), timeout=_ONDEMAND_TIMEOUT
            )
            js_resp.raise_for_status()
            home_page_html._twitty_ondemand_js = js_resp.text
        self._transaction = _tweety_tx.TransactionGenerator(home_page_html)

    cookies = await self.remove_cookies()
    try:
        if not self._guest_token:
            self._guest_token = await self._get_guest_token()
    finally:
        self.cookies = cookies


def apply_tweety_patches() -> None:
    """Idempotently apply compatibility patches to tweety-ns."""
    global _PATCHED
    if _PATCHED:
        return
    _tweety_tx.TransactionGenerator.get_indices = _patched_get_indices
    _tweety_http.Request._init_local_api = _patched_init_local_api
    _PATCHED = True
