"""What most likely caused each motion event, from its Doppler fingerprint plus what else was happening at that second.

The fingerprint (48 time steps x 42 cells across +-250 Hz around the carrier) separates three physical kinds of echo change:

  * one-sided shift  - energy sits on ONE side of the carrier in each frame: a reflector really moving toward or away
                       (hand, body, pet). Simulated movement measures ~0.3 on the mirror scale below.
  * mirrored, narrow - the same energy on BOTH sides in each frame: the echo's strength wobbles but nothing travels.
                       That is amplitude modulation: air from a fan or AC, a vibrating desk, a fluttering curtain or the
                       wings of an insect near the speaker.
  * broadband        - a large part of the band lights up at once: an impulsive sound rather than an echo (keyboard or
                       mouse click, something clinking or dropped, an audio dropout).

Context then narrows it down: seconds since the last keyboard/mouse input on this PC, the room's loudness jump at that
second, whether the owner's phone was home, the time of day, how far away (echo ranging) and whether events repeat on
an exact one-minute clock (a machine timer, never a living thing). Every diagnosis carries its evidence. Nothing is
supernatural: what doesn't fit a known cause is reported as "unexplained" with the numbers.
"""
import ctypes
import time

import numpy as np

KINDS = {
    "person-desk": "someone at the desk",
    "typing": "typing or clicking at this PC",
    "person-room": "someone moving in the room",
    "someone-away": "someone or a pet while you were away",
    "pet-or-small": "pet or small animal (guess)",
    "faint": "faint mover: something small up close or a person far off",
    "flutter": "airflow, vibration or a flying insect",
    "insect": "small flying insect near the speaker (guess)",
    "sound": "a sharp sound in the room, not movement",
    "machine-timer": "machine timer (repeats every minute)",
    "glitch": "audio dropout while the PC was busy",
    "unexplained": "unexplained",
}


