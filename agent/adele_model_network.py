"""Bind approved model HTTP transports to direct connections."""

from __future__ import annotations

import ipaddress
from typing import Any

from agent.adele_model_policy import ModelRouteDenied


def _loopback_addresses(host: str) -> tuple[str, ...]:
    if host.lower() == "localhost":
        # Avoid DNS and hosts-file overrides. The HTTP origin keeps the original
        # hostname for the Host header and TLS certificate verification.
        return ("127.0.0.1", "::1")
    if "%" not in host:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            if address.is_loopback:
                return (str(address),)
    raise ModelRouteDenied("Adèle blocked a non-loopback connection for a local model")


class _LoopbackNetworkBackend:
    def __init__(self, backend: Any):
        self._backend = backend

    def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
        from httpcore import ConnectError, ConnectTimeout

        error = None
        for address in _loopback_addresses(host):
            try:
                return self._backend.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except (ConnectError, ConnectTimeout) as exc:
                error = exc
        raise error

    def connect_unix_socket(self, *args, **kwargs):
        raise ModelRouteDenied("Adèle blocked a non-TCP transport for a local model")

    def sleep(self, seconds):
        self._backend.sleep(seconds)


class _LoopbackAsyncNetworkBackend:
    def __init__(self, backend: Any):
        self._backend = backend

    async def connect_tcp(self, host: str, port: int, timeout=None, local_address=None, socket_options=None):
        from httpcore import ConnectError, ConnectTimeout

        error = None
        for address in _loopback_addresses(host):
            try:
                return await self._backend.connect_tcp(
                    address, port, timeout=timeout, local_address=local_address, socket_options=socket_options)
            except (ConnectError, ConnectTimeout) as exc:
                error = exc
        raise error

    async def connect_unix_socket(self, *args, **kwargs):
        raise ModelRouteDenied("Adèle blocked a non-TCP transport for a local model")

    async def sleep(self, seconds):
        await self._backend.sleep(seconds)


def pin_loopback_transport(transport: Any, *, async_mode: bool) -> None:
    """Keep the pool and socket-cancellation interfaces of the HTTPX transport."""
    pool = getattr(transport, "_pool", None)
    backend = getattr(pool, "_network_backend", None)
    if backend is None:
        raise ModelRouteDenied("Adèle cannot constrain the SDK's local model transport")
    wrapper = _LoopbackAsyncNetworkBackend if async_mode else _LoopbackNetworkBackend
    pool._network_backend = wrapper(backend)
