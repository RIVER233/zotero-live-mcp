"""Regression: local backend must not parse proxy env vars.

A malformed ``no_proxy`` entry such as ``[::1]`` makes httpx raise InvalidURL
while pyzotero builds its HTTP client. The local backend talks to 127.0.0.1 and
must therefore bypass proxy environment variables entirely.
"""

from __future__ import annotations

import zotero_mcp.client as zclient


def test_local_backend_bypasses_env_proxies(monkeypatch) -> None:
    monkeypatch.setattr(zclient, "_local_api_reachable", lambda: True)
    monkeypatch.setenv("no_proxy", "[::1]")

    client = zclient.ZoteroClient()
    zot = client._get_pyzotero()

    assert zot is not None
    assert zot.client.trust_env is False
