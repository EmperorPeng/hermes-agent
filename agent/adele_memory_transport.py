"""Bind catalog memory clients to their reviewed HTTP origin."""

from threading import Lock

from agent.adele_model_network import pin_loopback_transport
from agent.adele_model_policy import ModelRouteDenied, model_http_boundary

_bind_lock = Lock()


def bind_memory_http(client, base_url) -> bool:
    import httpcore
    import httpx

    if not isinstance(client, httpx.Client) or not base_url:
        return False
    try:
        url = httpx.URL(str(base_url))
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
            return False
        origin = (url.scheme, url.host, url.port)
        with _bind_lock:
            previous = getattr(client, "_adele_memory_origin", None)
            if previous is not None:
                return previous == origin
            transport = client._transport_for_url(url)
            if type(getattr(transport, "_pool", None)) is not httpcore.ConnectionPool:
                return False  # A proxy or custom transport might send the content elsewhere.
            boundary = model_http_boundary(str(url))
            if boundary and boundary.loopback:
                pin_loopback_transport(transport, async_mode=False)

            def guard(request):
                actual = request.url
                if ((actual.scheme, actual.host, actual.port) != origin or actual.userinfo
                        or client._transport_for_url(actual) is not transport):
                    raise ModelRouteDenied("The memory provider attempted to leave its reviewed HTTP origin.")
                if boundary and boundary.loopback:
                    boundary.require_request(request)
                elif (request.headers.get_list("host") != [url.netloc.decode("ascii")]
                      or request.extensions.get("sni_hostname") not in (None, url.host)):
                    raise ModelRouteDenied("The memory provider supplied a conflicting HTTP or TLS destination.")

            client.event_hooks["request"].append(guard)
            client._adele_memory_origin = origin
            return True
    except (ValueError, httpx.InvalidURL, AttributeError, ModelRouteDenied):
        return False
