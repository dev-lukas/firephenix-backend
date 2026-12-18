"""Rate limits with the real limiter switched on (it is off in other suites)."""

import json

from . import harness
from .harness import IntegrationTestCase, skip_unless_integration

TARGET = "ts-target-uid"


@skip_unless_integration
class RateLimitTests(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        from app.utils.security import limiter
        from app.utils.valkey_manager import ValkeyManager

        self.limiter = limiter
        self.valkey = ValkeyManager().valkey
        self.valkey.set("teamspeak:online_users", json.dumps([TARGET, "ts-other-uid"]), ex=60)
        limiter.enabled = True
        limiter.reset()

    def tearDown(self):
        self.limiter.reset()
        self.limiter.enabled = False
        self.valkey.delete("teamspeak:online_users")
        super().tearDown()

    def initiate(self, steam_id, remote_addr, platform_id=TARGET):
        client = self.app.test_client()
        headers = harness.login(client, steam_id)
        return client.post(
            "/api/user/profile/verification/initiate",
            json={"platform": "teamspeak", "platform_id": platform_id},
            headers=headers,
            environ_base={"REMOTE_ADDR": remote_addr},
        )

    def test_target_account_is_capped_across_callers_and_addresses(self):
        statuses = [
            self.initiate(f"7656119800000010{n}", f"198.51.100.{n}").status_code
            for n in range(1, 4)
        ]
        self.assertEqual(statuses, [200, 200, 429])

    def test_rejected_requests_do_not_use_up_the_target_cap(self):
        self.valkey.set("teamspeak:online_users", json.dumps(["ts-other-uid"]), ex=60)
        for n in range(1, 4):
            response = self.initiate(f"7656119800000020{n}", f"198.51.100.{n}")
            self.assertEqual(response.status_code, 400)
        self.valkey.set("teamspeak:online_users", json.dumps([TARGET]), ex=60)
        self.assertEqual(self.initiate("76561198000000204", "198.51.100.4").status_code, 200)

    def test_one_account_is_capped_across_addresses(self):
        statuses = [
            self.initiate("76561198000000301", f"198.51.100.{n}", f"ts-uid-{n}").status_code
            for n in range(1, 5)
        ]
        # ids 1-3 are not online (400) but still count against the account
        self.assertEqual(statuses[-1], 429)

    def test_one_ipv6_64_is_capped_across_accounts(self):
        statuses = [
            self.initiate(f"7656119800000040{n}", f"2001:db8:1:2::{n}", f"ts-uid-{n}").status_code
            for n in range(1, 5)
        ]
        self.assertEqual(statuses[-1], 429)

    def test_online_list_requires_login(self):
        client = self.app.test_client()
        self.assertEqual(client.get("/api/user/online?platform=teamspeak").status_code, 401)
        harness.login(client, "76561198000000501")
        self.assertEqual(client.get("/api/user/online?platform=teamspeak").status_code, 200)
