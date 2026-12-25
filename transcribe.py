"""What the room sounds like -> labels and text, locally. The audio itself is never written anywhere.

The sonar mic (48 kHz) is resampled to 16 kHz in memory and handed to a child process in windows of 10 minutes over
a pipe. The child runs YAMNet (AudioSet's 521 sound classes) on every window, which also finds the stretches with
speech; only those go to Whisper (large-v3-turbo on the GPU through the shared whisper.cpp server). Only labels
(`sounds`) and text (`speech`) are stored, a few KB a day; motion events are diagnosed again with the labels, and the
pulse notes read both. The owner asked for this (2026-11-01): transcripts may go to the AI notes, but no audio files
and no growing disk use.

Run as `python transcribe.py --worker` only from Ears; it reads chunks on stdin and prints JSON lines.
"""
import json, os, re, struct, subprocess, sys, threading, time
from collections import deque

import numpy as np

from child import Child

ASR_SR = 16000
# Windows of 10 minutes, so Whisper and the AI see whole conversations (the owner's ask, 2026-11-01). If people are
# still talking when a window ends, the child transcribes up to where that talk began and hands the rest back to open
# the next window; a monologue longer than MAX_CARRY_S is cut anyway. RAM only: 10 min of 16 kHz int16 is ~19 MB.
CHUNK_S = 600
MAX_CARRY_S = 300
MAX_BUF_S = 2400             # if the child stalls, keep at most 40 min of audio waiting, oldest dropped first
GPU_PORT = 8790   # one whisper server for the whole PC, shared with live dictation; not started from here
SPEECHY = ("speech", "conversation", "narration", "babbling", "whispering", "shout", "yell", "singing")
SPEECH_MIN = 0.2             # YAMNet speech score that sends a stretch of audio to Whisper
PIECE_S = 20                 # longest audio in one whisper request (~1.5 s of work on the shared server)
TALK_GAP_S = 8               # pauses shorter than this are still the same conversation
LANG = "id"                  # Indonesian with English mixed in; auto-detect picked English for Indonesian speech
YAMNET = ("zeropointnine/yamnet-onnx", "yamnet.onnx", "yamnet_class_map.csv")   # Google YAMNet, AudioSet 521 classes, 16 MB
YAMNET_REVISION = "ac2ca3bd45d12ec1f19f1144205ea529b4e9dedf"      # these exact files, whatever is uploaded there later
YAM_HOP, YAM_WIN = 0.48, 0.96                  # YAMNet frame step and window, seconds
FRAME_MIN, ROW_MIN = 0.25, 0.35                # score for a frame to count / for a label to be logged at all
# coarse groups by whole words in the AudioSet display name; first match wins, anything else is "other"
GROUPS = (
    ("animal", ("animal", "dog", "bark", "howl", "growling", "cat", "meow", "purr", "hiss", "caterwaul", "bird", "chirp", "tweet",
                "crow", "crowing", "fowl", "rooster", "chicken", "pigeon", "owl", "squawk", "insect", "mosquito", "fly, housefly", "cricket",
                "bee, wasp", "buzz", "frog", "croak", "rodent", "mouse", "livestock", "goat", "cattle")),
    ("media", ("music", "television", "radio", "song", "musical", "instrument", "guitar", "drum", "piano", "video game", "sound effect")),
    ("person", ("speech", "conversation", "narration", "babbling", "laughter", "laugh", "giggle", "chuckle", "baby", "crying", "sigh",
                "cough", "sneeze", "sniff", "breathing", "snoring", "gasp", "footsteps", "walk", "run", "clapping",
                "whistling", "humming", "singing", "shout", "shouting", "yell", "screaming", "bellow", "crowd", "whispering", "chewing", "burping", "hiccup",
                "finger snapping", "children", "child", "groan", "grunt")),
    ("household", ("door", "doorbell", "knock", "slam", "keys", "typing", "keyboard", "drawer", "cupboard", "dishes", "cutlery", "glass",
                   "chink", "water tap", "sink", "toilet", "zipper", "packing", "paper", "rustle", "scissors", "writing",
                   "microwave", "blender", "frying", "chopping", "squeak", "creak", "tap", "thump", "bang", "clatter",
                   "shuffle", "shuffling", "slap", "smash", "crunch", "wood", "plastic", "click", "clicking", "clickety-clack", "tick-tock")),
    ("machine", ("fan", "air conditioning", "engine", "vehicle", "car", "motorcycle", "truck", "bus", "train", "motorboat", "aircraft",
                 "helicopter", "alarm", "beep", "bell", "siren", "ringtone", "telephone", "busy signal", "buzzer", "clock", "printer",
                 "vacuum", "hair dryer", "drill", "hammer", "jackhammer", "sawing", "power tool", "power windows", "hum", "horn",
                 "foghorn", "motor", "mechanisms")),
    ("weather", ("rain", "raindrop", "thunder", "thunderstorm", "wind", "water", "waterfall", "stream", "ocean")),
)
WORDS = [(g, re.compile(r"\b(?:%s)s?\b" % "|".join(map(re.escape, keys)))) for g, keys in GROUPS]
QUIET = {"silence", "white noise", "pink noise", "static", "noise", "inside, small room", "inside, large room or hall",
         "outside, urban or manmade", "outside, rural or natural", "environmental noise", "echo", "reverberation"}


