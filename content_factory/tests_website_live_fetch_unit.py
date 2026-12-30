"""Reading a founder's own page: only over HTTPS, only at a public address, only on their domain."""
from contextlib import ExitStack
from unittest.mock import MagicMock, Mock, patch

from django.test import SimpleTestCase

from . import website_live_fetch as live
from .website_contract import WebsiteAuthorityError


def dns(address="93.184.216.34"):
    return [(2, 1, 6, "", (address, 443))]


class OnePageTests(SimpleTestCase):
    def test_private_and_foreign_origins_are_rejected_before_connection(self):
        for url, answer in (("https://other.test/articles", dns()), ("https://example.test/articles", dns("127.0.0.1"))):
            with self.subTest(url=url), patch.object(live.socket, "getaddrinfo", return_value=answer), \
                    patch.object(live, "PinnedHTTPSConnection") as client:
                with self.assertRaises(WebsiteAuthorityError):
                    live.fetch_live_route(url, "example.test")
                client.assert_not_called()

    def test_an_answer_is_bounded_and_closed_and_a_redirect_without_a_target_is_refused(self):
        for status, content in ((302, b"redirect"), (200, b"a" * (live.MAX_BYTES + 1))):
            response = MagicMock(status=status)
            response.getheader.return_value = None
            response.read.return_value = content
            client = MagicMock()
            client.getresponse.return_value = response
            with self.subTest(status=status), patch.object(live.socket, "getaddrinfo", return_value=dns()) as asked, \
                    patch.object(live, "PinnedHTTPSConnection", return_value=client) as constructor:
                with self.assertRaises(WebsiteAuthorityError):
                    live.fetch_live_route("https://example.test/articles", "example.test")
                asked.assert_called_once()
                constructor.assert_called_once_with("example.test", "93.184.216.34")
                client.close.assert_called_once()
                response.close.assert_called_once()
                if status == 200:
                    response.read.assert_called_once_with(live.MAX_BYTES + 1)

    def test_pin_keeps_tls_host_and_does_not_resolve_the_domain_again(self):
        raw, tls = MagicMock(), MagicMock()
        with patch.object(live.socket, "create_connection", return_value=raw) as connect, \
                patch.object(live.ssl, "create_default_context") as context:
            context.return_value.wrap_socket.return_value = tls
            client = live.PinnedHTTPSConnection("example.test", "93.184.216.34")
            client.connect()
            connect.assert_called_once_with(("93.184.216.34", 443), timeout=3)
            context.return_value.wrap_socket.assert_called_once_with(raw, server_hostname="example.test")
            tls.settimeout.assert_called_once_with(15)
            client.close()


class RedirectTests(SimpleTestCase):
    def fetch(self, statuses):
        clients = []

        def connect(host, address):
            status, location = statuses[len(clients)]
            response = Mock(status=status)
            response.getheader.side_effect = lambda key: location if key == "Location" else None
            response.getheaders.return_value = [("Content-Type", "text/html")]
            response.read.return_value = b"fixture"
            client = Mock()
            client.getresponse.return_value = response
            clients.append((host, address, client))
            return client

        stack = ExitStack()
        asked = stack.enter_context(patch.object(live.socket, "getaddrinfo", return_value=dns("8.8.8.8")))
        stack.enter_context(patch.object(live, "PinnedHTTPSConnection", side_effect=connect))
        return stack, clients, asked

    def test_apex_www_and_trailing_slash_redirects_repin_every_hop(self):
        stack, clients, asked = self.fetch([(301, "https://www.fixture.test/articles"), (308, "/articles/"), (200, None)])
        with stack:
            body, headers = live.fetch_live_route("https://fixture.test/articles", "fixture.test")
        self.assertEqual(body, b"fixture")
        self.assertEqual(headers, {"content-type": "text/html"})
        self.assertEqual([host for host, _, _ in clients], ["fixture.test", "www.fixture.test", "www.fixture.test"])
        self.assertEqual(asked.call_count, 3)
        self.assertTrue(all(client.close.called for _, _, client in clients))

    def test_http_origin_is_upgraded_to_pinned_https(self):
        stack, clients, asked = self.fetch([(200, None)])
        with stack:
            live.fetch_live_route("http://fixture.test/articles", "fixture.test")
        self.assertEqual(clients[0][:2], ("fixture.test", "8.8.8.8"))
        self.assertEqual(asked.call_args.args[1], 443)

    def test_offsite_path_changes_and_https_downgrade_are_refused(self):
        for location in ("https://offsite.test/articles", "https://fixture.test/elsewhere", "http://fixture.test/articles"):
            stack, clients, _ = self.fetch([(302, location)])
            with self.subTest(location=location), stack, self.assertRaises(WebsiteAuthorityError) as raised:
                live.fetch_live_route("https://fixture.test/articles", "fixture.test")
            self.assertEqual(raised.exception.code, "deployment_origin_invalid")
            self.assertEqual(len(clients), 1)

    def test_public_redirect_to_private_address_is_refused_before_connect(self):
        stack, clients, asked = self.fetch([(302, "https://www.fixture.test/articles")])
        asked.side_effect = [dns("8.8.8.8"), dns("127.0.0.1")]
        with stack, self.assertRaises(WebsiteAuthorityError) as raised:
            live.fetch_live_route("https://fixture.test/articles", "fixture.test")
        self.assertEqual(raised.exception.code, "deployment_origin_invalid")
        self.assertEqual(len(clients), 1)

    def test_404_and_5xx_are_not_there_yet_unless_a_404_was_expected(self):
        for status in (404, 503):
            stack, _, _ = self.fetch([(status, None)])
            with self.subTest(status=status), stack, self.assertRaises(WebsiteAuthorityError) as raised:
                live.fetch_live_route("https://fixture.test/articles", "fixture.test")
            self.assertEqual(raised.exception.code, "live_route_unavailable")
        stack, _, _ = self.fetch([(404, None)])
        with stack:
            live.fetch_live_route("https://fixture.test/articles/missing", "fixture.test", expected_status=404)
