"""The Talk page: messages and files arrive whole, the token holds, and the status line tells the truth."""
import json
import os
import socket
import sqlite3
import time
import unittest

import support

import bridge


class Messages(support.WithServer):
    def setUp(self):
        super().setUp()
        self.token = bridge._token()

    def say(self, body, path="/api/bridge/send"):
        return self.ask("POST", path, body, X_Token=self.token)

    def test_a_message_with_odd_line_breaks_is_read_back_whole(self):
        text = "one\u2028two\u2029three\u0085four\nfive"
        self.assertEqual(self.say({"text": text})[0], 200)
        self.assertEqual([m["text"] for m in bridge._read()], [text])

    def test_a_null_text_is_no_message(self):
        self.assertEqual(self.say({"text": None})[0], 400)
        self.assertEqual(self.say({"text": None}, "/api/bridge/status")[0], 200)
        self.assertEqual(bridge._note["text"], "")
        self.assertEqual(bridge._read(), [])

    def test_a_file_without_text_is_a_message(self):
        _, meta = self.upload(b"abc", "a.png")
        self.assertEqual(self.say({"text": None, "files": [meta["id"], 7, "nope"]})[0], 200)
        self.assertEqual((bridge._read()[0]["text"], len(bridge._read()[0]["files"])), ("", 1))

    def test_an_answer_is_marked_seen_only_with_a_message_number(self):
        self.say({"text": "hello"})
        self.assertEqual(self.say({"seq": 1}, "/api/bridge/ack")[0], 200)
        self.assertIn(1, bridge._acks)
        for bad in (None, "x", "-1", [1]):
            self.assertEqual(self.say({"seq": bad}, "/api/bridge/ack")[0], 400, bad)

    def upload(self, content, name, **headers):
        return self.ask("POST", f"/api/bridge/upload?name={name}", content, X_Token=self.token, **headers)

    def test_a_file_may_have_any_name(self):
        for name in ("meta.json", "META.JSON", "nul.png", "COM1", "con .txt", "photo.jpg"):
            status, meta = self.upload(b"the content", name.replace(" ", "%20"))
            self.assertEqual(status, 200, name)
            self.assertEqual(self.ask("GET", meta["url"].replace(" ", "%20")), (200, b"the content"), name)
        self.assertEqual(bridge._safe_name("context.txt"), "context.txt")
        self.assertEqual(bridge._safe_name("..\\..\\con"), "_con")

    def test_an_upload_that_is_cut_short_leaves_nothing(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(f"POST /api/bridge/upload?name=a.png HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nX-Uranium: 1\r\nX-Token: {self.token}\r\n"
                      "Content-Length: 3000000\r\n\r\n".encode() + b"x" * 1_500_000)
            self.assertTrue(support.wait_for(lambda: list(bridge.FILES.glob("*/*"))))
        self.assertTrue(support.wait_for(lambda: not list(bridge.FILES.glob("*"))))

    def test_an_empty_or_huge_upload_is_refused(self):
        self.assertEqual(self.upload(b"", "a.png")[0], 400)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(f"POST /api/bridge/upload HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nX-Uranium: 1\r\nX-Token: {self.token}\r\n"
                      f"Content-Length: {bridge.MAX_FILE + 1}\r\n\r\n".encode())
            self.assertIn(b" 413 ", s.recv(4096))

    def test_a_video_can_be_read_in_parts(self):
        url = self.upload(b"0123456789", "clip.mp4")[1]["url"]
        for asked, status, part in (("bytes=2-4", 206, b"234"), ("bytes=7-", 206, b"789"), ("bytes=-3", 206, b"789"), ("bytes=99-", 416, b""),
                                    ("bytes=-", 200, b"0123456789")):
            self.assertEqual(self.ask("GET", url, Range=asked), (status, part), asked)

    def test_a_page_can_never_run_from_an_upload(self):
        meta = self.upload(b"<script>1</script>", "x.html")[1]
        self.ask("GET", meta["url"])
        self.assertEqual(self.headers["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", self.headers["Content-Disposition"])
        self.assertIn("sandbox", self.headers["Content-Security-Policy"])

    def test_wrong_tokens_lock_out_the_address_the_tunnel_saw(self):
        def guess(claimed, token="wrong"):
            return self.ask("GET", "/api/bridge/session", X_Token=token, X_Forwarded_For=claimed)[0]
        for i in range(bridge.MAX_FAILS):
            self.assertEqual(guess(f"10.0.0.{i}, 100.64.0.9"), 403)          # another claim each time, the same phone
        self.assertEqual(guess("10.9.9.9, 100.64.0.9", self.token), 403)
        self.assertEqual(guess("100.64.0.10", self.token), 200)
        bridge._fails["100.64.0.9"] = (bridge.MAX_FAILS, time.time() - bridge.LOCKOUT_S - 1)
        self.assertEqual(guess("100.64.0.9", self.token), 200)
        self.assertEqual(bridge._fails, {})


class Status(support.Case):
    """What the agent is doing, from the chat's transcript (is a turn open?) and Cursor's database (what runs?)."""
    CHAT = "0a1b2c3d-chat"

    def setUp(self):
        super().setUp()
        self.patch(bridge, _st={"key": None, "open": None, "turn_since": 0.0, "step_since": 0.0}, _bgc={"t": 0.0, "v": ([], None)},
                   _dbc={"cid": None, "created": {}, "t": 0.0, "v": None}, _note={"text": "", "ts": 0.0})

    def transcript(self, *records, age=5):
        p = bridge.TRANSCRIPTS / "x" / f"{self.CHAT}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        os.utime(p, (time.time() - age,) * 2)

    def database(self, *bubbles):
        """(name, status, text, age in seconds) of each step."""
        db = sqlite3.connect(bridge.CURSOR_DB)
        db.execute("CREATE TABLE cursorDiskKV(key TEXT, value TEXT)")
        for i, (name, status, text, age) in enumerate(bubbles):
            at = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - age))
            step = {"createdAt": at, "text": text, "toolFormerData": {"name": name, "status": status, "params": "{}"}}
            db.execute("INSERT INTO cursorDiskKV VALUES (?,?)", (f"bubbleId:{self.CHAT}:{i}", json.dumps(step)))
        db.commit()
        db.close()

    def state(self):
        s = bridge.agent_status()
        return s["state"], s["label"]

    ASKED = {"role": "user", "message": {"content": []}}

    def test_no_chat_is_idle(self):
        self.assertEqual(self.state(), ("idle", ""))

    def test_a_finished_turn_is_idle(self):
        self.transcript(self.ASKED, {"type": "turn_ended"})
        self.assertEqual(self.state(), ("idle", ""))

    def test_a_running_step_is_named(self):
        self.transcript(self.ASKED)
        self.database(("read_file", "completed", "", 30), ("codebase_search", "loading", "", 3))
        self.assertEqual(self.state(), ("tool", "Searching the code"))

    def test_an_answer_being_written(self):
        self.transcript(self.ASKED)
        self.database((None, None, "Here is", 4))
        self.assertEqual(self.state(), ("writing", "Writing the answer"))

    def test_without_the_database_it_does_not_guess(self):
        self.transcript(self.ASKED)
        self.assertEqual(self.state(), ("thinking", "Working"))

    def test_a_turn_without_activity_for_twenty_minutes_is_over(self):
        self.transcript(self.ASKED, age=bridge.STALE_S + 60)
        self.assertEqual(self.state(), ("idle", ""))
        bridge._dbc.update(cid=None)
        self.database(("read_file", "completed", "", bridge.STALE_S + 30))
        self.assertEqual(self.state(), ("idle", ""))

    def test_a_long_step_that_still_runs_is_not_over(self):
        self.transcript(self.ASKED, age=bridge.STALE_S + 60)
        self.database(("run_terminal_command_v2", "loading", "", bridge.STALE_S + 30))
        self.assertEqual(self.state()[0], "tool")

    def test_the_transcript_keeps_a_message_with_odd_line_breaks(self):
        self.transcript({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>a\u2028b</user_query>"}]}})
        with open(bridge.TRANSCRIPTS / "x" / f"{self.CHAT}.jsonl", "a", encoding="utf-8") as f:
            f.write("\n" + json.dumps({"role": "user", "message": {"content": [{"type": "text", "text": "<user_query>c\u2028d</user_query>"}]}}, ensure_ascii=False))
        self.assertEqual([i["text"] for i in bridge.mirror()["items"]], ["a\u2028b", "c\u2028d"])


if __name__ == "__main__":
    unittest.main()
