"""What comes from outside: earthquakes, the phone on Tailscale, and the pushes to it."""
import json
import time
import types
import unittest
from unittest import mock

import support
from support import internet

import homeintel


def quake(n, **more):
    return {"DateTime": f"2026-03-0{n}T10:00:00+00:00", "Coordinates": f"-6.{n},106.8", "Magnitude": "5.1", "Kedalaman": "10 km",
            "Wilayah": "Laut", **more}


class Feeds(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()

    def feeds(self, latest, felt=()):
        for name, quakes in (("gempaterkini", latest), ("gempadirasakan", felt)):
            internet.answers[name] = json.dumps({"Infogempa": {"gempa": list(quakes)}}).encode()

    def test_one_broken_earthquake_is_skipped_and_the_others_are_kept(self):
        no_depth = quake(2)
        del no_depth["Kedalaman"]
        self.feeds([quake(1), no_depth, quake(3, Magnitude=None), quake(4, Coordinates="?"), quake(5, Wilayah=None)])
        self.intel.fetch_quakes()
        self.assertEqual(self.store.q("SELECT lat, place FROM quakes ORDER BY ts"), [(-6.1, "Laut"), (-6.5, None)])
        self.assertEqual(self.pulse.digest(0, time.time())["outside"]["quakes"], [])            # one without a place is no fault

    def test_a_feed_that_cannot_be_read_at_all_is_an_error(self):
        self.feeds([{"new": "format"}])
        with self.assertRaises(ValueError):
            self.intel.fetch_quakes()

    def test_who_felt_it_stays_known(self):
        self.feeds([quake(1)], [quake(1, Dirasakan="III Bogor")])
        self.intel.fetch_quakes()
        self.feeds([quake(1, Magnitude="5.3")])
        self.intel.fetch_quakes()
        self.assertEqual(self.store.q("SELECT mag, felt FROM quakes"), [(5.3, "III Bogor")])


class Presence(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()
        self.addr = "192.0.2.7:41641"
        self.patch(homeintel.subprocess, run=mock.Mock(side_effect=self.tailscale))

    def tailscale(self, command, **_):
        self.assertEqual(command[0], "tailscale")
        peer = {"HostName": "phone", "OS": "iOS", "Online": True, "CurAddr": self.addr, "LastSeen": ""}
        return types.SimpleNamespace(stdout=json.dumps({"Peer": {"a": peer}}))

    def test_nobody_leaves_the_house_while_the_router_is_not_known_yet(self):
        self.intel.presence["state"] = "home"
        self.intel.check_presence()
        homeintel.subprocess.run.assert_not_called()
        self.assertEqual((self.intel.presence["state"], self.store.q("SELECT * FROM presence")), ("home", []))

    def test_home_is_the_network_of_the_router(self):
        self.mon.gateway = "192.0.2.1"
        for self.addr, place in (("192.0.2.7:41641", "home"), ("198.51.100.7:41641", "away")):
            self.intel.check_presence()
            self.assertEqual((self.intel.presence["device"], self.intel.presence["state"]), ("phone", place))


class Alerts(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()
        internet.answers["ntfy.sh"] = b"{}"

    def note(self, label):
        self.store.q("INSERT OR REPLACE INTO reports(day, created, body) VALUES (?,?,?)", (label, time.time(), '{"summary": "tenang"}'))
        self.intel.check_alerts()

    def test_only_the_note_of_a_day_is_pushed_and_only_once(self):
        for label in ("month:2026-03", "all:2026-03-02", "live:2026-03-02 10:00"):
            self.note(label)
        self.assertEqual(self.store.q("SELECT * FROM alerts"), [])
        self.note("day:2026-03-01")
        self.note("day:2026-03-01")
        self.assertEqual(self.store.q("SELECT title, body, sent FROM alerts"), [("Uranium daily note 2026-03-01", "tenang", 1)])

    def test_the_topic_is_one_part_of_the_address_whatever_is_in_it(self):
        self.store.set_setting("ntfy_topic", "a/b?c#d")
        self.intel.notify("test", "Title", "body", force=True)
        self.assertEqual(internet.asked, ["https://ntfy.sh/a%2Fb%3Fc%23d"])


if __name__ == "__main__":
    unittest.main()
