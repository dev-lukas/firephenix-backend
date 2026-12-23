"""Admin endpoints against the real database, verifying actual row changes."""

import json
import unittest
from unittest.mock import patch

from . import harness
from .harness import (
    IntegrationTestCase,
    seed_time,
    seed_user,
    skip_unless_integration,
)


@skip_unless_integration
class AdminGuardTests(IntegrationTestCase):
    def test_anonymous_request_is_unauthorized(self):
        response = self.client.post("/api/admin/players/1/time", json={})
        self.assertEqual(response.status_code, 401)

    def test_non_admin_session_is_forbidden(self):
        headers = harness.login(self.client, "76561198099999999")
        response = self.client.post(
            "/api/admin/players/1/time", json={}, headers=headers
        )
        self.assertEqual(response.status_code, 403)

    def test_admin_without_csrf_is_rejected(self):
        harness.admin_session(self.client)
        response = self.client.post("/api/admin/players/1/time", json={})
        self.assertEqual(response.status_code, 403)


@skip_unless_integration
class AdminTimeUpdateTests(IntegrationTestCase):
    def test_time_update_writes_rows_and_audit_log(self):
        user_id = seed_user(self.db, discord_id="d-target", name="Target")
        seed_time(self.db, platform="discord", platform_uid="d-target",
                  total_time=1000, daily_time=200, weekly_time=800,
                  monthly_time=900, season_time=500)
        headers = harness.admin_session(self.client)

        response = self.client.post(
            f"/api/admin/players/{user_id}/time",
            json={
                "platform": "discord",
                "total_time": 600,
                "season_time": 300,
                "reason": "integration test correction",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertTrue(body["ok"])

        row = self.fetch_all(
            """
            SELECT total_time, daily_time, weekly_time, monthly_time, season_time
            FROM time WHERE platform = 'discord' AND platform_uid = 'd-target'
            """
        )[0]
        # daily/weekly/monthly must be capped at the new, lower total.
        self.assertEqual(tuple(row), (600, 200, 600, 600, 300))

        audit_rows = self.fetch_all(
            "SELECT admin_steam_id, action, result_status, summary FROM admin_audit_log"
        )
        self.assertEqual(len(audit_rows), 1)
        admin_steam_id, action, result_status, summary = audit_rows[0]
        self.assertEqual(admin_steam_id, harness.ADMIN_STEAM_ID)
        self.assertEqual(action, "ranking_time_update")
        self.assertEqual(result_status, "success")
        self.assertEqual(json.loads(summary)["reason"],
                         "integration test correction")

    def test_time_update_recalculates_level(self):
        user_id = seed_user(self.db, discord_id="d-level", name="Leveler",
                            level=1)
        seed_time(self.db, platform="discord", platform_uid="d-level",
                  total_time=10)
        headers = harness.admin_session(self.client)

        response = self.client.post(
            f"/api/admin/players/{user_id}/time",
            json={
                "platform": "discord",
                "total_time": 700,
                "season_time": 0,
                "reason": "level recalculation test",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200)

        # 700 minutes -> level 3 (600 <= 700 < 1200) per Config.LEVEL_REQUIREMENTS.
        rows = self.fetch_all("SELECT level FROM user WHERE id = %s", (user_id,))
        self.assertEqual(rows[0][0], 3)

    def test_time_update_rejects_season_time_above_total_and_audits_failure(self):
        user_id = seed_user(self.db, discord_id="d-invalid", name="Invalid")
        headers = harness.admin_session(self.client)

        response = self.client.post(
            f"/api/admin/players/{user_id}/time",
            json={
                "platform": "discord",
                "total_time": 100,
                "season_time": 200,
                "reason": "should fail",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 400)

        statuses = [row[0] for row in self.fetch_all(
            "SELECT result_status FROM admin_audit_log")]
        self.assertEqual(statuses, ["failed"])

    def test_time_update_unknown_user_returns_404(self):
        headers = harness.admin_session(self.client)
        response = self.client.post(
            "/api/admin/players/424242/time",
            json={
                "platform": "discord",
                "total_time": 100,
                "season_time": 0,
                "reason": "missing user",
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 404)


@skip_unless_integration
class AdminSpecialAchievementTests(IntegrationTestCase):
    def test_grant_and_revoke_roundtrip(self):
        user_id = seed_user(self.db, discord_id="d-ach", name="Achiever")
        headers = harness.admin_session(self.client)

        grant = self.client.post(
            "/api/admin/special-achievements/grant",
            json={
                "user_id": user_id,
                "platform": "discord",
                "achievement_type": 1,
                "reason": "integration grant",
            },
            headers=headers,
        )
        self.assertEqual(grant.status_code, 200, grant.get_json())

        self.assertEqual(
            self.fetch_all(
                "SELECT platform, platform_id, achievement_type FROM special_achievements"
            ),
            [("discord", "d-ach", 1)],
        )

        revoke = self.client.post(
            "/api/admin/special-achievements/revoke",
            json={
                "user_id": user_id,
                "platform": "discord",
                "achievement_type": 1,
                "reason": "integration revoke",
            },
            headers=headers,
        )
        self.assertEqual(revoke.status_code, 200, revoke.get_json())

        self.assertEqual(
            self.fetch_all("SELECT COUNT(*) FROM special_achievements")[0][0], 0
        )

        audit = self.client.get("/api/admin/audit-log", headers=headers)
        self.assertEqual(audit.status_code, 200)
        actions = [entry["action"] for entry in audit.get_json()["entries"]]
        self.assertIn("special_achievement_grant", actions)
        self.assertIn("special_achievement_revoke", actions)



@skip_unless_integration
class AdminPlayerSearchTests(IntegrationTestCase):
    def search(self, query=""):
        harness.admin_session(self.client)
        response = self.client.get(f"/api/admin/players/search{query}")
        self.assertEqual(response.status_code, 200, response.get_json())
        return [player["name"] for player in response.get_json()["players"]]

    def test_without_query_lists_last_active_players_first(self):
        seed_user(self.db, discord_id="d-old", name="Old")
        seed_user(self.db, teamspeak_id="t-new", name="New")
        seed_user(self.db, discord_id="d-never", name="Never")
        seed_time(self.db, platform="discord", platform_uid="d-old", total_time=5)
        seed_time(self.db, platform="teamspeak", platform_uid="t-new", total_time=7)
        self.db.cursor.execute(
            "UPDATE time SET last_update = '2024-01-01' WHERE platform_uid = 'd-old'"
        )
        self.db.conn.commit()

        self.assertEqual(self.search(), ["New", "Old", "Never"])

    def test_exact_name_first_and_wildcards_are_literal(self):
        seed_user(self.db, discord_id="1a", name="Max")
        seed_user(self.db, discord_id="2a", name="Maximilian")
        seed_user(self.db, discord_id="3a", name="100% Max")

        self.assertEqual(self.search("?q=max"), ["Max", "Maximilian", "100% Max"])
        self.assertEqual(self.search("?q=%25"), ["100% Max"])

    def test_finds_by_user_id_and_filters_excluded(self):
        user_id = seed_user(self.db, discord_id="x", name="Shown")
        seed_user(self.db, discord_id="y", name="Hidden", ranking_disabled=1)

        self.assertEqual(self.search(f"?q=%23{user_id}"), ["Shown"])
        self.assertEqual(self.search("?filter=excluded"), ["Hidden"])


@skip_unless_integration
class AdminExclusionTests(IntegrationTestCase):
    def post(self, user_id, body, role_result):
        headers = harness.admin_session(self.client)
        with patch(
            "app.api.admin.routes.valkey_manager.set_ignore_role",
            side_effect=lambda platform, *_, **__: {"ok": role_result[platform]},
        ) as role:
            response = self.client.post(
                f"/api/admin/players/{user_id}/exclusion", json=body, headers=headers
            )
        return response, role

    def test_exclude_and_include_again(self):
        user_id = seed_user(
            self.db, discord_id="d1", teamspeak_id="t1", name="Target"
        )
        seed_time(self.db, platform="discord", platform_uid="d1", total_time=60 * 60)

        response, _ = self.post(
            user_id,
            {"excluded": True, "reason": "afk"},
            {"discord": False, "teamspeak": True},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertEqual(response.get_json()["failed_platforms"], ["discord"])
        query = """
            SELECT ranking_disabled, ranking_disabled_at IS NULL, ranking_disabled_reason
            FROM user
        """
        self.assertEqual(self.fetch_all(query), [(1, 0, "afk")])

        response, role = self.post(
            user_id,
            {"excluded": False, "reason": "mistake"},
            {"discord": True, "teamspeak": True},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        self.assertFalse(role.call_args.kwargs["add"])
        self.assertEqual(self.fetch_all(query), [(0, 1, None)])
        self.assertGreater(self.fetch_all("SELECT level FROM user")[0][0], 1)

    def test_requires_boolean_and_reason(self):
        user_id = seed_user(self.db, discord_id="d1")
        for body in ({"excluded": "no", "reason": "x"}, {"excluded": True}):
            response, role = self.post(user_id, body, {"discord": True})
            self.assertEqual(response.status_code, 400)
            role.assert_not_called()


@skip_unless_integration
class AdminSkinAndLogTests(IntegrationTestCase):
    def test_granted_skin_is_recorded_and_logged_with_names(self):
        steam_id = "76561198000000077"
        user_id = seed_user(
            self.db, steam_id=steam_id, discord_id="d1", name="Winner"
        )
        other_id = seed_user(self.db, discord_id="d2", name="Other")
        seed_user(self.db, steam_id=harness.ADMIN_STEAM_ID, name="Boss")
        headers = harness.admin_session(self.client)
        with patch(
            "app.api.admin.routes.valkey_manager.gameserver_command",
            return_value=({"ok": True}, 200),
        ):
            for _ in range(2):
                response = self.client.post(
                    "/api/admin/ttt/season-skin",
                    json={
                        "steam_id64": steam_id,
                        "season": 2,
                        "tier": 4,
                        "reason": "event",
                    },
                    headers=headers,
                )
                self.assertEqual(response.status_code, 200, response.get_json())

        detail = self.client.get(f"/api/admin/players/{user_id}").get_json()
        self.assertEqual(detail["season_skins"], [{"season": 2, "tier": 4}])

        log = self.client.get(
            f"/api/admin/audit-log?user_id={user_id}&limit=1"
        ).get_json()
        self.assertTrue(log["has_more"])
        entry = log["entries"][0]
        self.assertEqual(entry["admin_name"], "Boss")
        self.assertEqual(entry["player_name"], "Winner")
        self.assertEqual(entry["player_id"], user_id)

        older = self.client.get(
            f"/api/admin/audit-log?user_id={user_id}&before={entry['id']}"
        ).get_json()
        self.assertEqual(len(older["entries"]), 1)
        self.assertFalse(older["has_more"])
        self.assertEqual(
            self.client.get(f"/api/admin/audit-log?user_id={other_id}").get_json()[
                "entries"
            ],
            [],
        )
