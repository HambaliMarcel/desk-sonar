"""Speech in the room -> text, locally. The audio itself is never written anywhere.

The sonar mic (48 kHz) is resampled to 16 kHz in memory and handed to a child process in 20 s chunks over a
pipe. The child runs faster-whisper (int8, CPU, below-normal priority) with its built-in Silero VAD, so
silence costs almost nothing and only speech is decoded. Only the text lands in the `speech` table (a few
KB a day); the pulse notes read it. The owner asked for this (2026-11-01): transcripts may go to the AI
notes, but no audio files and no growing disk use.

Run as `python transcribe.py --worker` only from Ears; it reads chunks on stdin and prints JSON lines.
"""
import json, os, struct, subprocess, sys, threading, time
from collections import deque
from pathlib import Path

import numpy as np

ASR_SR = 16000
CHUNK_S = 20                 # seconds per chunk handed to the child; a word cut at the edge is accepted
MAX_BACKLOG = 3              # chunks waiting while the child is busy; older ones are dropped, never queued on disk
MODEL = "small"              # 15 s of speech in ~4 s on 4 threads of the Ryzen 5 7500F (benchmarked 2026-11-01)
LANG = "id"                  # Indonesian with English mixed in; auto-detect picked English for Indonesian speech
THREADS = 4
# Whisper invents these on noise/silence; a line that is only one of them is dropped
HALLUCINATIONS = {"terima kasih", "terima kasih telah menonton", "thank you", "thanks for watching", "you",
                  "sampai jumpa", "subscribe", "like and subscribe", "selamat menonton"}


class Ears(threading.Thread):
    def __init__(self, store, sr):
        super().__init__(daemon=True)
        self.store, self.sr = store, sr
        self.raw = deque(maxlen=int(sr * 40 / 1024))       # ~40 s of 1024-sample callback blocks, RAM only
        self.buf = np.zeros(0, np.float32)
        self.backlog = deque()
        self.child, self.busy = None, False
        self.status = {"state": "starting", "chunks": 0, "dropped": 0, "lines": 0, "proc_s": 0.0}
        with store.lock:
            store.db.execute("CREATE TABLE IF NOT EXISTS speech(ts REAL, dur REAL, text TEXT, logprob REAL)")
            store.db.execute("CREATE INDEX IF NOT EXISTS speech_ts ON speech(ts)")

    def on(self):
        return self.store.setting("asr", "on") != "off"

    def feed(self, x):
        """Audio callback: O(1), just keep a reference to a copy of the block."""
        self.raw.append(x.copy())

    # parent side ------------------------------------------------------------
    def run(self):
        import soxr
        rs = soxr.ResampleStream(self.sr, ASR_SR, 1, dtype="float32")
        while True:
            time.sleep(1)
            blocks = []
            while self.raw:
                blocks.append(self.raw.popleft())
            if not self.on():
                self.buf = np.zeros(0, np.float32); self.status["state"] = "off"
                continue
            if blocks:
                self.buf = np.concatenate([self.buf, rs.resample_chunk(np.concatenate(blocks))])
            if len(self.buf) >= CHUNK_S * ASR_SR:
                n = CHUNK_S * ASR_SR
                self.backlog.append((time.time() - len(self.buf) / ASR_SR, self.buf[:n]))
                self.buf = self.buf[n:]
                while len(self.backlog) > MAX_BACKLOG:
                    self.backlog.popleft(); self.status["dropped"] += 1
            if self.backlog and not self.busy:
                self._send(*self.backlog.popleft())

    def _ensure_child(self):
        if self.child and self.child.poll() is None:
            return True
        exe = sys.executable.replace("pythonw.exe", "python.exe")
        try:
            self.child = subprocess.Popen([exe, "-s", str(Path(__file__)), "--worker"], stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
                                          creationflags=0x08000000 | 0x00004000)   # no window, below-normal priority
        except Exception as e:
            self.store.health("warn", f"speech: could not start the transcriber: {e!r}")
            self.status["state"] = "error"; return False
        threading.Thread(target=self._read, args=(self.child,), daemon=True).start()
        self.status["state"] = "loading"
        return True

    def _send(self, t0, x):
        if not self._ensure_child():
            return
        pcm = (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()
        try:
            self.busy = True
            self.child.stdin.write(struct.pack("<dI", t0, len(pcm)) + pcm)
            self.status["chunks"] += 1
        except Exception as e:
            self.busy = False
            self.store.health("warn", f"speech: transcriber pipe broke: {e!r}; restarting it")
            try:
                self.child.kill()
            except Exception:
                pass

    def _read(self, child):
        for line in child.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("ready"):
                self.status["state"] = "listening"
            elif m.get("done"):
                self.busy = False
                self.status["proc_s"] = m["proc_s"]
            elif m.get("text"):
                self.status["lines"] += 1
                with self.store.lock:
                    self.store.db.execute("INSERT INTO speech VALUES (?,?,?,?)", (m["t"], m["dur"], m["text"], m["logprob"]))
        self.busy = False
        self.status["state"] = "restarting"


def worker():
    """Child process: one chunk in on stdin (<double t0><uint32 nbytes><int16 pcm>), JSON lines out."""
    from faster_whisper import WhisperModel
    model = WhisperModel(MODEL, device="cpu", compute_type="int8", cpu_threads=THREADS)
    out = sys.stdout
    out.write(json.dumps({"ready": True}) + "\n"); out.flush()
    inp = sys.stdin.buffer
    last = ("", 0.0)
    while True:
        head = inp.read(12)
        if len(head) < 12:
            return
        t0, n = struct.unpack("<dI", head)
        x = np.frombuffer(inp.read(n), np.int16).astype(np.float32) / 32768
        t = time.time()
        segs, _ = model.transcribe(x, language=LANG, beam_size=1, vad_filter=True, condition_on_previous_text=False,
                                   vad_parameters={"min_silence_duration_ms": 500})
        for s in segs:
            text = s.text.strip()
            key = text.lower().strip(" .!?,")
            if (len(key) < 2 or key in HALLUCINATIONS or s.no_speech_prob > 0.6 or s.avg_logprob < -1.0
                    or s.compression_ratio > 2.4 or (key == last[0] and t0 + s.start - last[1] < 60)):
                continue
            last = (key, t0 + s.start)
            out.write(json.dumps({"t": round(t0 + s.start, 2), "dur": round(s.end - s.start, 2), "text": text,
                                  "logprob": round(s.avg_logprob, 2)}, ensure_ascii=False) + "\n")
        out.write(json.dumps({"done": True, "proc_s": round(time.time() - t, 2)}) + "\n"); out.flush()


if __name__ == "__main__" and "--worker" in sys.argv:
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    sys.stdout.reconfigure(encoding="utf-8")
    worker()
