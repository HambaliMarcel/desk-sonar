"""The gate every request passes, the numbers it carries, and the addresses that cost money."""
import http.server
import os
import socket
import threading
import time
import unittest
from unittest import mock

import support

import analysis
import costpage
import gateway
import patterns
import pcmon
import web

SPEND_OR_CHANGE = ("/api/analyze_now", "/api/pulse/run", "/api/notes/run?scope=day", "/debug/simulate", "/api/settings?wave_action=media",
                   "/api/sound/settings?on=0", "/api/net/speedtest", "/api/intel/test", "/api/net/geo", "/api/cost/run")


class Gate(support.WithServer):
    def test_the_pages_load(self):
        for path in (*web.PAGES, "/skin.css"):
            status, body = self.ask("GET", path, X_Uranium=None)
            self.assertEqual(status, 200, path)
            self.assertGreater(len(body), 1000)
        self.assertEqual(self.ask("GET", "/api/summary", X_Uranium=None)[0], 200)

    def test_a_name_that_is_not_listed_is_refused(self):
        for host in ("evil.example", f"evil.example:{self.port}", "", "127.0.0.1.evil.example", "[", "localhost.evil.example:8740",
                     "desk.tail12ab.ts.net.evil.example", "desk.tail12ab.ts.net@evil.example", "ts.net"):
            for method, path in (("GET", "/"), ("GET", "/api/summary"), ("GET", "/stream"), ("POST", "/api/settings?wave_action=media"),
                                 ("GET", "/workshop/app.js"), ("DELETE", "/workshop/api/item/x")):
                status, answer = self.ask(method, path, Host=host)
                self.assertEqual(status, 403, (host, path))
                self.assertIn("DESK_SONAR_HOSTS", answer["error"])
        self.assertEqual(self.store.setting("wave_action", "off"), "off")

    def test_this_pc_is_known_by_its_own_names(self):
        for host in ("localhost", f"localhost:{self.port}", "127.0.0.1", "[::1]:8740", "LOCALHOST", "desk.tail12ab.ts.net", "desk.tail12ab.ts.net:8443"):
            self.assertEqual(self.ask("GET", "/api/summary", Host=host)[0], 200, host)

    def test_names_from_the_environment_or_the_env_file_are_let_in(self):
        with mock.patch.dict(os.environ, DESK_SONAR_HOSTS="Desk.example, phone.example ,"):
            self.assertEqual(web.more_hosts(), {"desk.example", "phone.example"})
        analysis.ENV.write_text("DESK_SONAR_HOSTS=other.example\n", encoding="utf-8")
        self.assertEqual(web.more_hosts(), {"other.example"})
        self.patch(self.server.RequestHandlerClass, hosts=web.more_hosts())
        self.assertEqual(self.ask("GET", "/", Host="other.example")[0], 200)
        self.assertEqual(self.ask("POST", "/api/settings?wave_action=media", Host="other.example", Origin="https://other.example")[0], 200)

    def test_a_post_needs_the_header(self):
        for value in (None, "", "0", "yes"):
            self.assertEqual(self.ask("POST", "/api/settings?wave_action=media", X_Uranium=value)[0], 403)
        self.assertEqual(self.store.setting("wave_action", "off"), "off")
        self.assertEqual(self.ask("POST", "/api/settings?wave_action=media")[0], 200)
        self.assertEqual(self.store.setting("wave_action"), "media")

    def test_listening_is_switched_off_and_on(self):
        for on in (False, True):
            self.assertEqual(self.ask("POST", f"/api/sound/settings?on={int(on)}"), (200, {"on": on}))
            self.assertEqual(self.store.setting("asr"), "on" if on else "off")
        self.assertEqual(self.ask("POST", "/api/sound/settings?on=maybe")[0], 400)
        self.assertEqual(self.store.setting("asr"), "on")

    def test_a_post_from_another_website_is_refused(self):
        here = f"http://127.0.0.1:{self.port}"
        for origin in ("https://evil.example", "null", "http://127.0.0.1:1", f"http://localhost:{self.port}", "http://["):
            self.assertEqual(self.ask("POST", "/api/settings?wave_action=media", Origin=origin)[0], 403, origin)
        self.assertEqual(self.ask("POST", "/api/settings?wave_action=media", Origin=here)[0], 200)

    def test_nothing_that_spends_or_changes_answers_a_get(self):
        for path in SPEND_OR_CHANGE:
            self.assertEqual(self.ask("GET", path)[0], 405, path)
        self.assertEqual(self.engine.sim_until, 0)

    def test_an_unknown_address_is_a_404(self):
        for method, path in (("GET", "/api/analyze"), ("GET", "/api/audio"), ("POST", "/nothing"), ("GET", "/../web.py"), ("GET", "/api/bridge/f/../web.py"),
                             ("DELETE", "/api/settings"), ("GET", "/workshop/"), ("GET", "/other/app.js")):
            self.assertEqual(self.ask(method, path)[0], 404, path)


