"""Community statistics and hall of fame against real MariaDB."""

import unittest
from datetime import datetime, timedelta

from .harness import (
    IntegrationTestCase,
    seed_special_achievement,
    seed_time,
    seed_user,
    skip_unless_integration,
)


@skip_unless_integration
class CommunityApiTests(IntegrationTestCase):
    def execute(self, query, rows):
        self.db.cursor.executemany(query, rows)
        self.db.conn.commit()

    def seed_usage(self, rows):
        self.execute(
            "INSERT INTO usage_stats (timestamp, user_count, platform) VALUES (%s, %s, %s)",
            rows,
        )

    def seed_heatmap(self, rows):
        self.execute(
            """INSERT INTO activity_heatmap
                (platform_uid, platform, day_of_week, time_category, activity_minutes)
            VALUES (%s, %s, %s, %s, %s)""",
            rows,
        )

    def seed_ttt(self, rows):
        self.execute(
            """INSERT INTO ttt_player_stats
                (steam_id, rounds_played, rounds_won, traitor_wins, kills, deaths)
            VALUES (%s, %s, %s, %s, %s, %s)""",
            rows,
        )

    def test_empty_database(self):
        response = self.client.get("/api/ranking/community")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["days"], [])
        self.assertEqual(body["season_players"], 0)
        self.assertEqual(body["ttt"]["rounds_played"], 0)
        self.assertEqual(body["heatmap"]["0"]["night"], 0)

    def test_usage_is_summed_over_platforms(self):
        yesterday = datetime.now().replace(minute=0, second=0, microsecond=0) - timedelta(days=1)
        evening = yesterday.replace(hour=20)
        self.seed_usage([
            (evening, 3, "discord"),
            (evening, 4, "teamspeak"),
            (evening.replace(hour=21), 2, "discord"),
            (evening - timedelta(days=800), 50, "discord"),
        ])
        body = self.client.get("/api/ranking/community").get_json()
        self.assertEqual(body["days"], [{"date": evening.date().isoformat(), "hours": 9}])
        self.assertEqual(body["typical_day"], {"20": 7.0, "21": 2.0})

    def test_heatmap_and_active_players_hide_disabled(self):
        seed_user(self.db, discord_id="1", teamspeak_id="t1", name="Alpha")
        seed_user(self.db, discord_id="2", name="Ghost", ranking_disabled=1)
        seed_time(self.db, platform="discord", platform_uid="1", season_time=5, monthly_time=5)
        seed_time(self.db, platform="teamspeak", platform_uid="t1", season_time=5, monthly_time=5)
        seed_time(self.db, platform="discord", platform_uid="2", season_time=5)
        self.seed_heatmap([
            ("1", "discord", 6, "night", 30),
            ("t1", "teamspeak", 6, "night", 12),
            ("2", "discord", 6, "night", 1000),
        ])
        body = self.client.get("/api/ranking/community").get_json()
        self.assertEqual(body["heatmap"]["6"]["night"], 42)
        self.assertEqual(body["season_players"], 1)
        self.assertEqual(sum(row["count"] for row in body["new_players"]), 1)

        hall = self.client.get("/api/ranking/hall-of-fame").get_json()
        self.assertEqual([(p["name"], int(p["value"])) for p in hall["night_owl"]], [("Alpha", 42)])
        self.assertEqual([p["name"] for p in hall["most_active_month"]], ["Alpha"])
        self.assertEqual(hall["early_bird"], [])

    def test_records_combine_both_platforms_of_a_player(self):
        both = seed_user(self.db, discord_id="1", teamspeak_id="t1", name="Both")
        # The same id on the other platform is somebody else
        other = seed_user(self.db, discord_id="t1", name="Other")
        seed_user(self.db, discord_id="3", name="Ghost", ranking_disabled=1)
        today = datetime.now()
        self.execute(
            """INSERT INTO login_streak
                (platform_uid, platform, current_streak, longest_streak, logins, last_login)
            VALUES (%s, %s, %s, %s, %s, %s)""",
            [
                ("1", "discord", 3, 8, 20, today),
                ("t1", "teamspeak", 5, 6, 15, today),
                ("t1", "discord", 4, 7, 30, today),
                ("3", "discord", 99, 99, 999, today),
            ],
        )
        seed_time(self.db, platform="discord", platform_uid="1", total_time=360)
        seed_time(self.db, platform="teamspeak", platform_uid="t1", total_time=300)
        self.seed_heatmap([
            ("1", "discord", 0, "night", 5), ("1", "discord", 1, "night", 5),
            ("t1", "teamspeak", 1, "night", 5), ("t1", "teamspeak", 2, "night", 5),
        ])

        hall = self.client.get("/api/ranking/hall-of-fame").get_json()

        def values(record):
            return [(player["id"], int(player["value"])) for player in hall[record]]

        self.assertEqual(values("longest_streak"), [(both, 8), (other, 7)])
        self.assertEqual(values("current_streak"), [(both, 5), (other, 4)])
        self.assertEqual(values("most_logins"), [(both, 35), (other, 30)])
        self.assertEqual(values("most_active_times"), [(both, 3)])
        # Two for the streak, two for the logins; Both also has 11 hours and 3 active days
        self.assertEqual(values("most_achievements"), [(both, 7), (other, 4)])

    def test_ttt_records(self):
        seed_user(self.db, steam_id=11, name="Regular")
        seed_user(self.db, steam_id=12, name="Lucky")
        self.seed_ttt([(11, 200, 90, 30, 300, 200), (12, 1, 1, 0, 5, 0), (99, 10, 1, 1, 1, 1)])

        hall = self.client.get("/api/ranking/hall-of-fame").get_json()
        self.assertEqual([p["name"] for p in hall["ttt_kills"]], ["Regular"])
        self.assertEqual([(p["name"], p["value"]) for p in hall["ttt_kd"]], [("Regular", 1.5)])
        self.assertEqual([p["name"] for p in hall["ttt_traitor_wins"]], ["Regular"])

        ttt = self.client.get("/api/ranking/community").get_json()["ttt"]
        self.assertEqual((ttt["players"], ttt["kills"]), (3, 306))

    def test_season_champions_are_grouped_by_season(self):
        both = seed_user(self.db, discord_id="1", teamspeak_id="t1", name="Both")
        seed_user(self.db, discord_id="2", name="Diamond")
        for platform, platform_id, marker in (
            ("discord", "1", 1006), ("teamspeak", "t1", 1006),
            ("discord", "1", 1016), ("discord", "2", 1005),
        ):
            seed_special_achievement(
                self.db, platform=platform, platform_id=platform_id, achievement_type=marker)
        champions = self.client.get("/api/ranking/hall-of-fame").get_json()["season_champions"]
        player = {"id": both, "name": "Both", "level": 1}
        self.assertEqual(champions, [
            {"season": 2, "players": [player]},
            {"season": 1, "players": [player]},
        ])


if __name__ == "__main__":
    unittest.main()
