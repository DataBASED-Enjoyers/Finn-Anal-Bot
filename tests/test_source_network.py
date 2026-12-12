"""Defensive checks for local address and redirect boundaries."""
import socket
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request

from finmas.net import NetworkPolicyError, SourceRedirectHandler, connect_public, resolve_public, safe_url


class PublicSourceBoundaryTests(unittest.TestCase):
    def test_direct_connection_uses_the_address_that_was_checked(self):
        address = ("93.184.216.34", 443)
        entry = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)
        connection = Mock()
        with patch("finmas.net.socket.getaddrinfo", return_value=[entry]) as resolve, patch(
            "finmas.net.socket.socket", return_value=connection
        ):
            self.assertIs(connect_public(("disclosure.example", 443), 2), connection)
        resolve.assert_called_once()
        connection.connect.assert_called_once_with(address)
        connection.settimeout.assert_called_once_with(2)

    def test_endpoint_policy_rejects_nonpublic_dns_answers(self):
        entry = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.1", 443))
        with patch("finmas.net.socket.getaddrinfo", return_value=[entry]), self.assertRaises(NetworkPolicyError):
            resolve_public("disclosure.example", 443)
        with self.assertRaises(NetworkPolicyError):
            safe_url("http://localhost./")

    def test_redirects_do_not_send_a_provider_key_to_a_different_origin(self):
        handler = SourceRedirectHandler(False)
        request = Request("https://provider.example/models", headers={"Authorization": "Bearer fixture"})
        with self.assertRaises(NetworkPolicyError):
            handler.redirect_request(request, None, 302, "Found", {}, "https://other.example/info")
        same = handler.redirect_request(request, None, 302, "Found", {}, "https://provider.example/v1/models")
        self.assertEqual(same.get_header("Authorization"), "Bearer fixture")

    def test_public_reader_revalidates_redirects(self):
        handler = SourceRedirectHandler(True)
        req = Request("https://disclosure.example/")
        with self.assertRaises(NetworkPolicyError):
            handler.redirect_request(req, None, 302, "Found", {}, "http://localhost/")
        redirect = handler.redirect_request(req, None, 302, "Found", {}, "https://documents.example/filing")
        self.assertEqual(redirect.full_url, "https://documents.example/filing")
