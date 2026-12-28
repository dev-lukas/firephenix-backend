"""Community game server: sync with the VM, votes, whitelist and admin controls."""

import json
import threading
import unittest
from datetime import timedelta
from unittest.mock import patch

from . import harness
from .harness import IntegrationTestCase, seed_user, skip_unless_integration

TOKEN = "agent-token"
CATALOG = {
    "groups": {"minecraft": {"display_name": "Minecraft", "description": "Bauen"}},
    "games": [
        {"id": "mc-cobblemon", "display_name": "Cobblemon", "group": "minecraft", "players": 20, "access": "whitelist"},
        {"id": "mc-vanilla", "display_name": "Vanilla", "group": "minecraft", "players": 20, "access": "whitelist"},
        {"id": "terraria", "display_name": "Terraria", "players": 16, "access": "password", "cover": None},
    ],
}
URL = "/api/gameservers/community"
MINECRAFT = "/api/user/profile/minecraft"
UUIDS = {name: f"00000000-0000-4000-8000-00000000000{i}" for i, name in enumerate(("Anna", "Bert", "Cleo"))}


def fake_account(name):
    return {"uuid": UUIDS[name], "name": name} if name in UUIDS else None


class CommunityServerCase(IntegrationTestCase):
    def setUp(self):
        super().setUp()
        from app.config import Config
        from app.utils import community_server

        self.server = community_server
        self.now = community_server.utc_now()
        for patcher in (
            patch.object(Config, "GAMESERVER_AGENT_TOKEN", TOKEN),
            patch("app.utils.community_server.utc_now", side_effect=lambda: self.now),
            patch("app.api.user.profile.minecraft.routes.find_account", side_effect=fake_account),
            patch("app.api.user.profile.minecraft.routes.fetch_skin", return_value="data:image/png;base64,AA"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def pass_time(self, **kwargs):
        self.now += timedelta(**kwargs)

    def sync(self, active="mc-vanilla", players=0, running=True, token=TOKEN, with_catalog=True, **extra):
        report = {"catalog": CATALOG, "active": active, "players": players, "running": running, **extra}
        if not with_catalog:
            del report["catalog"]
        return self.client.post(
            "/api/gameservers/agent/sync",
            json=report,
            headers={"Authorization": f"Bearer {token}"},
        )

    def wake(self, game="mc-vanilla", hours_ago=2, chosen_days_ago=31):
        """The server is on, by default with a game old enough for a new vote."""
        from app.utils.database import DatabaseManager
        db = DatabaseManager()
        state = self.server.lock_state(db)
        self.server.wake_up(db, state, game, self.now - timedelta(hours=hours_ago))
        db.cursor.execute(
            "UPDATE gameserver_state SET chosen_at = %s", (self.now - timedelta(days=chosen_days_ago),)
        )
        db.conn.commit()
        db.close()

    def power(self, token=TOKEN):
        return self.client.get("/api/gameservers/agent/power", headers={"Authorization": f"Bearer {token}"})

    def is_on(self):
        return self.power().get_json()["on"]

    def member(self, number, linked=True, level=6):
        steam_id = str(76561198100000000 + number)
        seed_user(self.db, steam_id=steam_id, discord_id=f"d{number}" if linked else None, name=f"User {number}",
                  level=level)
        client = self.app.test_client()
        return client, harness.login(client, steam_id)

    def status(self, client=None):
        response = (client or self.client).get(URL)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def vote(self, who, *options, vote_id=None):
        client, headers = who
        vote_id = vote_id or self.status()["vote"]["id"]
        return client.put(f"{URL}/vote", json={"vote_id": vote_id, "options": list(options)}, headers=headers)

    def ask(self, who, method="put"):
        client, headers = who
        return getattr(client, method)(f"{URL}/request", headers=headers)

    def start_vote(self, count=4):
        members = [self.member(number) for number in range(count)]
        for who in members:
            self.assertEqual(self.ask(who).status_code, 200)
        self.assertIsNotNone(self.status()["vote"])
        return members


@skip_unless_integration
class SyncTests(CommunityServerCase):
    def test_locked_state_does_not_hold_up_other_connections(self):
        from app.utils.database import DatabaseManager
        holder = DatabaseManager()
        self.addCleanup(holder.close)
        self.server.lock_state(holder)
        other = threading.Thread(target=lambda: DatabaseManager().close())
        other.start()
        other.join(timeout=5)
        waited = other.is_alive()
        holder.conn.rollback()
        other.join()
        self.assertFalse(waited)

    def test_missing_state_is_created_again(self):
        from app.utils.database import DatabaseManager
        self.db.cursor.execute("DELETE FROM gameserver_state")
        self.db.conn.commit()
        DatabaseManager().close()
        self.assertEqual(self.status()["server"]["status"], "sleeping")

    def test_nothing_reported_yet(self):
        body = self.status()
        self.assertEqual(body["server"]["status"], "sleeping")
        self.assertIsNone(body["server"]["game"])
        self.assertEqual(body["options"], [])
        self.assertFalse(self.is_on())
        self.assertIsNone(body["vote"])

    def test_address_has_a_port_only_where_players_need_it(self):
        self.wake()
        self.sync()
        self.assertEqual(self.status()["server"]["address"], "play.firephenix.de")
        palworld = {"id": "palworld", "display_name": "Palworld", "players": 16, "access": "password", "port": 8211}
        self.wake("palworld")
        self.sync(active="palworld", catalog={"groups": {}, "games": [palworld]})
        self.assertEqual(self.status()["server"]["address"], "play.firephenix.de:8211")

    def test_token_is_required(self):
        from app.config import Config
        self.assertEqual(self.sync(token="wrong").status_code, 401)
        self.assertEqual(self.sync(token="").status_code, 401)
        self.assertEqual(self.sync(token="ü").status_code, 401)
        self.assertEqual(self.power(token="wrong").status_code, 401)
        with patch.object(Config, "GAMESERVER_AGENT_TOKEN", None):
            self.assertEqual(self.power(token="None").status_code, 503)
            self.assertEqual(self.sync(token="None").status_code, 503)
            self.assertEqual(self.sync(token="").status_code, 503)

    def test_broken_reports_are_refused(self):
        for catalog in (None, [], {}, {"games": []}, {"games": [{"id": "x"}]}, {"games": ["x"]}):
            with self.subTest(catalog=catalog):
                self.assertEqual(self.sync(catalog=catalog).status_code, 400)
        self.assertEqual(self.status()["options"], [])

    def test_report_is_shown_and_running_game_is_kept(self):
        self.wake()
        self.assertEqual(self.sync(players=3).get_json(), {
            "game": "mc-vanilla", "new_world": None, "whitelist": [], "codes": [], "settings": {}, "restart_for": None,
        })
        body = self.status()
        self.assertEqual(body["server"]["status"], "online")
        self.assertEqual(body["server"]["game"]["display_name"], "Vanilla")
        self.assertEqual(body["server"]["players"], 3)
        self.assertEqual([option["id"] for option in body["options"]], ["minecraft", "terraria"])

    def test_game_stopped_on_the_vm_is_offline(self):
        self.wake()
        self.sync()
        self.sync(active=None, running=False)
        self.assertEqual(self.status()["server"]["status"], "offline")

    def test_silent_vm_counts_as_offline(self):
        self.wake()
        self.sync(players=3)
        self.pass_time(minutes=3)
        server = self.status()["server"]
        self.assertEqual((server["status"], server["players"]), ("offline", 0))

    def test_password_only_for_members(self):
        self.sync(active="terraria", password="geheim")
        self.assertNotIn("geheim", self.client.get(URL).get_data(as_text=True))
        self.assertNotIn("geheim", self.member(1, linked=False)[0].get(URL).get_data(as_text=True))
        self.assertEqual(self.status(self.member(2)[0])["me"]["join_password"], "geheim")


@skip_unless_integration
class SleepTests(CommunityServerCase):
    """Off is the normal state; a vote switches the server on, an empty week off."""

    def setUp(self):
        super().setUp()
        self.sync(active=None, running=False)

    def play(self, days, players=0):
        for _ in range(days):
            self.pass_time(days=1)
            self.sync(players=players)

    def test_vote_wakes_the_server_and_it_starts_the_winner(self):
        members = self.start_vote()
        body = self.status()
        self.assertEqual(body["server"]["status"], "sleeping")
        self.assertEqual(body["vote"]["ends_at"], self.server.iso(self.now + timedelta(hours=48)))
        for who in members:
            self.vote(who, "terraria")
        self.pass_time(hours=47)
        self.assertFalse(self.is_on())
        self.assertIsNone(self.sync(active=None, running=False).get_json()["game"])
        # Nobody looks at the website; the question of the host alone ends the vote.
        self.pass_time(hours=1)
        self.assertTrue(self.is_on())
        server = self.status()["server"]
        self.assertEqual((server["status"], server["game"]["id"], server["next_game"]), ("starting", "terraria", None))
        self.assertEqual(self.sync(active=None, running=False).get_json()["game"], "terraria")
        self.assertEqual(self.status()["server"]["status"], "starting")
        self.sync(active="terraria")
        self.assertEqual(self.status()["server"]["status"], "online")

    def test_variant_vote_comes_before_waking_up(self):
        members = self.start_vote()
        for who in members:
            self.vote(who, "minecraft")
        self.pass_time(hours=48)
        self.assertFalse(self.is_on())
        self.assertEqual(self.status()["vote"]["ends_at"], self.server.iso(self.now + timedelta(hours=24)))
        self.vote(members[0], "mc-vanilla")
        self.pass_time(hours=24)
        self.assertTrue(self.is_on())

    def test_draw_is_decided_by_chance(self):
        self.db.cursor.execute("UPDATE gameserver_state SET desired_game = 'mc-vanilla'")
        self.db.conn.commit()
        members = self.start_vote()
        for who, choice in zip(members, ("terraria", "terraria", "minecraft", "minecraft")):
            self.vote(who, choice)
        # The last game gets no advantage, because it was left alone.
        self.assertEqual(self.status()["vote"]["draw"], {"stays": None})
        self.pass_time(hours=48)
        with patch.object(self.server.secrets, "choice", side_effect=lambda tied: tied[-1]) as choice:
            self.assertTrue(self.is_on())
        choice.assert_called_once_with(["minecraft", "terraria"])
        self.assertEqual(self.sync(active=None, running=False).get_json()["game"], "terraria")

    def test_too_few_voters_leave_it_off_and_a_new_vote_needs_no_pause(self):
        members = self.start_vote()
        self.vote(members[0], "terraria")
        self.pass_time(hours=48)
        self.assertFalse(self.is_on())
        self.assertIsNone(self.status()["requests"]["possible_from"])
        for who in members:
            self.ask(who)
        self.assertIsNotNone(self.status()["vote"])

    def test_empty_server_goes_to_sleep_and_says_so_before(self):
        self.wake(hours_ago=0)
        self.play(4, players=1)
        self.play(2)
        self.assertIsNone(self.status()["server"]["sleeps_from"])
        self.play(1)
        self.assertEqual(self.status()["server"]["sleeps_from"], self.server.iso(self.now + timedelta(days=2)))
        self.play(1)
        self.assertTrue(self.is_on())
        self.play(1)
        self.assertFalse(self.is_on())
        self.assertIsNone(self.sync().get_json()["game"])
        server = self.status()["server"]
        self.assertEqual((server["status"], server["game"], server["players"]), ("sleeping", None, 0))

    def test_one_player_starts_the_five_days_again(self):
        self.wake(hours_ago=0)
        self.play(4)
        self.play(1, players=1)
        self.play(4)
        self.assertTrue(self.is_on())

    def test_server_stays_on_during_a_vote(self):
        self.wake(hours_ago=0)
        self.play(4)
        members = self.start_vote()
        self.play(2)
        body = self.status()
        self.assertIsNone(body["server"]["sleeps_from"])
        self.assertTrue(self.is_on())
        for who in members:
            self.vote(who, "terraria")
        self.play(1)
        self.assertEqual(self.sync().get_json()["game"], "terraria")
        self.assertTrue(self.is_on())

    def test_wishes_made_during_the_month_count_once_it_sleeps(self):
        members = self.start_vote()
        for who in members:
            self.vote(who, "terraria")
        self.pass_time(hours=48)
        self.assertTrue(self.is_on())
        for who in members:
            self.assertIsNone(self.ask(who).get_json()["vote"])
        self.pass_time(days=5)
        self.assertFalse(self.is_on())
        self.assertIsNotNone(self.status()["vote"])

    def test_server_that_never_comes_up_is_offline_and_sleeps_again(self):
        self.wake(hours_ago=0)
        self.pass_time(minutes=59)
        self.assertEqual(self.status()["server"]["status"], "starting")
        self.pass_time(minutes=2)
        self.assertEqual(self.status()["server"]["status"], "offline")
        self.pass_time(days=5)
        self.assertFalse(self.is_on())


@skip_unless_integration
class NewWorldTests(CommunityServerCase):
    def setUp(self):
        super().setUp()
        self.wake()
        self.sync(worlds=["mc-vanilla", "terraria", "unknown"])

    def win(self, option):
        members = self.start_vote()
        for who in members:
            self.vote(who, option)
        self.pass_time(hours=72)
        return members

    def decide(self, members, *ballots):
        self.status()
        for who, ballot in zip(members, ballots):
            self.assertEqual(self.vote(who, *ballot).status_code, 200)
        self.pass_time(hours=24)
        return self.sync(worlds=["mc-vanilla", "terraria"]).get_json()

    def test_saved_world_is_asked_about(self):
        members = self.win("terraria")
        vote = self.status()["vote"]
        self.assertEqual((vote["group"]["name"], [o["id"] for o in vote["options"]]), ("Terraria", ["terraria"]))
        self.assertEqual(vote["world"], {"keep": 0, "new": 0, "games": ["terraria"]})
        self.assertEqual(self.vote(members[0], "world:keep", "world:new").status_code, 400)
        self.assertEqual(self.vote(members[0], "world:new").get_json()["vote"]["world"]["new"], 1)
        answer = self.decide(members, ["world:new"], ["world:new"], ["world:keep"])
        self.assertEqual(answer["game"], "terraria")
        order = answer["new_world"]
        self.assertRegex(order, r"^[0-9a-f]{16}$")
        self.assertEqual(self.sync(active="terraria").get_json()["new_world"], order)

    def test_running_game_can_win_a_new_world_and_another_month(self):
        self.wake("terraria")
        self.sync(active="terraria", worlds=["terraria"])
        answer = self.decide(self.win("terraria"), ["world:new"])
        self.assertEqual(answer["game"], "terraria")
        self.assertIsNotNone(answer["new_world"])
        self.assertEqual(self.status()["requests"]["possible_from"], self.server.iso(self.now + timedelta(days=30)))

    def test_tie_keeps_the_world(self):
        answer = self.decide(self.win("terraria"), ["world:new"], ["world:keep"])
        self.assertEqual((answer["game"], answer["new_world"]), ("terraria", None))

    def test_variant_and_world_are_one_vote(self):
        members = self.win("minecraft")
        vote = self.status()["vote"]
        self.assertEqual((len(vote["options"]), vote["world"]["games"]), (2, ["mc-vanilla"]))
        answer = self.decide(members, ["mc-vanilla", "world:new"], ["mc-vanilla", "world:new"])
        self.assertEqual(answer["game"], "mc-vanilla")
        self.assertIsNotNone(answer["new_world"])

    def test_variant_without_a_world_needs_no_order(self):
        answer = self.decide(self.win("minecraft"), ["mc-cobblemon", "world:new"])
        self.assertEqual((answer["game"], answer["new_world"]), ("mc-cobblemon", None))

    def test_first_time_of_a_game_asks_nothing(self):
        self.sync(worlds=["mc-vanilla"])
        self.win("terraria")
        self.assertIsNone(self.status()["vote"])
        self.assertEqual(self.sync().get_json()["game"], "terraria")

    def test_first_vote_does_not_know_the_question(self):
        members = self.start_vote()
        self.assertIsNone(self.status()["vote"]["world"])
        self.assertEqual(self.vote(members[0], "world:new").status_code, 400)

    def test_admin_orders_a_new_world(self):
        def admin(path, body):
            return self.client.post(f"/api/admin/community-server/{path}", json=body,
                                    headers=harness.admin_session(self.client)).get_json()

        def order():
            return self.sync(worlds=["mc-vanilla", "terraria"]).get_json()["new_world"]

        games = admin("game", {"game": "terraria", "new_world": True})["games"]
        self.assertEqual({game["id"]: game["has_world"] for game in games},
                         {"mc-cobblemon": False, "mc-vanilla": True, "terraria": True})
        first = order()
        self.assertIsNotNone(first)
        # Off and on again must not lose an order the VM did not get to.
        admin("power", {"on": False})
        self.assertIsNone(order())
        admin("power", {"on": True})
        self.assertEqual(order(), first)
        admin("game", {"game": "terraria"})
        self.assertIsNone(order())
        entries = self.client.get("/api/admin/audit-log").get_json()["entries"]
        self.assertIn("community_new_world", [entry["action"] for entry in entries])


@skip_unless_integration
class VoteTests(CommunityServerCase):
    def setUp(self):
        super().setUp()
        self.wake()
        self.sync()

    def test_enough_requests_start_a_vote(self):
        members = [self.member(number) for number in range(4)]
        for who in members[:3]:
            self.assertIsNone(self.ask(who).get_json()["vote"])
        self.assertEqual(self.ask(members[0]).get_json()["requests"]["count"], 3)
        self.assertEqual(self.ask(members[0], "delete").get_json()["requests"]["count"], 2)
        self.ask(members[0])
        self.assertIsNotNone(self.ask(members[3]).get_json()["vote"])
        self.assertEqual(self.ask(members[0]).status_code, 409)
        self.assertEqual(self.status()["requests"]["count"], 0)

    def test_old_requests_expire(self):
        members = [self.member(number) for number in range(4)]
        for who in members[:3]:
            self.ask(who)
        self.pass_time(days=31)
        self.assertEqual(self.ask(members[3]).get_json()["requests"]["count"], 1)

    def test_who_may_vote(self):
        self.start_vote()
        vote_id = self.status()["vote"]["id"]
        self.assertEqual(self.vote(self.member(10, linked=False), "terraria").status_code, 403)
        self.assertEqual(self.vote((self.client, {}), "terraria").status_code, 401)
        client, _ = self.member(11)
        self.assertEqual(self.vote((client, {}), "terraria").status_code, 403)
        self.assertEqual(self.vote(self.member(12), "mc-vanilla").status_code, 400)
        self.assertEqual(self.vote(self.member(13), "terraria", vote_id=vote_id + 1).status_code, 409)

    def test_level_is_needed_for_deciding_but_not_for_playing(self):
        newcomer = self.member(20, level=5)
        self.assertEqual(self.ask(newcomer).status_code, 403)
        self.start_vote()
        response = self.vote(newcomer, "terraria")
        self.assertEqual((response.status_code, response.get_json()["error"]), (403, "Abstimmen kannst du ab Level 6."))
        body = self.status(newcomer[0])
        self.assertEqual((body["me"]["member"], body["me"]["can_vote"], body["vote_level"]), (True, False, 6))
        self.assertEqual(body["vote"]["voters"], 0)
        linked = newcomer[0].put(MINECRAFT, json={"name": "Anna"}, headers=newcomer[1])
        self.assertEqual(linked.status_code, 200)
        self.assertTrue(self.status(self.member(21)[0])["me"]["can_vote"])

    def test_ballot_can_be_changed_and_counts_once(self):
        members = self.start_vote()
        self.vote(members[0], "terraria", "minecraft", "terraria")
        body = self.vote(members[0], "terraria").get_json()
        self.assertEqual({o["id"]: o["votes"] for o in body["vote"]["options"]}, {"minecraft": 0, "terraria": 1})
        self.assertEqual((body["vote"]["voters"], body["me"]["ballot"]), (1, ["terraria"]))
        self.assertEqual(self.vote(members[0]).get_json()["vote"]["voters"], 0)

    def test_single_game_wins_and_is_switched_to(self):
        members = self.start_vote()
        for who in members[:3]:
            self.vote(who, "terraria")
        self.vote(members[3], "minecraft", "terraria")
        self.pass_time(hours=73)
        self.assertEqual(self.sync().get_json()["game"], "terraria")
        server = self.status()["server"]
        self.assertEqual((server["status"], server["next_game"]), ("starting", "Terraria"))
        self.assertIsNone(self.status()["vote"])
        self.sync(active="terraria")
        self.assertEqual(self.status()["server"]["status"], "online")

    def test_group_leads_to_a_second_vote(self):
        self.sync(active="terraria")
        self.db.cursor.execute("UPDATE gameserver_state SET desired_game = 'terraria'")
        self.db.conn.commit()
        members = self.start_vote()
        for who in members[:3]:
            self.vote(who, "minecraft")
        self.pass_time(hours=73)
        body = self.status()
        self.assertEqual(body["vote"]["group"]["name"], "Minecraft")
        self.assertEqual([o["id"] for o in body["vote"]["options"]], ["mc-cobblemon", "mc-vanilla"])
        self.assertEqual(self.sync(active="terraria").get_json()["game"], "terraria")
        self.vote(members[0], "mc-vanilla")
        self.pass_time(hours=25)
        self.assertEqual(self.sync(active="terraria").get_json()["game"], "mc-vanilla")

    def test_too_few_voters_change_nothing(self):
        members = self.start_vote()
        self.vote(members[0], "terraria")
        self.vote(members[1], "terraria")
        self.pass_time(hours=73)
        self.assertEqual(self.sync().get_json()["game"], "mc-vanilla")
        self.assertIsNone(self.status()["vote"])

    def test_draw_keeps_the_running_game(self):
        members = self.start_vote()
        self.assertIsNone(self.status()["vote"]["draw"])
        for who, choice in zip(members, ("terraria", "terraria", "minecraft", "minecraft")):
            self.vote(who, choice)
        self.assertEqual(self.status()["vote"]["draw"], {"stays": "Minecraft"})
        self.pass_time(hours=73)
        self.assertEqual(self.status()["vote"]["group"]["id"], "minecraft")
        self.pass_time(hours=25)
        self.assertEqual(self.sync().get_json()["game"], "mc-vanilla")

    def test_chosen_game_stays_for_a_month(self):
        members = self.start_vote()
        for who in members:
            self.vote(who, "terraria")
        self.pass_time(hours=73)
        self.assertEqual(self.sync().get_json()["game"], "terraria")
        until = self.server.iso(self.now + timedelta(days=30))
        for day in range(29):
            self.pass_time(days=1)
            self.sync(active="terraria", players=2)
            if day == 9:
                for who in members:
                    self.assertIsNone(self.ask(who).get_json()["vote"])
            self.assertEqual(self.status()["requests"]["possible_from"], until)
            self.assertIsNone(self.status()["vote"])
        self.pass_time(days=1)
        self.sync(active="terraria", players=2)
        self.assertIsNotNone(self.status()["vote"])

    def test_vote_without_a_result_starts_no_new_month(self):
        self.start_vote()
        self.pass_time(hours=73)
        body = self.status()
        self.assertEqual((body["vote"], body["requests"]["possible_from"]), (None, None))

    def test_vote_is_closed_only_once_with_many_requests(self):
        members = self.start_vote()
        for who in members:
            self.vote(who, "minecraft")
        self.pass_time(hours=73)
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(self.app.test_client().get(URL).status_code))
            for _ in range(8)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results, [200] * 8)
        self.assertEqual(self.fetch_all("SELECT status, COUNT(*) FROM game_round GROUP BY status ORDER BY status"),
                         [("open", 1), ("closed", 1)])