def group_of(label):
    return next((g for g, words in WORDS if words.search(label.lower())), "other")


# Whisper invents these on noise/silence; a line that is only one of them is dropped
HALLUCINATIONS = {"terima kasih", "terima kasih telah menonton", "thank you", "thanks for watching", "you",
                  "sampai jumpa", "subscribe", "like and subscribe", "selamat menonton", "selamat menikmati"}
# ...and video sign-offs in any wording ("Sampai jumpa di video selanjutnya." was half of all lines on 2026-12-24)
SIGN_OFF = re.compile(r"(sampai (jumpa|bertemu)( lagi)? di (video|episode|konten)|(terima ?kasih|makasih)( \w+)? (telah|sudah|udah) menonton|"
                      r"jangan lupa (untuk )?(like|subscribe)|see you in the next (video|episode))\b.{0,40}$")
SLOW_S, SLOW_CPS = 5.0, 2.0      # a line this long with fewer letters per second than this is one word stretched over noise


def invented(text, dur):
    """True for text Whisper makes up when it gets noise instead of speech."""
    key = text.lower().strip(" .!?,")
    return len(key) < 2 or key in HALLUCINATIONS or bool(SIGN_OFF.match(key)) or (dur >= SLOW_S and len(key) / dur < SLOW_CPS)