def input_idle_s():
    """Seconds since the last keyboard or mouse input in this Windows session."""
    class LII(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    try:
        lii = LII(); lii.cbSize = ctypes.sizeof(LII)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return None
        return ((ctypes.windll.kernel32.GetTickCount() - lii.dwTime) & 0xFFFFFFFF) / 1000.0
    except Exception:
        return None


def sig_features(sig):
    """Shape numbers from a stored fingerprint (bytes) or None when it has no lit cell."""
    a = np.frombuffer(sig, np.uint8).reshape(48, -1).astype(float) / 255 * 24       # dB above the quiet level
    nb = a.shape[1]
    off = (np.arange(nb) + 0.5 - nb / 2) * (500 / nb)                              # Hz from the carrier
    side = np.abs(off) > 15
    on = (a[:, side] >= 6).any(1)
    if not on.any():
        return None
    A = a[on]
    p = (A[:, off > 15] ** 2).sum(1); n = (A[:, off < -15] ** 2).sum(1)
    mirror = float(np.median(np.minimum(p, n) / np.maximum(np.maximum(p, n), 1e-9)))
    width = float(np.median((A[:, side] >= 6).mean(1)))
    w = A[:, side] ** 2
    cent = (w * off[side]).sum(1) / np.maximum(w.sum(1), 1e-9)
    lit = A[:, side] >= 6
    reach = float(np.abs(off[side])[lit.any(0)].max())
    return {"mirror": round(mirror, 2), "width": round(width, 2), "shift_hz": round(float(np.median(np.abs(cent))), 1),
            "reach_hz": round(reach, 1), "strength_db": round(float(np.sort(A.ravel())[-20:].mean()), 1), "frames": int(on.sum())}


def shape(f):
    if f is None:
        return "none"
    if f["width"] >= 0.25:
        return "broadband"
    if f["mirror"] < 0.5:
        return "one-sided"
    return "mirrored"


def periodic(starts, t, tol=1.5, need=3, span=900):
    """True when at least `need` earlier events in the last `span` s started on the same second of the minute."""
    sec = t % 60
    hits = 0
    for s in starts:
        if t - span <= s < t - 30:
            d = abs((s % 60) - sec)
            if min(d, 60 - d) <= tol:
                hits += 1
    return hits >= need


def diagnose(ev, f, ctx):
    """Fingerprint + context first, then what the mic heard at that moment (ctx["heard"]: YAMNet labels from
    transcribe.py, which arrive ~20-40 s after the event, so events are diagnosed again then)."""
    kind, conf, why = _by_shape(ev, f, ctx)
    heard = ctx.get("heard") or []
    if not heard or kind in ("glitch", "machine-timer"):
        return kind, conf, why
    why += "; heard " + ", ".join(f"{h['label']} {h['score']:.2f}" for h in heard[:3])
    best = {}
    for h in heard:                                   # strongest label per group
        if h["score"] > best.get(h["grp"], {"score": 0})["score"]:
            best[h["grp"]] = h
    small = kind in ("faint", "flutter", "insect", "pet-or-small", "unexplained", "sound", "person-room", "someone-away")
    a, p, o = best.get("animal"), best.get("person"), best.get("household")
    if a and a["score"] >= 0.4 and small:
        insect = any(k in a["label"].lower() for k in ("insect", "mosquito", "fly", "bee", "cricket", "buzz"))
        return ("insect" if insect else "pet-or-small"), round(min(0.9, 0.5 + a["score"] / 2), 2), why
    if p and p["score"] >= 0.4 and kind in ("faint", "pet-or-small", "unexplained", "flutter", "insect"):
        return "person-room", round(min(0.85, 0.45 + p["score"] / 2), 2), why
    if o and o["score"] >= 0.5 and kind in ("unexplained", "flutter"):
        return "sound", round(min(0.85, 0.45 + o["score"] / 2), 2), why
    return kind, conf, why


def _by_shape(ev, f, ctx):
    """ev: dict start,end,speed,approach,recede,range_m,artifact. ctx: idle_s, sound_jump_db, presence, cpu, periodic.
    Returns (kind, confidence 0-1, evidence text)."""
    dur = ev["end"] - ev["start"]
    hour = time.localtime(ev["start"]).tm_hour
    night = hour < 5
    sh = shape(f)
    idle, jump, pres = ctx.get("idle_s"), ctx.get("sound_jump_db"), ctx.get("presence")
    rng = ev.get("range_m")
    why = []
    if f:
        why.append(f"shape {sh} (mirror {f['mirror']}, band {int(f['width'] * 100)}% lit, shift {f['shift_hz']} Hz, "
                   f"{f['strength_db']} dB)")
    why.append(f"{dur:.1f} s")
    if rng is not None:
        why.append(f"~{rng:.1f} m away")
    if idle is not None:
        why.append(f"last keyboard/mouse {idle:.0f} s before")
    if jump is not None:
        why.append(f"room sound {jump:+.0f} dB vs the minute before")
    if pres:
        why.append(f"phone {pres}")
    if night:
        why.append(f"{hour:02d}:xx at night")

    if ev.get("artifact") == "cpu-spike":
        return "glitch", 0.9, "; ".join(why + ["CPU pinned at that moment"])
    if ctx.get("periodic"):
        return "machine-timer", 0.9, "; ".join(why + ["same second of the minute as 3+ events before it"])
    typing_now = idle is not None and idle <= dur + 3        # idle is measured at the end of the event
    if sh == "broadband":
        if typing_now:
            return "typing", 0.85, "; ".join(why)
        if jump is not None and jump >= 6:
            return "sound", 0.8, "; ".join(why)
        if ctx.get("cpu", 0) >= 50:
            return "glitch", 0.6, "; ".join(why + [f"CPU {ctx['cpu']:.0f}%"])
        return "sound", 0.55, "; ".join(why)
    if sh == "one-sided":
        # a person in front of the desk echoes well above 12 dB; a weak, brief one-sided shift is something small
        # up close (an insect crossing the beam) or someone far across the room
        if f and f["strength_db"] < 9 and dur < 1.2 and not typing_now and (rng is None or rng < 1.0):
            return "faint", 0.45, "; ".join(why + ["echo too weak and brief for a person near the desk"])
        if pres == "away":
            return "someone-away", 0.7, "; ".join(why)
        if typing_now or (idle is not None and idle <= 30) or (rng is not None and rng <= 1.2):
            return "person-desk", 0.8, "; ".join(why)
        if (rng is not None and rng > 1.2) or (ev["speed"] >= 0.8 and dur >= 1.0):
            return "person-room", 0.7, "; ".join(why)
        if night and dur < 1.5 and ev["speed"] < 0.8:
            return "pet-or-small", 0.4, "; ".join(why)
        return "person-desk", 0.5, "; ".join(why)
    if sh == "mirrored":
        if typing_now:
            return "typing", 0.7, "; ".join(why)
        if f and f["strength_db"] < 10 and dur < 1.5 and (night or (idle is not None and idle > 120)):
            return "insect", 0.35, "; ".join(why)
        if pres == "away" and f and f["strength_db"] >= 12:
            return "someone-away", 0.45, "; ".join(why)
        return "flutter", 0.55, "; ".join(why)
    return "unexplained", 0.2, "; ".join(why)


def context(store, ev, idle_s=None):
    """Everything around one event that the fingerprint alone can't tell."""
    t0, t1 = ev["start"], ev["end"]
    q = store.q
    a = q("SELECT MAX(MAX(mid_peak, high_peak)) FROM audio WHERE ts>=? AND ts<=?", (int(t0), int(t1) + 1))[0][0]
    b = q("SELECT AVG(MAX(mid, high)) FROM audio WHERE ts>=? AND ts<?", (int(t0) - 60, int(t0) - 1))[0][0]
    pr = q("SELECT state FROM presence WHERE ts<=? ORDER BY ts DESC LIMIT 1", (t0,))
    cpu = q("SELECT cpu_load FROM pc WHERE ts BETWEEN ? AND ? ORDER BY ABS(ts-?) LIMIT 1", (int(t0) - 15, int(t0) + 15, int(t0)))
    starts = [r[0] for r in q("SELECT start FROM events WHERE start>=? AND start<? AND sim=0", (t0 - 900, t0 - 1))]
    try:                                       # sound labels overlapping the event (none until its chunk is processed)
        heard = [{"label": l, "grp": g, "score": s} for l, g, s in
                 q("SELECT label, grp, MAX(score) FROM sounds WHERE ts<=? AND end>=? AND grp NOT IN ('machine','weather') "
                   "GROUP BY label ORDER BY 3 DESC LIMIT 5", (t1 + 2, t0 - 2))]
    except Exception:
        heard = []
    return {"heard": heard,"idle_s": idle_s, "sound_jump_db": None if a is None or b is None else round(a - b, 1),
            "presence": pr[0][0] if pr else None, "cpu": cpu[0][0] if cpu and cpu[0][0] is not None else 0,
            "periodic": (t1 - t0) < 1.2 and periodic(starts, t0)}
