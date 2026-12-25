"""What the mic heard: labels, text, the child process that finds them, and the echo profile of the room."""
import json
import os
import unittest

import numpy as np

import support
from support import internet

import echo
import transcribe
from child import Child


class Text(support.Case):
    def test_text_made_up_from_noise_is_dropped(self):
        for text, dur, made_up in (("Sampai jumpa di video selanjutnya.", 9, True), ("selamat menikmati", 2, True), ("Allah", 6, True),
                                   ("sampai jumpa besok di kantor", 2, False), ("Terima kasih sudah datang ke rumah", 3, False), ("Oke.", 1.8, False)):
            self.assertEqual(transcribe.invented(text, dur), made_up, text)

    def test_a_label_goes_to_the_group_of_its_whole_words(self):
        for label, group in (("Wind instrument, woodwind instrument", "media"), ("Microwave oven", "household"), ("Thunderstorm", "weather"),
                             ("Growling", "animal"), ("Engine knocking", "machine"), ("Buzzer", "machine"), ("Doorbell", "household"),
                             ("Dog", "animal"), ("Keys jangling", "household"), ("Speech", "person"), ("Birds", "animal"), ("Music for children", "media"), ("Zing", "other")):
            self.assertEqual(transcribe.group_of(label), group, label)

    def test_a_server_that_sends_only_the_text_is_heard(self):
        second = np.zeros(transcribe.ASR_SR, np.float32)
        internet.answers["/inference"] = json.dumps({"text": " halo semua "}).encode()
        self.assertEqual([(s["text"], s["start"], s["end"]) for s in transcribe.Asr().transcribe(second)], [("halo semua", 0.0, 1.0)])
        internet.answers["/inference"] = json.dumps({"text": "a b", "segments": [{"text": "a", "end": 0.4}, {"text": "b", "start": 0.4, "end": 1}]}).encode()
        self.assertEqual([s["text"] for s in transcribe.Asr().transcribe(second)], ["a", "b"])

    def test_without_the_server_there_is_no_text_and_it_says_so(self):
        asr = transcribe.Asr()
        self.assertEqual((asr.transcribe(np.zeros(16000, np.float32)), asr.where), ([], "down"))


class FakeChild:
    def __init__(self, *lines):
        self.stdout, self.stdin = [line if isinstance(line, str) else json.dumps(line) for line in lines], open(os.devnull, "wb")

    def end(self):
        self.stdin.close()
        return "exit code 1. MemoryError"


class Worker(support.WithStore):
    WINDOW = np.linspace(0, 0.5, 30 * transcribe.ASR_SR, dtype=np.float32)

    def setUp(self):
        super().setUp()
        self.build()
        self.ears = self.engine.ears

    def listen(self, *lines):
        self.ears.busy, self.ears.sent, self.ears.sent_x = True, (1000.0, 1030.0), self.WINDOW
        self.ears.child = FakeChild(*lines)
        self.ears._read(self.ears.child)

    def test_a_worker_that_cannot_start_is_reported_and_its_window_is_kept(self):
        self.patch(transcribe, Child=lambda script, *a, **k: Child("no_such_script.py", **k))
        self.ears._send(1000.0, self.WINDOW)
        self.assertTrue(support.wait_for(lambda: not self.ears.busy and self.ears.sent_x is None, 20))
        self.assertIn("no_such_script.py", self.faults()[-1])
        self.assertEqual((len(self.ears.buf), self.ears.buf_t0, self.ears.child), (len(self.WINDOW), 1000.0, None))

    def test_a_worker_that_dies_in_the_middle_keeps_what_it_found_and_the_window(self):
        self.listen({"ready": True}, {"t": 1001, "dur": 1, "text": "halo", "logprob": -0.1})
        self.assertEqual(self.store.q("SELECT text FROM speech"), [("halo",)])
        self.assertIn("MemoryError", self.faults()[0])
        self.assertEqual(len(self.ears.buf), len(self.WINDOW))

    def test_nothing_is_written_down_once_listening_is_off(self):
        self.store.set_setting("asr", "off")
        self.listen({"t": 1001, "dur": 1, "text": "halo", "logprob": -0.1}, {"sound": "Dog", "group": "animal", "t": 1001, "end": 1002, "secs": 1, "score": 0.9},
                    {"done": True, "proc_s": 1, "asr": "gpu"})
        self.assertEqual((self.store.q("SELECT text FROM speech"), self.store.q("SELECT label FROM sounds"), self.faults()), ([], [], []))

    def test_one_broken_line_does_not_end_the_listening(self):
        self.listen("not json", {"text": "no time"}, {"t": 1001, "dur": 1, "text": "halo", "logprob": -0.1}, {"done": True, "proc_s": 1, "asr": "gpu"})
        self.assertEqual(self.store.q("SELECT text FROM speech"), [("halo",)])
        self.assertEqual((len(self.faults()), len(self.ears.buf), self.ears.busy), (2, 0, False))

    def test_a_talk_that_is_not_over_opens_the_next_window(self):
        heard = []
        self.ears.on_chunk = lambda t0, t1: heard.append((t0, t1))
        self.listen({"done": True, "proc_s": 1, "asr": "gpu", "carry_s": 10})
        self.assertEqual((heard, self.ears.buf_t0, len(self.ears.buf)), ([(1000.0, 1020.0)], 1020.0, 10 * transcribe.ASR_SR))
        self.assertEqual(self.faults(), [])

    def test_a_missing_whisper_server_is_said_once(self):
        for where in ("down", "down", "gpu"):
            self.listen({"done": True, "proc_s": 1, "asr": where})
        self.assertEqual([m for m, in self.store.q("SELECT msg FROM health ORDER BY rowid")],
                         ["speech: whisper server not reachable, only sound labels are kept", "speech: whisper server is back"])


class Processes(unittest.TestCase):
    def test_the_first_look_at_the_programs_already_has_their_load(self):
        scan = Child("procscan.py", "60", str(os.getpid()))
        try:
            first = json.loads(scan.stdout.readline())
        finally:
            scan.kill()
            scan.end()
        self.assertGreater(sum(p["cpu"] for p in first), 0)

    def test_a_script_that_fails_leaves_its_last_words(self):
        self.assertIn("exit code 2. ", Child("no_such_script.py").end())


class Echo(support.WithStore):
    def setUp(self):
        super().setUp()
        self.build()
        self.engine.last_glitch = 0
        self.echo = self.engine.echo
        self.echo.snr_db = 30
        self.loud = 1.0
        room = np.exp(-np.arange(4000) / 500)
        self.patch(self.echo, _take=lambda: 1, profile=lambda _: (room, self.loud))

    def after(self, updates):
        for _ in range(updates):
            self.echo._update()
        return self.echo.status

    def test_a_volume_that_was_turned_down_becomes_the_new_normal(self):
        self.assertEqual(self.after(3), "ok")
        self.loud = 0.05                                        # 26 dB lower, still heard clearly
        self.assertIn("muted", self.after(echo.MOVED_N - 1))
        self.assertEqual(self.after(1), "ok")
        self.assertEqual(self.after(5), "ok")

    def test_a_short_dip_keeps_the_old_normal(self):
        self.after(3)
        self.loud = 0.05
        self.after(1)
        self.loud = 1.0
        self.assertEqual(self.after(1), "ok")
        self.assertAlmostEqual(self.echo.direct_db, 0, places=3)


if __name__ == "__main__":
    unittest.main()