class OtherService(support.WithServer):
    """/workshop/... is answered by another service; tests/test_gateway.py has the rest."""
    def setUp(self):
        super().setUp()
        got = self.got = []

        class Workshop(http.server.BaseHTTPRequestHandler):
            def answer(self):
                got.append((self.command, self.path, self.rfile.read(int(self.headers.get("Content-Length") or 0))))
                self.send_response(200); self.send_header("Content-Type", "image/webp"); self.end_headers(); self.wfile.write(b"picture" * 9000)
            do_GET = do_POST = do_PATCH = do_DELETE = answer

            def log_message(self, *_):
                pass
        there = web.Site(("127.0.0.1", 0), Workshop)
        threading.Thread(target=there.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(lambda: (there.shutdown(), there.server_close()))
        gateway.SERVICES["workshop"] = there.server_port

    def test_a_change_passes_the_same_gate_as_everywhere(self):
        for method in ("POST", "PATCH", "DELETE"):
            for wrong in ({"X_Uranium": None}, {"Origin": "https://evil.example"}, {"Host": "evil.example"}):
                self.assertEqual(self.ask(method, "/workshop/api/item/x", {"a": 1}, **wrong)[0], 403, (method, wrong))
        self.assertEqual(self.got, [])
        for method in ("POST", "PATCH", "DELETE"):
            self.assertEqual(self.ask(method, "/workshop/api/item/x", {"a": 1}, Origin=f"http://127.0.0.1:{self.port}")[0], 200)
        self.assertEqual(self.got, [(m, "/api/item/x", b'{"a": 1}') for m in ("POST", "PATCH", "DELETE")])

    def test_a_photo_arrives_whole(self):
        photo = os.urandom(5_000_000)
        self.assertEqual(self.ask("POST", "/workshop/api/photo", photo)[0], 200)
        self.assertEqual(self.got[0][2], photo)

    def test_a_photo_that_is_cut_short_is_not_passed_on(self):
        for sent, promised in (b"half", 100), (b"half" * 10_000, 90_000):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
                s.sendall(f"POST /workshop/api/photo HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Uranium: 1\r\nContent-Length: {promised}\r\n\r\n".encode() + sent)
                s.shutdown(socket.SHUT_WR)
                self.assertEqual(s.recv(100), b"")
        self.assertEqual(self.got, [])

    def test_a_page_full_of_pictures_gets_them_all(self):
        answers, asks = [], [threading.Thread(target=lambda: answers.append(self.ask("GET", "/workshop/p.webp", X_Uranium=None))) for _ in range(60)]
        for a in asks:
            a.start()
        for a in asks:
            a.join()
        self.assertEqual(answers, [(200, b"picture" * 9000)] * 60)


class Input(support.WithServer):
    NUMBERS = (("GET", "/api/timeline?hours="), ("GET", "/api/waterfall?minutes="), ("GET", "/api/anomalies?days="), ("GET", "/api/anomalies?offset="),
               ("GET", "/api/events?before="), ("GET", "/api/sig?id="), ("GET", "/api/sound?hours="), ("GET", "/api/pulse?limit="),
               ("GET", "/api/pulse?before="), ("GET", "/api/pc/timeline?hours="), ("GET", "/api/pc/procs?hours="), ("GET", "/api/net/timeline?hours="),
               ("POST", "/debug/simulate?seconds="), ("POST", "/debug/simulate?shift="), ("POST", "/api/pulse/settings?cap="),
               ("POST", "/api/analyze_now?hours="), ("POST", "/api/cost/balance?usd="), ("POST", "/api/pc/settings?tariff_rp="))

    def test_a_bad_number_is_a_400_with_a_reason(self):
        for method, path in self.NUMBERS:
            for bad in ("abc", "nan", "-inf", "1e999", "0x10"):
                status, answer = self.ask(method, path + bad)
                self.assertEqual(status, 400, path + bad)
                self.assertTrue(answer["error"], path + bad)
        self.assertEqual(self.faults(), [])

    def test_numbers_out_of_range_are_brought_back_in(self):
        for path in ("/api/timeline?hours=-5", "/api/timeline?hours=1e12", "/api/waterfall?minutes=99999", "/api/events?limit=0", "/api/sound?hours=0"):
            self.assertEqual(self.ask("GET", path)[0], 200, path)

    def test_an_amount_out_of_range_is_refused_and_not_saved(self):
        for path in ("/api/pulse/settings?cap=-1", "/api/pulse/settings?cap=20001", "/api/cost/balance?usd=-3"):
            self.assertEqual(self.ask("POST", path)[0], 400, path)
        self.assertEqual(self.pulse.cap(), 1500)
        self.assertFalse(costpage.LAST.exists())

    def test_one_bad_power_setting_saves_none_of_them(self):
        for bad in ("psu_eff=0", "psu_eff=1.2", "overhead_w=-1", "speedtest_min=2", "extra_w="):
            self.assertEqual(self.ask("POST", f"/api/pc/settings?tariff_rp=1700&{bad}")[0], 400 if bad != "extra_w=" else 200, bad)
            self.assertEqual(self.store.setting("tariff_rp"), "1352" if bad != "extra_w=" else "1700", bad)
        self.assertEqual(self.ask("POST", "/api/pc/settings?tariff_rp=1444.7&tariff_label=R-1&speedtest_min=0")[0], 200)
        self.assertEqual(pcmon.cfg(self.store, "tariff_rp"), 1444.7)

    def test_a_setting_that_was_saved_broken_falls_back_to_the_default(self):
        for broken in ("nan", "", "inf", "-4", "Rp1352"):
            self.store.set_setting("psu_eff", broken)
            self.store.set_setting("tariff_rp", broken)
            self.assertEqual((pcmon.cfg(self.store, "psu_eff"), pcmon.cfg(self.store, "tariff_rp")), (0.85, 1352), broken)

    def test_a_body_must_be_a_json_object_of_normal_size(self):
        for body in ("no", "[1]", "null", "{", '"x"'):
            self.assertEqual(self.ask("POST", "/api/net/pin", body)[0], 400, body)
        self.assertEqual(self.ask("POST", "/api/net/pin", "x" * (web.MAX_BODY + 1))[0], 413)

    def test_a_negative_length_does_not_hold_the_connection(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(f"POST /api/net/pin HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nX-Uranium: 1\r\nContent-Length: -1\r\n\r\n".encode())
            self.assertIn(b" 400 ", s.recv(4096))

    def test_the_pin_takes_coordinates_in_the_body_only(self):
        with mock.patch.object(self.mon, "pin", return_value={"lat": 1}) as pin:
            self.assertEqual(self.ask("POST", "/api/net/pin", {"lat": -6.2, "lon": 106.8, "label": "desk"}), (200, {"lat": 1}))
            pin.assert_called_once_with(-6.2, 106.8, "desk")
            for bad in ({}, {"lat": 91, "lon": 0}, {"lat": "1", "lon": 2}, {"lat": None, "lon": None}, {"lat": float("nan"), "lon": 0}):
                self.assertEqual(self.ask("POST", "/api/net/pin", bad)[0], 400, bad)
            self.assertEqual(pin.call_count, 1)
            self.ask("POST", "/api/net/pin", {"clear": True})
            pin.assert_called_with(None, None)

    def test_a_fault_inside_is_answered_and_logged(self):
        with mock.patch.object(web, "api_summary", side_effect=KeyError("x")):
            self.assertEqual(self.ask("GET", "/api/summary"), (500, {"error": "KeyError('x')"}))
        self.assertIn("GET /api/summary failed", self.faults()[0])


class Paid(support.WithServer):
    NOTE = {"summary": "ok", "_meta": {"input_tokens": 1, "output_tokens": 1, "cost_idr": 3}}

    def test_clicks_at_the_same_moment_pay_once(self):
        with mock.patch.object(analysis, "analyze_recent", return_value=self.NOTE) as analyse:
            answers, clicks = [], [threading.Thread(target=lambda: answers.append(self.ask("POST", "/api/analyze_now?hours=24")[1])) for _ in range(6)]
            for c in clicks:
                c.start()
            for c in clicks:
                c.join()
        self.assertEqual(analyse.call_count, 1)
        self.assertEqual(sum("skipped" in a for a in answers), 5)

    def test_after_the_pause_it_runs_again(self):
        with mock.patch.object(patterns, "write_note", return_value=self.NOTE) as write:
            self.assertNotIn("skipped", self.ask("POST", "/api/notes/run?scope=month")[1])
            self.assertIn("skipped", self.ask("POST", "/api/notes/run?scope=month")[1])
            self.server.RequestHandlerClass.paid_at = time.time() - 61
            self.assertNotIn("skipped", self.ask("POST", "/api/notes/run?scope=day")[1])
        self.assertEqual([c.args[1:] for c in write.call_args_list], [("month", None), ("day", time.strftime("%Y-%m-%d"))])

    def test_a_day_cannot_be_chosen_by_hand(self):
        with mock.patch.object(patterns, "write_note", return_value=self.NOTE) as write:
            self.ask("POST", "/api/notes/run?scope=day&key=2026-11-01")
        self.assertEqual(write.call_args.args[2], time.strftime("%Y-%m-%d"))

    def test_a_note_that_fails_says_why(self):
        with mock.patch.object(analysis, "analyze_recent", side_effect=RuntimeError("no answer")):
            self.assertEqual(self.ask("POST", "/api/analyze_now"), (200, {"error": "RuntimeError('no answer')"}))


class Answers(support.WithServer):
    def test_cost_is_empty_before_the_first_scan(self):
        self.assertEqual(self.ask("GET", "/api/cost"), (200, {}))

    def test_a_long_answer_is_packed_for_the_phone(self):
        self.mon.sensors = [{"id": "x" * 50, "hw": "", "group": "", "name": "", "value": "1", "min": "", "max": ""}] * 100
        status, body = self.ask("GET", "/api/pc/sensors", Accept_Encoding="gzip")
        self.assertEqual(self.headers["Content-Encoding"], "gzip")
        self.assertEqual(len(body["sensors"]), 100)

    def test_the_live_stream_sends_what_the_engine_says_and_lets_go(self):
        subs = self.engine.subs
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s, s.makefile("rb") as f:
            s.sendall(f"GET /stream HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n\r\n".encode())
            while f.readline().strip():
                pass
            self.assertTrue(support.wait_for(lambda: subs))
            subs[0].put('{"t":1}')
            self.assertEqual(f.readline(), b'data: {"t":1}\n')
        self.assertTrue(support.wait_for(lambda: not subs or subs[0].put("still there?")))
        self.assertEqual(self.faults(), [])


if __name__ == "__main__":
    unittest.main()
