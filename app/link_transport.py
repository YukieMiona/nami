"""Direct HTTP transport with a validated IP pinned below TLS/HTTP routing.

The URL stays unchanged: httpcore therefore uses the original hostname for TLS
SNI/certificate verification, and httpx supplies its original Host header. Only
the TCP destination is replaced. No proxy/environment configuration is read.
"""
from __future__ import annotations

import asyncio
import ssl

import anyio
import certifi
import httpcore
import httpx


class _CancellationSafeStream(httpcore.AsyncNetworkStream):
    """Own a raw socket until TLS hands it to httpcore's HTTP connection.

    AnyIOStream closes ordinary TLS errors, but its Exception handler excludes
    asyncio cancellation. The pool has no HTTP connection to close at that point.
    """
    def __init__(self, stream):
        self.stream = stream

    async def read(self, max_bytes, timeout=None):
        return await self.stream.read(max_bytes, timeout=timeout)

    async def write(self, buffer, timeout=None):
        await self.stream.write(buffer, timeout=timeout)

    async def aclose(self):
        await self.stream.aclose()

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        try:
            stream = await self.stream.start_tls(
                ssl_context, server_hostname=server_hostname, timeout=timeout,
            )
        except asyncio.CancelledError:
            with anyio.CancelScope(shield=True):
                await self.stream.aclose()
            raise
        return _CancellationSafeStream(stream)

    def get_extra_info(self, info):
        return self.stream.get_extra_info(info)


class PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Allow exactly one validated origin; never resolve its hostname again."""

    def __init__(self, host: str, port: int, ip: str, backend=None):
        self.host, self.port, self.ip = host, port, ip
        self.backend = backend if backend is not None else httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None,
                          socket_options=None):
        if host != self.host or port != self.port:
            raise httpcore.ConnectError("Unvalidated link origin")
        stream = await self.backend.connect_tcp(
            self.ip, port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )
        return _CancellationSafeStream(stream)

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("Unix sockets are forbidden for link fetches")

    async def sleep(self, seconds):
        await self.backend.sleep(seconds)


class _ResponseStream(httpx.AsyncByteStream):
    def __init__(self, stream):
        self.stream = stream

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        await self.stream.aclose()


class PinnedTransport(httpx.AsyncBaseTransport):
    """One origin per short-lived pool; explicit verified TLS and zero retries."""

    def __init__(self, host: str, port: int, ip: str, *, backend=None):
        self.host, self.port = host, port
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(cafile=certifi.where()),
            max_connections=1, max_keepalive_connections=0,
            http1=True, http2=False, retries=0,
            network_backend=PinnedNetworkBackend(host, port, ip, backend),
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if request.url.raw_host.decode("ascii") != self.host or port != self.port:
            raise httpcore.ConnectError("Unvalidated link request")
        extensions = dict(request.extensions)
        # Never permit a request extension to override the verified origin's SNI.
        extensions.pop("sni_hostname", None)
        response = await self._pool.handle_async_request(httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme, host=request.url.raw_host,
                port=request.url.port, target=request.url.raw_path,
            ),
            headers=request.headers.raw, content=request.stream,
            extensions=extensions,
        ))
        return httpx.Response(
            status_code=response.status, headers=response.headers,
            stream=_ResponseStream(response.stream), extensions=response.extensions,
        )

    async def aclose(self):
        await self._pool.aclose()