@skip_unless_integration
class MinecraftTests(CommunityServerCase):
    def enter(self, who, name):
        return who[0].put(MINECRAFT, json={"name": name}, headers=who[1])

    def confirm(self, who, code):
        return who[0].post(f"{MINECRAFT}/confirm", json={"code": code}, headers=who[1])

    def account(self, who):
        return who[0].get(MINECRAFT).get_json()["account"]

    def codes(self, *names):
        """What the VM is told to send while these players are online."""
        codes = self.sync(online=[UUIDS[name] for name in names]).get_json()["codes"]
        return {entry["profile"]: entry["code"] for entry in codes}

    def names(self):
        return [entry["name"] for entry in self.sync().get_json()["whitelist"]]

    def test_name_is_whitelisted_and_linked_only_with_the_code(self):
        who = self.member(1)
        preview = who[0].get(f"{MINECRAFT}/lookup?name=Anna").get_json()["account"]
        self.assertEqual((preview["name"], preview["uuid"]), ("Anna", UUIDS["Anna"]))
        self.assertEqual(self.names(), [])
        response = self.enter(who, " Anna ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sync().get_json()["whitelist"], [{"uuid": UUIDS["Anna"], "name": "Anna"}])
        self.assertEqual((self.account(who)["confirmed"], self.account(who)["code_sent"]), (False, False))
        self.assertEqual(self.confirm(who, "").status_code, 400)

        code = self.codes("Anna")["User 1"]
        self.assertRegex(code, r"^\d{6}$")
        self.assertTrue(self.account(who)["code_sent"])
        wrong = "000000" if code != "000000" else "000001"
        self.assertEqual(self.confirm(who, wrong).status_code, 400)
        self.assertTrue(self.confirm(who, f" {code} ").get_json()["account"]["confirmed"])
        self.assertEqual(self.names(), ["Anna"])
        self.assertEqual(self.confirm(who, code).status_code, 400)

    def test_code_never_reaches_the_website(self):
        who = self.member(1)
        entered = self.enter(who, "Anna").get_data(as_text=True)
        code = self.codes("Anna")["User 1"]
        harness.admin_session(self.client)
        for text in (
            entered, who[0].get(MINECRAFT).get_data(as_text=True), who[0].get(URL).get_data(as_text=True),
            self.client.get("/api/admin/community-server").get_data(as_text=True),
        ):
            self.assertNotIn(code, text)

    def test_code_is_sent_on_every_join_but_not_all_the_time(self):
        who = self.member(1)
        self.assertEqual(self.codes("Anna"), {})
        self.enter(who, "Anna")
        code = self.codes("Anna", "Bert")
        self.assertEqual(list(code), ["User 1"])
        self.assertEqual(self.codes("Anna"), {})
        self.assertEqual(self.codes(), {})
        self.assertEqual(self.codes("Anna"), code)
        self.confirm(who, code["User 1"])
        self.codes()
        self.assertEqual(self.codes("Anna"), {})

    def test_same_name_in_two_profiles_goes_to_whoever_has_the_code(self):
        faker, owner = self.member(1), self.member(2)
        self.assertEqual(self.enter(faker, "Anna").status_code, 200)
        self.assertEqual(self.enter(owner, "Anna").status_code, 200)
        self.assertEqual(self.names(), ["Anna"])
        codes = self.codes("Anna")
        self.assertEqual(set(codes), {"User 1", "User 2"})
        if codes["User 1"] != codes["User 2"]:
            self.assertEqual(self.confirm(faker, codes["User 2"]).status_code, 400)
        self.assertEqual(self.confirm(owner, codes["User 2"]).status_code, 200)
        self.assertIsNone(self.account(faker))
        self.assertEqual(self.confirm(faker, codes["User 1"]).status_code, 400)
        self.assertEqual(self.enter(faker, "Anna").status_code, 409)

    def test_unconfirmed_names_expire(self):
        who, other = self.member(1), self.member(2)
        self.enter(who, "Anna")
        self.enter(other, "Bert")
        self.confirm(other, self.codes("Bert")["User 2"])
        self.pass_time(days=6)
        self.assertEqual(self.names(), ["Anna", "Bert"])
        self.pass_time(days=1)
        self.assertEqual(self.names(), ["Bert"])
        self.assertIsNone(self.account(who))
        self.assertEqual(self.enter(who, "Anna").status_code, 200)

    def test_one_name_per_profile_and_change(self):
        who = self.member(1)
        self.enter(who, "Anna")
        self.assertEqual(self.enter(who, "Bert").status_code, 409)
        self.assertIsNone(who[0].delete(MINECRAFT, headers=who[1]).get_json()["account"])
        self.assertEqual(self.names(), [])
        self.assertEqual(self.enter(who, "Bert").status_code, 200)

    def test_bad_names(self):
        who = self.member(1)
        for name, status in (("ab", 400), ("a b c", 400), ("x" * 17, 400), ("../x", 400), (None, 400), ("Nobody", 404)):
            with self.subTest(name=name):
                self.assertEqual(self.enter(who, name).status_code, status)

    def test_login_and_linked_platform_are_required(self):
        self.assertEqual(self.client.get(f"{MINECRAFT}/lookup?name=Anna").status_code, 401)
        self.assertEqual(self.enter((self.client, {}), "Anna").status_code, 401)
        self.assertEqual(self.confirm((self.client, {}), "123456").status_code, 401)
        client = self.member(1)[0]
        self.assertEqual(self.enter((client, {}), "Anna").status_code, 403)
        self.assertEqual(self.confirm((client, {}), "123456").status_code, 403)
        self.assertEqual(self.enter(self.member(2, linked=False), "Anna").status_code, 403)

    def test_tells_whether_a_code_can_arrive(self):
        self.wake()
        who = self.member(1)
        ready = lambda: who[0].get(MINECRAFT).get_json()["server"]["ready"]
        self.assertFalse(ready())
        self.sync()
        self.assertTrue(ready())
        self.db.cursor.execute("UPDATE gameserver_state SET desired_game = 'terraria'")
        self.db.conn.commit()
        self.sync(active="terraria")
        self.assertFalse(ready())

    def test_broken_player_ids_are_refused(self):
        self.assertEqual(self.sync(online=["x"]).status_code, 400)
        self.assertEqual(self.sync(online=5).status_code, 400)

    def test_whitelist_ends_with_the_linked_platform(self):
        self.enter(self.member(1), "Anna")
        self.db.cursor.execute("UPDATE user SET discord_id = NULL")
        self.db.conn.commit()
        self.assertEqual(self.names(), [])


@skip_unless_integration
class AdminTests(CommunityServerCase):
    BASE = "/api/admin/community-server"

    def setUp(self):
        super().setUp()
        self.wake()
        self.sync()

    def admin(self, path, body):
        return self.client.post(f"{self.BASE}/{path}", json=body, headers=harness.admin_session(self.client))

    def test_only_admins(self):
        client, headers = self.member(1)
        self.assertEqual(client.get(self.BASE).status_code, 403)
        for path in ("game", "power", "vote", "minecraft"):
            self.assertEqual(client.post(f"{self.BASE}/{path}", json={}, headers=headers).status_code, 403)
            harness.admin_session(self.client)
            self.assertEqual(self.client.post(f"{self.BASE}/{path}", json={}).status_code, 403)

    def test_choose_game(self):
        self.assertEqual(self.admin("game", {"game": "nope"}).status_code, 400)
        self.assertEqual(self.admin("game", {"game": "terraria"}).get_json()["desired_game"], "terraria")
        self.assertEqual(self.sync().get_json()["game"], "terraria")

    def test_power(self):
        self.assertEqual(self.admin("power", {"on": "yes"}).status_code, 400)
        self.assertEqual(self.admin("power", {"on": False}).get_json()["server"]["status"], "sleeping")
        self.assertFalse(self.is_on())
        self.assertEqual(self.admin("power", {"on": True}).get_json()["desired_game"], "mc-vanilla")
        self.assertTrue(self.is_on())
        self.admin("power", {"on": False})
        self.admin("game", {"game": "terraria"})
        self.assertTrue(self.is_on())
        self.db.cursor.execute("UPDATE gameserver_state SET desired_game = NULL, awake_since = NULL")
        self.db.conn.commit()
        self.assertEqual(self.admin("power", {"on": True}).status_code, 409)

    def test_admin_choice_starts_the_month_and_admins_may_still_start_a_vote(self):
        self.admin("game", {"game": "terraria"})
        until = self.server.iso(self.now + timedelta(days=30))
        self.pass_time(days=1)
        self.admin("power", {"on": True})
        self.assertEqual(self.status()["requests"]["possible_from"], until)
        self.assertIsNotNone(self.admin("vote", {"action": "start"}).get_json()["vote"])

    def test_vote_controls(self):
        self.assertEqual(self.admin("vote", {"action": "finish"}).status_code, 409)
        self.assertEqual(self.admin("vote", {"action": "bogus"}).status_code, 400)
        self.assertIsNotNone(self.admin("vote", {"action": "start"}).get_json()["vote"])
        self.assertEqual(self.admin("vote", {"action": "start"}).status_code, 409)
        self.assertIsNone(self.admin("vote", {"action": "cancel"}).get_json()["vote"])
        self.assertIsNone(self.status()["requests"]["possible_from"])
        self.admin("vote", {"action": "start"})
        for number in range(3):
            self.vote(self.member(number), "terraria")
        self.assertEqual(self.admin("vote", {"action": "finish"}).get_json()["desired_game"], "terraria")

    def test_block_and_remove(self):
        client, headers = self.member(1)
        client.put(MINECRAFT, json={"name": "Anna"}, headers=headers)
        account = self.client_overview()["minecraft_accounts"][0]
        self.assertEqual((account["name"], account["user_name"]), ("Anna", "User 1"))
        target = {"steam_id": account["steam_id"]}
        self.admin("minecraft", {**target, "action": "block"})
        self.assertEqual(self.sync().get_json()["whitelist"], [])
        self.assertEqual(client.delete(MINECRAFT, headers=headers).status_code, 409)
        self.assertEqual(client.put(MINECRAFT, json={"name": "Bert"}, headers=headers).status_code, 409)
        other, other_headers = self.member(2)
        self.assertEqual(other.put(MINECRAFT, json={"name": "Anna"}, headers=other_headers).status_code, 409)
        self.pass_time(days=8)
        self.assertEqual(len(self.client_overview()["minecraft_accounts"]), 1)
        self.pass_time(days=-8)
        self.admin("minecraft", {**target, "action": "unblock"})
        self.assertEqual(len(self.sync().get_json()["whitelist"]), 1)
        self.admin("minecraft", {**target, "action": "remove"})
        self.assertEqual(self.client_overview()["minecraft_accounts"], [])
        self.assertEqual(self.admin("minecraft", {**target, "action": "remove"}).status_code, 404)
        entries = self.client.get("/api/admin/audit-log").get_json()["entries"]
        self.assertEqual(entries[1]["action"], "minecraft_remove")
        self.assertEqual(entries[1]["player_name"], "User 1")

    def client_overview(self):
        harness.admin_session(self.client)
        return self.client.get(self.BASE).get_json()


FIELDS = [
    {"title": "Spiel", "fields": [
        {"name": "players", "label": "Plätze", "type": "number", "default": 16, "min": 1, "max": 32, "step": 1,
         "admin_only": True},
        {"name": "RATE", "label": "Rate", "type": "number", "default": 1, "min": 0.5, "max": 3, "step": 0.1},
        {"name": "PVP", "label": "PvP", "type": "switch", "default": True},
    ]},
    {"title": "Welt", "fields": [
        {"name": "size", "label": "Größe", "type": "choice", "default": 2, "new_world": True,
         "choices": [{"value": 1, "label": "Klein"}, {"value": 2, "label": "Mittel"}]},
        {"name": "seed", "label": "Seed", "type": "text", "default": "", "max_length": 8},
    ]},
]


@skip_unless_integration
class SettingsTests(CommunityServerCase):
    BASE = "/api/admin/community-server/settings/terraria"

    def setUp(self):
        super().setUp()
        self.catalog = json.loads(json.dumps(CATALOG))
        next(game for game in self.catalog["games"] if game["id"] == "terraria")["settings"] = FIELDS
        self.wake("terraria")
        self.report()
        self.headers = harness.admin_session(self.client)

    def report(self, used=0, failed=None, **extra):
        settings = {"terraria": {"used": used, "failed": failed, "spent": extra.pop("spent", None),
                                 "gave_up": extra.pop("gave_up", None)}}
        response = self.sync(active="terraria", catalog=self.catalog, settings=settings, **extra)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def change(self, restart=False, **values):
        return self.client.post(self.BASE, json={"values": values, "restart": restart}, headers=self.headers)

    def values(self):
        body = self.client.get(self.BASE).get_json()
        return {field["name"]: field["value"] for group in body["groups"] for field in group["fields"]}

    def test_a_change_waits_for_the_next_start(self):
        self.assertEqual(self.report()["settings"], {})
        body = self.change(RATE=1.5, size=1, PVP=True).get_json()
        self.assertEqual((body["status"], body["running"], body["restarting"]), ("waiting", True, False))
        answer = self.report()
        self.assertEqual(answer["settings"], {"terraria": {"version": 1, "values": {"RATE": 1.5, "size": 1}}})
        self.assertIsNone(answer["restart_for"])
        self.report(used=1)
        self.assertEqual(self.client.get(self.BASE).get_json()["status"], "active")
        self.assertEqual(self.values(), {"players": 16, "RATE": 1.5, "PVP": True, "size": 1, "seed": ""})

    def test_restart_and_a_refusal(self):
        self.assertTrue(self.change(restart=True, RATE=3).get_json()["restarting"])
        self.assertEqual(self.report()["restart_for"], 1)
        self.report(used=0, failed=1)
        self.assertEqual(self.client.get(self.BASE).get_json()["status"], "failed")
        # A later change does not restart the game by itself.
        self.change(RATE=2)
        self.assertEqual(self.report(failed=1)["settings"]["terraria"]["version"], 2)
        self.assertEqual(self.client.get(self.BASE).get_json()["restarting"], False)
        # Restarting for what is already saved needs no new change.
        self.change(restart=True)
        self.assertEqual(self.report()["restart_for"], 2)

    def test_back_to_the_default_follows_the_catalogue(self):
        self.change(RATE=2, seed="abc")
        self.change(RATE=None)
        self.assertEqual(self.report()["settings"]["terraria"]["values"], {"seed": "abc"})
        self.catalog["games"] = json.loads(json.dumps(self.catalog["games"]))
        fields = next(game for game in self.catalog["games"] if game["id"] == "terraria")["settings"]
        fields[0]["fields"][1]["default"] = 2.5
        fields[1]["fields"].pop()
        # A setting that is gone from the catalogue no longer reaches the VM.
        self.assertEqual(self.report()["settings"]["terraria"]["values"], {})
        self.assertEqual(self.values(), {"players": 16, "RATE": 2.5, "PVP": True, "size": 2})

    def test_bad_values_change_nothing(self):
        for values in ({"RATE": 9}, {"RATE": "1"}, {"RATE": True}, {"players": 1.5}, {"size": 3}, {"size": "1"},
                       {"PVP": 1}, {"seed": "$HOME"}, {"seed": "a\nb"}, {"seed": "123456789"}, {"image": "x"},
                       {"PVP": False, "RATE": 0}):
            self.assertEqual(self.change(**values).status_code, 400, values)
        self.assertEqual(self.client.post(self.BASE, json={"values": [1]}, headers=self.headers).status_code, 400)
        self.assertEqual(self.report()["settings"], {})

    def test_only_the_running_game_can_restart(self):
        self.client.post("/api/admin/community-server/power", json={"on": False}, headers=self.headers)
        self.assertEqual(self.change(restart=True, RATE=2).status_code, 409)
        self.assertEqual(self.report()["settings"], {})
        self.assertEqual(self.change(RATE=2).get_json()["running"], False)

    def test_only_admins_and_every_change_is_logged(self):
        client, headers = self.member(1)
        self.assertEqual(client.get(self.BASE).status_code, 403)
        self.assertEqual(client.post(self.BASE, json={"values": {}}, headers=headers).status_code, 403)
        self.assertEqual(self.client.post(self.BASE, json={"values": {}}).status_code, 403)
        self.assertEqual(self.client.get(self.BASE + "x").status_code, 404)
        self.change(RATE=2, PVP=True, size=1)
        self.change(RATE=2)
        entries = self.client.get("/api/admin/audit-log").get_json()["entries"]
        self.assertEqual([entry["summary"] for entry in entries if entry["action"] == "community_settings"],
                         [{"changes": {"Rate": [1, 2], "Größe": ["Mittel", "Klein"]}, "restart": False}])

    def test_moderators_change_all_but_the_locked_settings(self):
        self.change(players=20)
        self.headers = harness.moderator_session(self.client)
        body = self.change(restart=True, RATE=2).get_json()
        locked = {field["name"]: field["locked"] for group in body["groups"] for field in group["fields"]}
        self.assertEqual([name for name in locked if locked[name]], ["players"])
        self.assertTrue(body["restarting"])
        self.assertEqual(self.change(RATE=3, players=32).status_code, 403)
        self.assertEqual(self.change(players=None).status_code, 403)
        self.assertEqual((self.values()["players"], self.values()["RATE"]), (20, 2))

    def test_moderators_restart_the_running_game(self):
        url = "/api/admin/community-server"
        self.headers = harness.moderator_session(self.client)

        def restart():
            response = self.client.post(f"{url}/restart", headers=self.headers)
            self.assertEqual(response.status_code, 200)
            return next(game["restart"] for game in response.get_json()["games"] if game["id"] == "terraria")

        self.assertEqual(restart(), "running")
        # A second click changes nothing.
        restart()
        answer = self.report()
        self.assertEqual((answer["restart_for"], answer["settings"]["terraria"]), (1, {"version": 1, "values": {}}))
        self.report(used=1)
        game, = [game for game in self.client.get(url).get_json()["games"] if game["id"] == "terraria"]
        self.assertEqual((game["restart"], game["settings_status"]), (None, "active"))
        # What is saved comes along, and after a failure it can be ordered again.
        self.change(RATE=2)
        restart()
        self.assertEqual(self.report(used=1, gave_up=2)["restart_for"], 2)
        game, = [game for game in self.client.get(url).get_json()["games"] if game["id"] == "terraria"]
        self.assertEqual(game["restart"], "failed")
        self.assertEqual(restart(), "running")
        answer = self.report(used=1, gave_up=2)
        self.assertEqual((answer["restart_for"], answer["settings"]["terraria"]["values"]), (3, {"RATE": 2}))
        entries = self.client.get("/api/admin/audit-log").get_json()["entries"]
        self.assertEqual((entries[0]["action"], entries[0]["target_identifiers"]["name"]), ("community_restart", "Terraria"))

    def test_a_sleeping_server_is_not_restarted(self):
        self.client.post("/api/admin/community-server/power", json={"on": False}, headers=self.headers)
        response = self.client.post("/api/admin/community-server/restart", headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertFalse(self.is_on())

    def test_moderators_do_not_control_the_server(self):
        headers = harness.moderator_session(self.client)
        base = "/api/admin/community-server"
        self.assertEqual(self.client.get(base).status_code, 200)
        for path, body in (("game", {"game": "terraria"}), ("game", {"game": "terraria", "new_world": True}),
                           ("power", {"on": False}), ("vote", {"action": "start"})):
            self.assertEqual(self.client.post(f"{base}/{path}", json=body, headers=headers).status_code, 403)

    def test_moderators_manage_minecraft_accounts_but_not_those_of_the_team(self):
        headers = harness.moderator_session(self.client)
        ids = (harness.ADMIN_STEAM_ID, harness.MODERATOR_STEAM_ID, "76561198000000009")
        for number, steam_id in enumerate(ids):
            self.db.cursor.execute(
                "INSERT INTO minecraft_account (steam_id, uuid, name, created_at) VALUES (%s, %s, %s, NOW())",
                (steam_id, f"uuid-{number}", f"Name{number}"),
            )
        self.db.conn.commit()
        codes = [
            self.client.post("/api/admin/community-server/minecraft", headers=headers,
                             json={"action": "block", "steam_id": steam_id}).status_code
            for steam_id in ids
        ]
        self.assertEqual(codes, [403, 403, 200])

    def test_a_refused_start_is_logged_once(self):
        def refusals():
            entries = self.client.get("/api/admin/audit-log?limit=50").get_json()["entries"]
            return [entry for entry in entries if entry["action"] == "community_settings_refused"]

        self.change(restart=True, RATE=3)
        self.report()
        self.assertEqual(refusals(), [])
        for _ in range(3):
            self.report(failed=1)
        entry, = refusals()
        self.assertEqual((entry["admin_steam_id"], entry["admin_name"], entry["result_status"]), ("server", None, "failed"))
        self.assertEqual(entry["target_identifiers"], {"game": "terraria", "name": "Terraria"})
        self.report(failed=2)
        self.assertEqual(len(refusals()), 2)

    def test_a_seed_is_cleared_once_its_world_exists(self):
        self.change(seed="abc", RATE=2)
        self.report(used=1)
        self.assertEqual(self.values()["seed"], "abc")
        spent = {"id": "one", "values": {"seed": "abc"}}
        answer = self.report(used=1, spent=spent)
        self.assertEqual(answer["settings"]["terraria"], {"version": 1, "values": {"RATE": 2}})
        self.assertEqual(self.client.get(self.BASE).get_json()["status"], "active")
        # The same seed again is a new decision, and the old report does not undo it.
        self.change(seed="abc")
        self.report(used=1, spent=spent)
        self.assertEqual(self.values()["seed"], "abc")
        # A seed entered while the world was being made is for the next one.
        self.change(seed="next")
        self.report(used=2, spent={"id": "two", "values": {"seed": "abc"}})
        self.assertEqual(self.values()["seed"], "next")

    def test_overview_and_public_page(self):
        self.change(RATE=2, PVP=False)
        games = {game["id"]: game for game in self.client.get("/api/admin/community-server").get_json()["games"]}
        self.assertEqual((games["terraria"]["changed_settings"], games["terraria"]["settings_status"]), (2, "waiting"))
        self.assertFalse(games["mc-vanilla"]["has_settings"])
        self.report(used=1, slots=5)
        game = self.status()["server"]["game"]
        self.assertEqual(game["players"], 5)
        self.assertNotIn("settings", game)

    def test_reports_without_the_catalogue_keep_the_stored_one(self):
        self.report(players=2, with_catalog=False)
        self.assertEqual(self.status()["server"]["players"], 2)
        self.assertEqual(self.values()["RATE"], 1)

    def test_a_version_the_vm_already_knows_is_not_used_again(self):
        self.report(used=7)
        self.change(RATE=2)
        self.assertEqual(self.report(used=7)["settings"]["terraria"]["version"], 8)

    def test_catalogue_from_before_the_settings(self):
        old = self.server.clean_catalog(self.catalog)
        for game in old["games"]:
            del game["settings"]
        self.db.cursor.execute("UPDATE gameserver_state SET catalog = %s", (json.dumps(old),))
        self.db.conn.commit()
        self.assertEqual(self.values(), {})
        self.assertFalse(self.client.get("/api/admin/community-server").get_json()["games"][0]["has_settings"])

    def test_connecting_does_not_wait_for_a_locked_state(self):
        import time
        self.server.lock_state(self.db)
        started = time.monotonic()
        harness.open_database().close()
        self.assertLess(time.monotonic() - started, 2)
        self.db.conn.rollback()


if __name__ == "__main__":
    unittest.main()