class Ears(threading.Thread):
    def __init__(self, store, sr):
        super().__init__(daemon=True)
        self.store, self.sr = store, sr
        self.raw = deque(maxlen=int(sr * 40 / 1024))       # ~40 s of 1024-sample callback blocks, RAM only
        self.buf, self.buf_t0 = np.zeros(0, np.float32), None   # the window being collected (16 kHz, RAM only)
        self.buf_lock = threading.Lock()
        self.sent_x = None                                  # the window in the child, kept until its tail is known
        self.next_cut = None                                # wall-clock time the current window closes
        self.child, self.busy = None, False
        self.status = {"state": "starting", "chunks": 0, "dropped": 0, "lines": 0, "proc_s": 0.0}
        self.on_chunk = None                 # callback(t0, t1) once a chunk's text and sounds are stored
        self.sent, self.open_rows = None, {}  # (t0, t1) in the child; label -> (rowid, end) of a sound still going on
        with store.lock:
            store.db.execute("CREATE TABLE IF NOT EXISTS speech(ts REAL, dur REAL, text TEXT, logprob REAL)")
            store.db.execute("CREATE INDEX IF NOT EXISTS speech_ts ON speech(ts)")
            # one row per sound label while it lasts (a fan running all afternoon stays one row)
            store.db.execute("CREATE TABLE IF NOT EXISTS sounds(ts REAL, end REAL, label TEXT, grp TEXT, secs REAL, score REAL)")
            store.db.execute("CREATE INDEX IF NOT EXISTS sounds_ts ON sounds(ts)")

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
            with self.buf_lock:
                if not self.on():
                    self.buf, self.buf_t0, self.next_cut = np.zeros(0, np.float32), None, None
                    self.status["state"] = "off"
                    continue
                if self.child is None and self.status["state"] != "error":
                    self.status["state"] = "listening"
                if blocks:
                    y = rs.resample_chunk(np.concatenate(blocks))
                    if self.buf_t0 is None:
                        self.buf_t0 = time.time() - len(y) / ASR_SR
                    self.buf = np.concatenate([self.buf, y])
                if len(self.buf) > MAX_BUF_S * ASR_SR:          # child stuck for a long time: drop the oldest audio
                    drop = len(self.buf) - MAX_BUF_S * ASR_SR
                    self.buf, self.buf_t0 = self.buf[drop:], self.buf_t0 + drop / ASR_SR
                    self.status["dropped"] += 1
                # one whole window at a time; a conversation still going at the end comes back as the next
                # window's head (see the carry in worker()), so nothing is cut mid-sentence
                # windows end on the clock (:00, :10, :20 ...) like the pulse notes that read them
                if self.next_cut is None:
                    self.next_cut = (time.time() // CHUNK_S + 1) * CHUNK_S
                if time.time() >= self.next_cut and not self.busy and len(self.buf):
                    self.next_cut = (time.time() // CHUNK_S + 1) * CHUNK_S
                    x, t0 = self.buf, self.buf_t0
                    self.buf, self.buf_t0 = np.zeros(0, np.float32), None
                else:
                    continue
            self._send(t0, x)

    def _ensure_child(self):
        if self.child and self.child.poll() is None:
            return True
        try:
            self.child = Child("transcribe.py", "--worker", stdin=subprocess.PIPE, bufsize=0, env={**os.environ, "OPENBLAS_NUM_THREADS": "1"})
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
            self.busy, self.sent, self.sent_x = True, (t0, t0 + len(x) / ASR_SR), x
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
                self._heard(child, json.loads(line))
            except Exception as e:                # one line that cannot be stored must not end the listening
                self.store.health("warn", f"speech: could not store a result: {e!r}")
        ended = child.end()
        if self.sent_x is not None:               # it died mid-window: put the window back so it isn't lost
            self.store.health("warn", f"speech: the transcriber stopped, trying again with the next window: {ended}")
            with self.buf_lock:
                self.buf, self.buf_t0 = np.concatenate([self.sent_x, self.buf]), self.sent[0]
            self.sent_x, self.busy = None, False
            self.child, self.status["state"] = None, "restarting"

    def _heard(self, child, m):
        if m.get("ready"):
            self.status["state"] = "working"
        elif m.get("done"):
            self._done(child, m)
        elif not self.on():                       # switched off while this window was being read
            pass
        elif m.get("sound"):
            self._sound(m)
        elif m.get("text"):
            self.status["lines"] += 1
            self.store.q("INSERT INTO speech VALUES (?,?,?,?)", (m["t"], m["dur"], m["text"], m["logprob"]))

    def _done(self, child, m):
        carry = float(m.get("carry_s") or 0)
        t0, t1 = self.sent or (0, 0)
        if carry > 0 and self.sent_x is not None:          # talk still going: it opens the next window
            tail = self.sent_x[-int(carry * ASR_SR):]
            with self.buf_lock:
                self.buf, self.buf_t0 = np.concatenate([tail, self.buf]), t1 - len(tail) / ASR_SR
            t1 -= len(tail) / ASR_SR
        self.sent_x, self.busy = None, False
        child.stdin.close(); self.child = None             # it exits and gives its memory back until the next window
        if m.get("asr") != self.status.get("asr") and "down" in (m.get("asr"), self.status.get("asr")):
            self.store.health("warn" if m["asr"] == "down" else "info", "speech: whisper server not reachable, "
                              "only sound labels are kept" if m["asr"] == "down" else "speech: whisper server is back")
        self.status.update(proc_s=m["proc_s"], asr=m.get("asr"), window_s=round(t1 - t0), carried_s=round(carry),
                           last=time.time())
        if self.on_chunk and self.sent:
            self.on_chunk(t0, t1)

    def _sound(self, m):
        lab = m["sound"]
        with self.store.lock:
            prev = self.open_rows.get(lab)
            if prev and m["t"] - prev[1] <= 3:            # same sound carrying on from the last chunk: extend it
                self.store.db.execute("UPDATE sounds SET end=?, secs=secs+?, score=MAX(score, ?) WHERE rowid=?",
                                      (m["end"], m["secs"], m["score"], prev[0]))
                self.open_rows[lab] = (prev[0], m["end"])
            else:
                cur = self.store.db.execute("INSERT INTO sounds VALUES (?,?,?,?,?,?)",
                                            (m["t"], m["end"], lab, m["group"], m["secs"], m["score"]))
                self.open_rows[lab] = (cur.lastrowid, m["end"])
        self.status["sounds"] = self.status.get("sounds", 0) + 1


def worker():
    """Child process: one chunk in on stdin (<double t0><uint32 nbytes><int16 pcm>), JSON lines out."""
    import csv
    import onnxruntime as ort
    from huggingface_hub import hf_hub_download
    asr = Asr()
    opts = ort.SessionOptions(); opts.intra_op_num_threads = 2
    opts.enable_cpu_mem_arena = opts.enable_mem_pattern = False      # keeps the peak low, costs 0.2 s per window
    def model(name):                                                 # from disk; only a missing file goes online
        try:
            return hf_hub_download(YAMNET[0], name, revision=YAMNET_REVISION, local_files_only=True)
        except Exception:
            return hf_hub_download(YAMNET[0], name, revision=YAMNET_REVISION)
    yam = ort.InferenceSession(model(YAMNET[1]), opts, providers=["CPUExecutionProvider"])
    with open(model(YAMNET[2]), encoding="utf-8") as f:
        names = [r["display_name"] for r in csv.DictReader(f)]
    speech_idx = [i for i, n in enumerate(names) if any(k in n.lower() for k in SPEECHY)]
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
        sc = scores(yam, x)                                        # frames x 521, one per 0.48 s
        speech = sc[:, speech_idx].max(1)
        # where to stop: if people are still talking at the end, stop where that talk started and hand the rest
        # back as the head of the next window, so the conversation is transcribed (and read by the AI) in one piece
        cut = len(x)
        if (speech[-6:] >= SPEECH_MIN).any():
            i = len(speech) - 1
            gap_frames = int(TALK_GAP_S / YAM_HOP)
            while i > 0 and (speech[max(0, i - gap_frames):i] >= SPEECH_MIN).any():
                i -= 1
            start_s = max(0.0, i * YAM_HOP - 0.5)
            if len(x) / ASR_SR - start_s <= MAX_CARRY_S and start_s >= 30:
                cut = int(start_s * ASR_SR)
        n_frames = int(np.ceil(cut / ASR_SR / YAM_HOP))
        x, sc, speech = x[:cut], sc[:n_frames], speech[:n_frames]
        # what kind of sound: per label, how long it was the loudest-scoring class and how sure YAMNet was
        top = sc.argmax(1)
        tags = {}
        for i, k in enumerate(top):
            lab = names[k]
            if sc[i, k] < FRAME_MIN or lab.lower() in QUIET:
                continue
            g = tags.setdefault(lab, {"first": i, "last": i, "n": 0, "max": 0.0})
            g["last"], g["n"], g["max"] = i, g["n"] + 1, max(g["max"], float(sc[i, k]))
        for lab, g in tags.items():
            if g["max"] >= ROW_MIN:
                out.write(json.dumps({"sound": lab, "group": group_of(lab), "t": round(t0 + g["first"] * YAM_HOP, 2),
                                      "end": round(t0 + g["last"] * YAM_HOP + YAM_WIN, 2),
                                      "secs": round(g["n"] * YAM_HOP, 1), "score": round(g["max"], 2)}) + "\n")
        # YAMNet doubles as the voice detector: Whisper only gets the stretches where someone is talking
        for a, b in speech_spans(speech):
            seg_t0 = t0 + a / ASR_SR
            for s in asr.transcribe(x[a:b]):
                key = s["text"].lower().strip(" .!?,")
                if (invented(s["text"], s["end"] - s["start"]) or s["nsp"] > 0.6 or s["logprob"] < -1.0
                        or s["cr"] > 2.4 or (key == last[0] and seg_t0 + s["start"] - last[1] < 60)):
                    continue
                last = (key, seg_t0 + s["start"])
                out.write(json.dumps({"t": round(seg_t0 + s["start"], 2), "dur": round(s["end"] - s["start"], 2),
                                      "text": s["text"], "logprob": round(s["logprob"], 2), "on": asr.where},
                                     ensure_ascii=False) + "\n")
        out.write(json.dumps({"done": True, "proc_s": round(time.time() - t, 2), "asr": asr.where,
                              "carry_s": round((n / 2 - cut) / ASR_SR, 2)}) + "\n"); out.flush()


def scores(yam, x, block=62, hop=7680, win=15600):
    """YAMNet over a whole window, 30 s at a time: the same numbers as in one go (checked on 10 minutes, difference 0),
    but 136 MB of memory instead of 1.4 GB (2.6 GB committed), measured 2026-12-22."""
    n = 1 + int(np.ceil(max(0, len(x) - win) / hop))
    out = []
    for i in range(0, n, block):
        s = yam.run(None, {"waveform": x[i * hop:(i + block) * hop + win - hop]})[0]
        out.append(s[:block] if i + block < n else s)
    return np.concatenate(out)


def speech_spans(p, on=SPEECH_MIN, pad=0.4, gap=TALK_GAP_S):
    """Sample ranges (16 kHz) where YAMNet's speech score per 0.48 s frame is high, padded, and merged across pauses
    shorter than `gap`, so one conversation goes to Whisper as one piece (it keeps its own context inside it)."""
    spans = []
    for i in np.flatnonzero(p >= on):
        a = max(0, int((i * YAM_HOP - pad) * ASR_SR)); b = int((i * YAM_HOP + YAM_WIN + pad) * ASR_SR)
        if spans and a <= spans[-1][1] + gap * ASR_SR:
            spans[-1][1] = b
        else:
            spans.append([a, b])
    return [(a, b) for a, b in spans if b - a >= int(0.8 * ASR_SR)]


def pieces(x, longest=PIECE_S, look=6.0, win=0.2):
    """Cut a long conversation into parts of at most `longest` seconds, each at the quietest moment of its last `look` s."""
    out, a, n, w = [], 0, int(longest * ASR_SR), int(win * ASR_SR)
    while len(x) - a > n:
        lo = a + n - int(look * ASR_SR)
        k = (a + n - lo) // w
        rms = np.square(x[lo:lo + k * w].reshape(k, w)).mean(1)
        cut = lo + int(rms.argmin()) * w + w // 2
        out.append((a, cut)); a = cut
    return out + [(a, len(x))]


class Asr:
    """Whisper large-v3-turbo on the GPU, through the server this PC already runs. Audio goes there as an in-memory WAV
    over loopback; nothing touches the disk. If it is down the window only gets sound labels: loading a second Whisper
    on the CPU would take memory this PC does not have to spare."""

    def __init__(self):
        self.where = "gpu"

    def transcribe(self, x):
        out = []
        try:
            self._gpu(x, out)
        except Exception:
            self.where = "down"                               # keep the pieces that did come back
        return out

    def _gpu(self, x, out):
        """The whisper server is shared with live dictation, and one request blocks it until it is done. So a long
        conversation goes in short pieces, with a rest as long as the piece took, so live speech always gets in."""
        for a, b in pieces(x):
            t = time.time()
            for s in self._gpu_piece(x[a:b]):
                s["start"] += a / ASR_SR; s["end"] += a / ASR_SR
                out.append(s)
            if b < len(x):
                time.sleep(min(5.0, max(0.3, time.time() - t)))

    def _gpu_piece(self, x):
        import io, urllib.request, wave, uuid
        buf = io.BytesIO()
        with wave.open(buf, "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(ASR_SR)
            w.writeframes((np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes())
        bd = uuid.uuid4().hex
        parts = [(f'--{bd}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n').encode()
                 for k, v in (("response_format", "verbose_json"), ("language", LANG), ("temperature", "0.0"))]
        body = b"".join(parts) + (f'--{bd}\r\nContent-Disposition: form-data; name="file"; filename="a.wav"\r\n'
                                  f'Content-Type: audio/wav\r\n\r\n').encode() + buf.getvalue() + f"\r\n--{bd}--\r\n".encode()
        req = urllib.request.Request(f"http://127.0.0.1:{GPU_PORT}/inference", body,
                                     {"Content-Type": f"multipart/form-data; boundary={bd}"})
        j = json.loads(urllib.request.urlopen(req, timeout=120).read())
        self.where = "gpu"
        whole = {"text": j.get("text"), "end": len(x) / ASR_SR}           # some servers send only the text, without times
        return [{"start": float(s.get("start", 0)), "end": float(s.get("end", 0)), "text": (s.get("text") or "").strip(),
                 "logprob": float(s.get("avg_logprob", 0)), "nsp": float(s.get("no_speech_prob", 0)),
                 "cr": float(s.get("compression_ratio", 1))} for s in j.get("segments") or [whole]]


if __name__ == "__main__" and "--worker" in sys.argv:
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    sys.stdout.reconfigure(encoding="utf-8")
    worker()

