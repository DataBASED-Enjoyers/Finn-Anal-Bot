"""Network diagnostics shared by the doctor and the research runtime."""
import http.client
import ipaddress
import socket
import ssl
import urllib.error
import urllib.request
from urllib.parse import urlsplit


class NetworkPolicyError(ValueError):
    pass


def public_address(address):
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global and not address.is_multicast and not address.is_reserved


def safe_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise NetworkPolicyError("Expected a public HTTP(S) URL")
    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        raise NetworkPolicyError("Expected a public HTTP(S) URL without credentials")
    _ = parsed.port
    host = parsed.hostname.casefold().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
        raise NetworkPolicyError("Local addresses are not public research sources")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return value
    if not public_address(address):
        raise NetworkPolicyError("Local addresses are not public research sources")
    return value


def resolve_public(host, port):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    if not addresses or any(not public_address(ipaddress.ip_address(sockaddr[0]))
                            for _, _, _, _, sockaddr in addresses):
        raise NetworkPolicyError("A research source resolves to a non-public address")
    return addresses


def connect_public(address, timeout=socket._GLOBAL_DEFAULT_TIMEOUT, source_address=None):
    # Connect to the checked IP itself. The HTTP hostname and TLS SNI stay intact.
    last_error = None
    for family, kind, protocol, _, target in resolve_public(*address):
        conn = socket.socket(family, kind, protocol)
        try:
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                conn.settimeout(timeout)
            if source_address:
                conn.bind(source_address)
            conn.connect(target)
            return conn
        except OSError as error:
            conn.close()
            last_error = error
    raise last_error


def public_connection(factory):
    def connect(*args, **kwargs):
        connection = factory(*args, **kwargs)
        connection._create_connection = connect_public
        return connection
    return connect


class PublicHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, request):
        proxied = request.has_proxy()
        if proxied:
            target = urlsplit(request.full_url)
            resolve_public(target.hostname, target.port or 80)
        factory = http.client.HTTPConnection
        return self.do_open(factory if proxied else public_connection(factory), request)


class PublicHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, request):
        proxied = bool(getattr(request, "_tunnel_host", None))
        if proxied:
            target = urlsplit(request.full_url)
            resolve_public(target.hostname, target.port or 443)
        factory = http.client.HTTPSConnection
        return self.do_open(factory if proxied else public_connection(factory), request, context=self._context)


class SourceRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, public_source):
        self.public_source = public_source

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.public_source:
            safe_url(newurl)
        if req.has_header("Authorization"):
            before, after = urlsplit(req.full_url), urlsplit(newurl)
            if (before.scheme, before.netloc.casefold()) != (after.scheme, after.netloc.casefold()):
                raise NetworkPolicyError("A credentialed request cannot redirect to another origin")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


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


def open_url(request, timeout, context, network=None, no_proxy=False, *, public_source=False):
    """Disable only application proxy settings; this cannot bypass a VPN tunnel."""
    network = network or {}
    if no_proxy or not network.get("use_env_proxy", True):
        proxies = {}
    elif network.get("proxy_url"):
        proxies = {"http": network["proxy_url"], "https": network["proxy_url"]}
    else:
        proxies = None
    handlers = [urllib.request.ProxyHandler(proxies), SourceRedirectHandler(public_source)]
    if public_source:
        safe_url(request.full_url)
        handlers.extend([PublicHTTPHandler(), PublicHTTPSHandler(context=context)])
    else:
        handlers.append(urllib.request.HTTPSHandler(context=context))
    opener = urllib.request.build_opener(*handlers)
    return opener.open(request, timeout=timeout)
