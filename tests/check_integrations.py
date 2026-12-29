"""Offline MCP SDK interoperability, without any listener or access to a real vault."""

import asyncio
import json
from importlib.metadata import version

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from tests.test_integrations import Integrations


async def check():
    fixture = Integrations()
    try:
        fixture.setUp()
        token = fixture.issue("analytics:read", "mail:search", "documents:search")

        def dispatch(req):
            assert str(req.url) == fixture.base + "/mcp"
            result = fixture.client.open(
                "/mcp",
                base_url=fixture.base,
                method=req.method,
                headers=dict(req.headers),
                data=req.content,
            )
            return httpx2.Response(
                result.status_code, content=result.data, headers=dict(result.headers)
            )

        async with (
            httpx2.AsyncClient(
                headers={"Authorization": "Bearer " + token},
                transport=httpx2.MockTransport(dispatch),
                trust_env=False,
            ) as http,
            streamable_http_client(fixture.base + "/mcp", http_client=http) as streams,
            ClientSession(*streams, read_timeout_seconds=5) as session,
        ):
            info = await session.initialize()
            tools = await session.list_tools()
            assert {t.name for t in tools.tools} == {
                "search_mail",
                "search_documents",
                "get_archive_stats",
            }
            for name in ("search_mail", "search_documents"):
                result = await session.call_tool(name, {"query": "dentist"})
                assert not result.is_error and any(
                    json.loads(result.content[0].text).values()
                )
            print(
                "MCP SDK",
                version("mcp"),
                "negotiated",
                info.protocol_version,
                "· mail and document retrieval passed",
            )
    finally:
        fixture.doCleanups()


if __name__ == "__main__":
    asyncio.run(check())
