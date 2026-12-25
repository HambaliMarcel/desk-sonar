"""The Sewa page: what it saves, what it sends, and what it shows about the unit."""
import json
import shutil
import sqlite3
import threading
import unittest
from contextlib import closing
from unittest import mock

import support
from support import internet

import costpage
import sewa


class Page(support.WithServer):
    def setUp(self):
        super().setUp()
        with sewa._db() as c:
            c.execute("INSERT INTO leads(jid, name, phone, first_ts, last_in_ts, cost_usd) VALUES ('a@lid', 'Sari', '62812', 1, 2, 0.5)")
            c.execute("INSERT INTO msgs VALUES ('a@lid', 2, 'prospect', 'halo')")

    def rows(self, sql):
        with sewa._db() as c:
            return c.execute(sql).fetchall()

    def post(self, path, body):
        return self.ask("POST", "/api/sewa/" + path, body)

    def test_the_page_gets_its_leads(self):
        status, d = self.ask("GET", "/api/sewa")
        self.assertEqual((status, d["leads"][0]["name"], d["leads"][0]["waiting"], d["settings"]), (200, "Sari", True, {"instruction": "", "bot_on": True}))
        self.assertEqual(self.ask("GET", "/api/sewa/lead?jid=a%40lid")[1]["msgs"][0]["text"], "halo")
        self.assertEqual(self.ask("GET", "/api/sewa/lead?jid=nobody")[0], 404)

    def test_only_true_or_false_switches_the_admin(self):
        for wrong in ("false", 0, None, "1"):
            self.assertEqual(self.post("settings", {"bot_on": wrong})[0], 400, wrong)
        self.assertEqual(self.rows("SELECT * FROM settings"), [])
        self.assertEqual(self.post("settings", {"bot_on": False})[0], 200)
        self.assertFalse(self.ask("GET", "/api/sewa")[1]["settings"]["bot_on"])

    def test_null_is_an_empty_text(self):
        self.post("lead", {"jid": "a@lid", "instruction": "tanya tanggal", "note": "teman"})
        self.post("lead", {"jid": "a@lid", "instruction": None, "note": None})
        self.post("settings", {"instruction": None})
        self.assertEqual(self.rows("SELECT instruction, note FROM leads"), [("", "")])
        self.assertEqual(self.rows("SELECT v FROM settings"), [("",)])

    def test_saving_the_same_text_again_leaves_no_trail(self):
        for _ in range(2):
            self.post("lead", {"jid": "a@lid", "instruction": " tanya tanggal ", "note": "teman"})
        self.assertEqual(self.rows("SELECT who, what FROM trail"), [("Pemilik", "catatan diubah"), ("Pemilik", "arahan untuk chat ini: tanya tanggal")])

    def test_unblocking_forgives_the_strikes(self):
        with sewa._db() as c:
            c.execute("UPDATE leads SET strikes=2, blocked_until=99")
        self.post("lead", {"jid": "a@lid", "status": "active", "stage": "hot"})
        self.assertEqual(self.rows("SELECT strikes, blocked_until, stage, stage_lock FROM leads"), [(0, None, "hot", 1)])

    def test_a_booking_is_added_and_deleted_once(self):
        self.assertEqual(self.post("booking", {"start": "2027-01-02", "end": "2027-01-05"})[1]["clash"], [])
        self.assertEqual(len(self.post("booking", {"start": "2027-01-04", "end": "2027-01-06", "note": None})[1]["clash"]), 1)
        for bad in ({"start": "2027-01-05", "end": "2027-01-02"}, {"start": "soon", "end": None}, {"action": "delete", "id": "x"}, {"action": "delete"},
                    {"action": "delete", "id": [1]}, {"action": "delete", "id": 9}):
            self.assertEqual(self.post("booking", bad)[0], 400, bad)
        self.assertEqual(self.post("booking", {"action": "delete", "id": 1})[0], 200)
        self.assertEqual(self.rows("SELECT id FROM bookings"), [(2,)])

    def test_the_ai_cost_uses_the_rate_of_the_cost_page(self):
        self.assertEqual(self.ask("GET", "/api/sewa")[1]["cost_idr"], 8250)
        costpage.LAST.write_text('{"fx": {"rate": 18000}}', encoding="utf-8")
        self.assertEqual(self.ask("GET", "/api/sewa")[1]["cost_idr"], 9000)

    def test_a_message_that_arrives_meanwhile_shows_at_the_next_poll(self):
        def arrives():
            with sewa._db() as c:
                c.execute("INSERT INTO msgs VALUES ('a@lid', 3, 'prospect', 'masih ada?')")
        with mock.patch.object(costpage, "last", arrives):
            rev = self.ask("GET", "/api/sewa")[1]["rev"]
        self.assertNotEqual(self.ask("GET", "/api/sewa/rev")[1]["rev"], rev)

    def test_an_owner_message_goes_out_and_is_logged(self):
        sewa.TOKEN.write_text("t", encoding="utf-8")
        internet.answers["127.0.0.1:3000/send"] = b'{"success": true}'
        self.assertEqual(self.post("send", {"jid": "a@lid", "text": " masih "}), (200, {"ok": True, "error": None}))
        self.assertEqual(self.rows("SELECT role, text FROM msgs ORDER BY ts DESC LIMIT 1"), [("owner", "masih")])

    def test_a_message_that_was_not_sent_is_not_shown_as_sent(self):
        status, r = self.post("send", {"jid": "a@lid", "text": "masih"})             # no bridge token here
        self.assertEqual((status, r["ok"]), (200, False))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM msgs"), [(1,)])
        for bad in ({"jid": "a@lid", "text": None}, {"jid": "nobody", "text": "x"}, {"jid": "a@lid", "text": "x" * 3001}, {"jid": ["a@lid"], "text": "x"}):
            self.assertEqual(self.post("send", bad)[0], 400)


class Files(support.Case):
    def test_the_plugin_may_add_a_column_at_the_same_moment(self):
        sewa.overview()
        with closing(sqlite3.connect(sewa.DB, isolation_level=None, check_same_thread=False)) as plugin:
            for col in ("note", "hidden"):                           # an older database
                plugin.execute(f"ALTER TABLE leads DROP COLUMN {col}")
            plugin.execute("BEGIN IMMEDIATE")
            plugin.execute("ALTER TABLE leads ADD COLUMN note TEXT")
            later = threading.Timer(0.3, plugin.execute, ("COMMIT",))
            later.start()
            self.assertEqual(sewa.overview()["leads"], [])
            later.join()

    def test_an_error_takes_the_whole_change_back(self):
        with self.assertRaises(ZeroDivisionError), sewa._db() as c:
            c.execute("INSERT INTO leads(jid) VALUES ('b')")
            1 / 0
        self.assertEqual(sewa.overview()["leads"], [])

    def test_the_unit_comes_from_the_settings_file(self):
        self.assertEqual(sewa._unit()["name"], "sewa.json belum diisi")
        shutil.copy(support.ROOT / "hermes/profiles/sewa/sewa.example.json", sewa.SETTINGS)
        unit = sewa._unit()
        self.assertTrue(all(unit.values()), unit)
        self.assertEqual(unit["bot"], json.loads(sewa.SETTINGS.read_text(encoding="utf-8"))["bot"])


if __name__ == "__main__":
    unittest.main()
