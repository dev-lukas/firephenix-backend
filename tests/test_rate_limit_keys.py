import unittest

from flask import Flask, session

from app.utils.security import client_rate_key, steam_rate_key


class RateLimitKeyTests(unittest.TestCase):
    def setUp(self):
        self.app = Flask(__name__)
        self.app.secret_key = "test"

    def key_for(self, remote_addr):
        with self.app.test_request_context(environ_base={"REMOTE_ADDR": remote_addr}):
            return client_rate_key()

    def test_ipv4_keys_on_the_address(self):
        self.assertEqual(self.key_for("203.0.113.7"), "203.0.113.7")
        self.assertNotEqual(self.key_for("203.0.113.7"), self.key_for("203.0.113.8"))

    def test_ipv6_addresses_in_one_64_share_a_key(self):
        first = self.key_for("2001:db8:1:2::1")
        second = self.key_for("2001:db8:1:2:ffff:ffff:ffff:ffff")
        self.assertEqual(first, "2001:db8:1:2::/64")
        self.assertEqual(first, second)

    def test_ipv6_addresses_in_different_64s_differ(self):
        self.assertNotEqual(self.key_for("2001:db8:1:2::1"), self.key_for("2001:db8:1:3::1"))

    def test_ipv4_mapped_ipv6_keys_on_the_ipv4_address(self):
        self.assertEqual(self.key_for("::ffff:203.0.113.7"), "203.0.113.7")

    def test_unparseable_address_is_used_verbatim(self):
        self.assertEqual(self.key_for("not-an-ip"), "not-an-ip")

    def test_steam_key_follows_the_account_not_the_address(self):
        with self.app.test_request_context(environ_base={"REMOTE_ADDR": "203.0.113.7"}):
            session["steam_id"] = "76561198012345678"
            first = steam_rate_key()
        with self.app.test_request_context(environ_base={"REMOTE_ADDR": "2001:db8::1"}):
            session["steam_id"] = "76561198012345678"
            second = steam_rate_key()
        self.assertEqual(first, "steam:76561198012345678")
        self.assertEqual(first, second)

    def test_steam_key_falls_back_to_the_client_without_a_session(self):
        with self.app.test_request_context(environ_base={"REMOTE_ADDR": "2001:db8:1:2::1"}):
            self.assertEqual(steam_rate_key(), "2001:db8:1:2::/64")


if __name__ == "__main__":
    unittest.main()
