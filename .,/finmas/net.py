"""Network diagnostics shared by the doctor and the research runtime."""
import http.client
import socket
import ssl
import urllib.error
import urllib.request


def classify_network_error(error):
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLCertVerificationError):
        return "tls_certificate_error"
    if isinstance(reason, ssl.SSLError):
        return "tls_error"
    if isinstance(reason, socket.gaierror):
        return "dns_error"
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(reason, (ConnectionResetError, http.client.RemoteDisconnected)):
        return "connection_reset"
    if isinstance(reason, ConnectionRefusedError):
        return "connection_refused"
    return "network_error"


def open_url(request, timeout, context, network=None, no_proxy=False):
    """Disable only application proxy settings; this cannot bypass a VPN tunnel."""
    network = network or {}
    if no_proxy or not network.get("use_env_proxy", True):
        proxies = {}
    elif network.get("proxy_url"):
        proxies = {"http": network["proxy_url"], "https": network["proxy_url"]}
    else:
        return urllib.request.urlopen(request, timeout=timeout, context=context)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler(proxies), urllib.request.HTTPSHandler(context=context),
    )
    return opener.open(request, timeout=timeout)
