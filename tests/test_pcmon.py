"""The PC monitor: a fault of the measuring must not look like a fault of the PC or the line."""
import ctypes
import json
import time
import unittest
from unittest import mock

import support
from support import internet, run_loop

import pcmon


def sensors(**values):
    """What LibreHardwareMonitor answers, with only these sensors: id (slashes as _) -> value."""
    leaves = [{"Text": "x", "SensorId": i.replace("_", "/"), "Value": v} for i, v in values.items()]
    return json.dumps({"Text": "Sensor", "Children": [{"Text": "PC", "Children": leaves}]}).encode()


class Ping(support.WithStore):
    rtt, error = 5, 0                       # the answer in ms, or None and what Windows gives as the reason

    def setUp(self):
        super().setUp()
        self.build()
        self.windows = mock.MagicMock()
        self.windows.IcmpCreateFile.return_value = 1
        self.windows.IcmpSendEcho.side_effect = self.echo
        self.patch(pcmon.ctypes, WinDLL=lambda *a, **k: self.windows)

    def echo(self, handle, addr, data, size, opts, buf, buf_size, timeout):
        ctypes.set_last_error(self.error)
        if self.rtt is None:
            return 0
        ctypes.memmove(buf, bytes(pcmon._Reply(addr, 0, self.rtt)), ctypes.sizeof(pcmon._Reply))
        return 1

    def test_a_reply_and_a_lost_reply(self):
        self.assertEqual(pcmon.Pinger().ping("1.1.1.1"), 5.0)
        self.rtt, self.error = None, 11010                           # timed out
        self.assertIsNone(pcmon.Pinger().ping("1.1.1.1"))

    def test_when_windows_cannot_ping_it_is_an_error_and_not_an_outage(self):
        self.rtt, self.error = None, pcmon.Pinger.INVALID_HANDLE
        with self.assertRaises(OSError):
            pcmon.Pinger().ping("1.1.1.1")
        self.windows.IcmpCreateFile.return_value = ctypes.c_void_p(-1).value
        with self.assertRaises(OSError):
            pcmon.Pinger()
        run_loop(self.mon._fast_loop)
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM ping"), [(0,)])
        self.assertIn("ping: ", self.faults()[0])
        self.assertEqual(self.store.q("SELECT COUNT(*) FROM pc"), [(1,)])                 # the sensors go on

    def test_sensors_that_fail_do_not_stop_the_pings(self):
        with mock.patch.object(self.mon, "_sample", side_effect=RuntimeError("broken")):
            run_loop(self.mon._fast_loop)
        self.assertEqual(self.store.q("SELECT target, rtt FROM ping"), [("1.1.1.1", 5.0), ("8.8.8.8", 5.0)])
        self.assertIn("sensors: ", self.faults()[0])

    def test_the_router_is_looked_for_until_there_is_one(self):
        self.assertNotIn("router", self.mon.targets)
        with mock.patch.object(pcmon, "default_gateway", side_effect=[None, None, "192.0.2.1"]):
            run_loop(self.mon._find_gateway, turns=3)
        self.assertEqual((self.mon.gateway, self.mon.targets["router"]), ("192.0.2.1", "192.0.2.1"))

    def test_the_slowest_of_a_few_replies_is_seen(self):
        now = time.time()
        for n, slowest in ((2, 2), (100, 95)):
            with self.store.tx() as db:
                db.execute("DELETE FROM ping")
                db.executemany("INSERT INTO ping VALUES (?,?,?)", [(now - i, "1.1.1.1", i) for i in range(1, n + 1)])
            self.assertEqual(pcmon.net_summary(self.store, self.mon)["stats"]["1.1.1.1"]["1h"]["p95"], slowest)


class Sensors(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()

    def test_a_broken_setting_does_not_stop_the_measuring(self):
        internet.answers["data.json"] = sensors(_amdcpu_0_power_0="55,0 W")
        for key, bad in (("overhead_w", "abc"), ("psu_eff", "0"), ("extra_w", "nan")):
            self.store.set_setting(key, bad)
        self.mon._sample(1000.0)
        (watts,), = self.store.q("SELECT wall_w FROM pc")
        self.assertAlmostEqual(watts, (55 + 30) / 0.85)

    def test_a_program_scan_that_stops_is_reported_and_started_again(self):
        started = []

        class Scan:
            def __init__(self, *_):
                self.stdout = [["not json"], [], ['[{"name": "a.exe", "cpu": 3, "mb": 10}]']][len(started)]
                started.append(self)

            def end(self):
                return "exit code 1. no memory"

        self.patch(pcmon, Child=Scan)
        run_loop(self.mon._proc_loop, turns=3)
        self.assertEqual(len(started), 3)
        self.assertIn("JSONDecodeError", self.faults()[0])
        self.assertIn("no memory", self.faults()[1])
        self.assertEqual(self.store.q("SELECT name, cpu FROM procs"), [("a.exe", 3.0)])


class SpeedTest(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()

    def last_test(self, minutes_ago):
        self.store.db.execute("INSERT INTO speed (ts, err) VALUES (?, 'offline')", (time.time() - minutes_ago * 60,))

    def test_it_is_due_once_the_interval_is_over(self):
        self.assertTrue(self.mon.speed_due())                          # never tested
        self.last_test(minutes_ago=30)
        self.assertFalse(self.mon.speed_due())                         # also right after a restart, and also when it failed
        self.store.set_setting("speedtest_min", "15")
        self.assertTrue(self.mon.speed_due())                          # a new interval counts at once
        self.store.set_setting("speedtest_min", "0")
        self.assertFalse(self.mon.speed_due())

    def test_a_fault_does_not_end_the_automatic_tests(self):
        with mock.patch.object(self.mon, "run_speedtest", side_effect=RuntimeError("broken")) as test:
            run_loop(self.mon._speed_loop, turns=3)
        self.assertEqual(test.call_count, 2)
        self.assertIn("speed test loop: ", self.faults()[0])


if __name__ == "__main__":
    unittest.main()
