"""fretzpod-dj: DJ Mode. Picks songs that go together and makes the blends between them.

See DESIGN.md, "DJ Mode". Two jobs in one file, sharing one volume (/data):

  dj.py analyze   nightly (a CronJob): listens to every new or changed song once and
                  keeps what it heard in /data/songs.db. The only part that holds a
                  Jellyfin API key; nothing can call it.
  dj.py           the service Fretzpod talks to. No secrets: like fretzpod-scores it asks
                  Jellyfin who the phone's sign-in belongs to, and only ever picks songs
                  that person can see.

  GET  /dj/api/status                     {"songs": how many it knows}
  POST /dj/api/set {seed?, avoid?, n?}    a set: songs in order, each with its join to the next
  GET  /dj/api/blend/<id>-<id>.aac        the blend between two songs, ADTS AAC

WHY blends are made here: Fretzpod plays one endless stream, since Android won't start a
second player with the screen off. So two songs can't overlap on the phone. Here the end of
one is mixed into the start of the next, and the phone plays: song up to `to`, the blend,
next song from `from`.

How it picks (Colton's ears, 2026-12-24): how a song *sounds* comes first, tempo second. A
perfect beat match between two moods is worse than a plain fade between two that belong
together. Songs that don't fit are left out, and a set stays near its first song, or small
steps wander from metal to bedroom pop.

It keeps nothing about people: no request log, no listening history, sets aren't stored.
"""
import collections
import concurrent.futures as cf
import hashlib
import json
import os
import re
import signal as sig
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from scipy import signal

JF_URL = os.environ.get("JF_URL", "").rstrip("/")
DATA = os.environ.get("DATA", "/data")
MEDIA = os.environ.get("MEDIA", "/media/Music/")
FFMPEG = os.environ.get("FFMPEG", "ffmpeg")
DB = os.path.join(DATA, "songs.db")
BLENDS = os.environ.get("BLENDS") or os.path.join(DATA, "blends")
VER = 1                      # bump when analysis or blends change: songs are heard again
BLEND_CACHE = 300 * 1024 * 1024
AUTH_TTL, IDS_TTL, IDS_KEEP = 600, 3600, 12 * 3600
MIN_SEC, MAX_SEC = 100, 480
SET = 12                     # songs that stay near one song; a longer set moves on from its last

SR = 22050                   # analysis rate
HOP = 256
FPS = SR / HOP
OUT_SR = 48000               # blends; what Jellyfin sends MP3s as
# The blend's first sound sits this far into the file: the AAC encoder's own delay
# (1024 samples, measured) plus a little of the song before it, so the cut falls in
# steady audio and not on the encoder's first frame.
PAD = 2048
LEAD = (1024 + PAD) / OUT_SR


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------------------
# Listening to a song
# ---------------------------------------------------------------------------

def decode(path, sr, ch, ss=0.0, t=None):
    cmd = [FFMPEG, "-v", "error", "-nostdin"]
    # A little early, and cut to the sample below: seeking in an MP3 lands on a frame.
    pre = min(ss, 1.0)
    if ss - pre > 0:
        # Decode from the start: a seek is only as good as the file's index, and a blend
        # that's 20 ms off is worse than one that took a second longer.
        cmd += ["-i", path, "-ss", f"{ss - pre:.6f}"]
    else:
        cmd += ["-i", path]
    if t:
        cmd += ["-t", f"{t + pre:.6f}"]
    cmd += ["-map", "0:a:0", "-ac", str(ch), "-ar", str(sr), "-f", "f32le", "-"]
    p = subprocess.run(cmd, capture_output=True, timeout=120)
    x = np.frombuffer(p.stdout, np.float32)
    if len(x) < sr:
        raise ValueError(f"no audio: {p.stderr[-200:].decode(errors='replace').strip()}")
    x = x.reshape(-1, ch) if ch > 1 else x
    return x[round((pre if ss - pre > 0 else ss) * sr):]


def onsets(y):
    """How much new sound starts in each frame, over all bands and in the bass alone."""
    f, _, Z = signal.stft(y, SR, nperseg=1024, noverlap=1024 - HOP, padded=False)
    M = np.abs(Z).astype(np.float32)
    ed = np.geomspace(40, 10000, 41)
    B = np.log1p(20 * np.stack([M[(f >= a) & (f < max(b, a + 22))].sum(0) for a, b in zip(ed, ed[1:])]))
    d = np.pad(np.maximum(0, B[:, 2:] - B[:, :-2]), ((0, 0), (1, 1)))
    on = d.mean(0)
    on = np.maximum(0, on - signal.convolve(on, np.ones(87) / 87, "same"))
    return on / (on.std() + 1e-9), d[:10].mean(0)


def tempo(on):
    n = len(on)
    F = np.fft.rfft(on - on.mean(), 2 * n)
    ac = np.fft.irfft(np.abs(F) ** 2)[:n]
    ac /= ac[0] + 1e-9
    bpm = np.arange(60, 200, .25)
    lag = 60 * FPS / bpm
    g = lambda l: np.interp(l, np.arange(n), ac)
    s = (g(lag) + .7 * g(2 * lag) + .5 * g(4 * lag) + .3 * g(lag / 2)) * np.exp(-.5 * (np.log2(bpm / 118) / .75) ** 2)
    i = int(s.argmax())
    return bpm[i], float(g(lag[i]) + g(4 * lag[i])) / 2


def find_beats(on, bpm):
    """Beat times as frames: the path that lands on the most onsets at a steady pace."""
    P = 60 * FPS / bpm
    sm = signal.convolve(on, np.hanning(7) / 3, "same")
    n = len(sm)
    C = sm.copy()
    back = -np.ones(n, int)
    k = np.arange(int(P * .6), int(P * 1.6))
    pen = -90 * np.log(k / P) ** 2
    for i in range(k[-1], n):
        v = C[i - k] + pen
        j = int(v.argmax())
        C[i] += v[j]
        back[i] = i - k[j]
    i = int(n - 1 - C[::-1][:int(P * 1.5)].argmax())
    b = []
    while i > 0:
        b.append(i)
        i = back[i]
    return np.array(b[::-1]), sm


MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.6, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def find_key(y):
    f, _, Z = signal.stft(y, SR, nperseg=8192, noverlap=4096)
    m = (f > 65) & (f < 2000)
    pc = np.round(12 * np.log2(f[m] / 440) + 69).astype(int) % 12
    M = np.sqrt(np.abs(Z[m]))
    c = np.array([M[pc == p].sum() for p in range(12)])
    return max((np.corrcoef(np.roll(p, k), c)[0, 1], k, minor) for minor, p in ((0, MAJ), (1, MIN)) for k in range(12))[1:]


def vibe(y):
    """How a song sounds whatever its tempo: tone color, brightness, busyness. Loud half only."""
    f, _, Z = signal.stft(y, SR, nperseg=2048, noverlap=0, padded=False)
    M = np.abs(Z).astype(np.float32)
    e = M.sum(0)
    M = M[:, e > np.median(e) * .7]
    ed = np.geomspace(60, 10500, 31)
    L = np.log(np.stack([M[(f >= a) & (f < max(b, a + 12))].sum(0) for a, b in zip(ed, ed[1:])]) + 1e-4)
    L -= L.mean(0)
    C = np.cos(np.pi * np.outer(np.arange(1, 13), np.arange(30) + .5) / 30) @ L / 30
    cen = np.log2((f[:, None] * M).sum(0) / (M.sum(0) + 1e-9) + 1)
    flat = np.exp(np.log(M[5:] + 1e-6).mean(0)) / (M[5:].mean(0) + 1e-9)
    return np.r_[C.mean(1), C.std(1), cen.mean(), cen.std(), flat.mean(), np.abs(np.diff(L, axis=1)).mean()]


def analyze(path):
    y = decode(path, SR, 1)
    on, low = onsets(y)
    bpm, conf = tempo(on)
    b, sm = find_beats(on, bpm)
    T = b / FPS
    if len(T) < 40:
        raise ValueError("no beat to follow")
    iv = np.diff(T)
    # Loudness every 0.1 s, over half a second.
    cs = np.r_[0, np.cumsum(y.astype(np.float64) ** 2)]
    at = np.arange(0, len(y), SR // 10)
    hi, lo = np.minimum(at + SR // 4, len(y)), np.maximum(at - SR // 4, 0)
    db = 10 * np.log10(np.maximum(cs[hi] - cs[lo], 0) / (hi - lo) + 1e-12)
    loud = np.percentile(db, 75)
    heard = np.where(db > loud - 35)[0] / 10
    # Where the song first and last holds its normal level for 3 s: past a quiet intro,
    # before a fade-out. Blending into a quiet intro is one song fading for ages with
    # nothing taking over (Colton, 2026-12-24).
    m = 10 * np.log10(np.convolve(10 ** (db / 10), np.ones(30) / 30, "valid"))
    full = np.where(m > loud - 3.5)[0] / 10
    # How far each 8-beat stretch really is from the beats found, in frames. Endings and
    # breakdowns drift off; those get a fade instead (plan()).
    w = np.arange(-12, 13)
    hit = np.stack([sm[np.clip(b + k, 0, len(sm) - 1)] for k in w])
    run = np.cumsum(np.pad(hit, ((0, 0), (1, 0))), 1)
    off = np.array([w[(run[:, min(i + 8, len(b))] - run[:, i]).argmax()] for i in range(len(b))], np.int8)
    k, minor = find_key(y)
    meta = dict(
        dur=len(y) / SR, bpm=float(60 / np.median((T[16:] - T[:-16]) / 16)), conf=conf,
        steady=float(np.mean(np.abs(iv / np.median(iv) - 1) < .06)), punch=float(sm[b].mean() / (sm.mean() + 1e-9)),
        phase=int(np.argmax([low[b[p::4]].mean() for p in range(4)])), key=int(k), minor=int(minor), loud=float(loud),
        first=float(heard[0]), last=float(heard[-1]), full0=float(full[0]), full1=float(full[-1]) + 3)
    v = np.r_[vibe(y), float((on > 1.5).mean()), float(np.percentile(db, 95) - np.percentile(db, 30))]
    if not np.isfinite(v).all():
        raise ValueError("silent")
    return meta, v.astype(np.float32), T.astype(np.float32), off


def open_db():
    os.makedirs(DATA, exist_ok=True)
    c = sqlite3.connect(DB, timeout=60)
    c.execute("CREATE TABLE IF NOT EXISTS songs (path TEXT PRIMARY KEY, id TEXT, stamp TEXT, name TEXT, artist TEXT,"
              " genres TEXT, meta TEXT, vibe BLOB, beats BLOB, off BLOB)")
    return c


def _one(job):
    try:
        os.nice(10)
    except OSError:
        pass
    try:
        return job, analyze(job["file"]), None
    except Exception as e:
        return job, None, f"{type(e).__name__}: {e}"[:200]


def analyze_all(workers):
    """Hears every new or changed song. Safe to stop and start again: it keeps what it has."""
    key = os.environ["JF_KEY"].strip()
    req = lambda q: json.load(urllib.request.urlopen(urllib.request.Request(
        f"{JF_URL}/{q}", headers={"Authorization": f'MediaBrowser Token="{key}"'}), timeout=120))
    admin = next(u["Id"] for u in req("Users") if u["Policy"]["IsAdministrator"])
    items = req("Items?" + urllib.parse.urlencode(dict(
        userId=admin, Recursive="true", IncludeItemTypes="Audio", Fields="Path,Genres", EnableImages="false", EnableUserData="false")))["Items"]
    db = open_db()
    have = {p: s for p, s in db.execute("SELECT path, stamp FROM songs")}
    jobs, seen = [], set()
    for i in items:
        path = i.get("Path") or ""
        if not path.startswith(MEDIA) or not MIN_SEC <= i.get("RunTimeTicks", 0) / 1e7 <= MAX_SEC:
            continue
        try:
            st = os.stat(path)
        except OSError:
            continue
        seen.add(path)
        row = dict(path=path, file=path, id=i["Id"], name=i["Name"], artist=(i.get("Artists") or [i.get("AlbumArtist") or ""])[0],
                   genres=json.dumps(i.get("Genres") or []), stamp=f"{VER}:{int(st.st_mtime)}:{st.st_size}")
        if have.get(path) == row["stamp"]:
            db.execute("UPDATE songs SET id=?, name=?, artist=?, genres=? WHERE path=?", (row["id"], row["name"], row["artist"], row["genres"], path))
        else:
            jobs.append(row)
    gone = [p for p in have if p not in seen]
    # An empty answer or an unmounted share isn't a reason to forget everything.
    if seen and len(gone) < max(200, len(have) // 4):
        db.executemany("DELETE FROM songs WHERE path=?", [(p,) for p in gone])
    db.commit()
    log(f"{len(seen)} songs, {len(jobs)} to hear, {len(gone)} gone")
    # Shuffled, so a first night that's cut short still knows some of everything.
    np.random.default_rng().shuffle(jobs)
    t, bad = time.time(), 0
    with cf.ProcessPoolExecutor(workers, max_tasks_per_child=100) as pool:
        for n, (row, res, err) in enumerate(pool.map(_one, jobs), 1):
            if err:
                bad += 1
                # Kept as a row with nothing in it, so a song that can't be read isn't tried every night.
                res = ({}, np.zeros(0, np.float32), np.zeros(0, np.float32), np.zeros(0, np.int8))
                if bad <= 20:
                    log(f"skipped {row['name']}: {err}")
            meta, v, T, off = res
            db.execute("INSERT OR REPLACE INTO songs VALUES (?,?,?,?,?,?,?,?,?,?)", (
                row["path"], row["id"], row["stamp"], row["name"], row["artist"], row["genres"], json.dumps(meta), v.tobytes(), T.tobytes(), off.tobytes()))
            if n % 50 == 0:
                db.commit()
            if n % 500 == 0:
                log(f"{n}/{len(jobs)}, {(time.time() - t) / n:.2f} s each")
    db.commit()
    log(f"done: {len(jobs)} heard, {bad} skipped, {time.time() - t:.0f} s")


# ---------------------------------------------------------------------------
# Joining two songs
# ---------------------------------------------------------------------------

def solid(s):
    """A beat worth matching: steady, clear, and the same all through."""
    return s["conf"] > .22 and s["steady"] > .9 and s["punch"] > 1.7


def key_gap(a, b):
    """Steps around the circle of fifths; 0 or 0.5 blend, 4 and up clash."""
    c = lambda s: ((s["key"] + 3 if s["minor"] else s["key"]) * 7 + 7) % 12
    d = (c(a) - c(b)) % 12
    d = min(d, 12 - d)
    return d + (a["minor"] != b["minor"]) * (1 if d else .5)


def tempo_ratio(a, b):
    """b's tempo over a's, and whether it was read at double or half to get there."""
    r = b["bpm"] / a["bpm"]
    o = min((1, 2, .5), key=lambda m: abs(np.log(r * m)))
    return r * o, o


def plan(a, b):
    """How a goes into b. The blend ends as b reaches its full level, while a is still at its own."""
    r, o = tempo_ratio(a, b)
    if solid(a) and solid(b) and abs(r - 1) < .08 and o == 1:
        n = 16 if key_gap(a, b) <= 2 and 16 * 60 / b["bpm"] <= 9 else 8
        ba, bb = a["beats"], b["beats"]
        ok = lambda s, i: all(abs(int(s["off"][j])) <= 3 for j in range(i, i + n, 8))   # 3 frames = 35 ms
        ends = min(a["full1"] + .2, a["last"])
        ia = next((i for i in reversed(range(a["phase"], len(ba) - n, 4)) if ba[i + n] <= ends), None)
        ib = min((i for i in range(b["phase"], len(bb) - n, 4) if bb[i] >= b["first"] - .05),
                 key=lambda i: abs(bb[i + n] - b["full0"]), default=None)
        if ia is not None and ib is not None and a["dur"] - ba[ia + n] < 40 and bb[ib] - b["first"] < 30 and ok(a, ia) and ok(b, ib):
            A, B = ba[ia:ia + n + 1].astype(float), bb[ib:ib + n + 1].astype(float)
            # One beat grid for both, going from a's tempo to b's.
            u = np.linspace(0, 1, n)
            grid = np.r_[0, np.cumsum(np.median(np.diff(A)) * (1 - u) + np.median(np.diff(B)) * u)]
            return dict(kind="beat", A=A, B=B, grid=grid, to=A[0], frm=B[-1], dur=float(grid[-1]))
    # No beat to match: a quick hand-over, a leaving at full level, b starting where it means it.
    st = b["first"] if b["full0"] - b["first"] < 4 or b["full0"] > 30 else max(b["first"], b["full0"] - 1.5)
    if solid(b):
        st = float(b["beats"][np.abs(b["beats"] - st).argmin()])
    st = max(0.0, st - .05)
    end = min((a["full1"] if a["dur"] - a["full1"] < 40 else a["last"]) + .6, a["last"])
    dur = 1.8
    return dict(kind="fade", to=end - dur, frm=st + dur, dur=dur, st=st)


def stretch(x, src):
    """x played at the pace of src (the input sample for every 1024th output sample), without
    changing its pitch: overlapping pieces, each slid a little to line up with the last."""
    N, S = 2048, 330
    H = N // 2
    w = np.hanning(N + 1)[:N, None]
    out = np.zeros(((len(src) + 1) * H, 2))
    m = x.mean(1)
    prev = None
    for k, p in enumerate(src):
        p = max(int(p), 0)
        if prev is not None:
            want = m[prev + H:prev + H + N]
            lo = max(0, p - S)
            seg = m[lo:p + S + N]
            if len(want) == N and len(seg) > N:
                c = signal.fftconvolve(seg, want[::-1], "valid")
                p = lo + int((c / (np.sqrt(np.convolve(seg ** 2, np.ones(N), "valid")) + 1e-6)).argmax())
        g = x[p:p + N]
        out[k * H:k * H + len(g)] += g * w[:len(g)]
        prev = p
    # The first half piece only fades in; the song itself belongs there.
    head = x[max(int(src[0]), 0):max(int(src[0]), 0) + H]
    out[:len(head)] += head * (1 - w[:len(head)])
    return out


def blend(a, b, p):
    """The blend as samples, with PAD of a before it and of b after it."""
    sr, pad = OUT_SR, PAD / OUT_SR
    L = round(p["dur"] * sr)
    s = np.linspace(0, 1, L)[:, None]
    if p["kind"] == "beat":
        A, B = p["A"], p["B"]
        oa, ob = min(A[0], .5), min(B[0], .5)
        xa = decode(a["path"], sr, 2, A[0] - oa, A[-1] - A[0] + oa + 1)
        xb = decode(b["path"], sr, 2, B[0] - ob, B[-1] - B[0] + ob + 1)
        t = np.arange(0, L + 1024, 1024) / sr
        ya = stretch(xa, (np.interp(t, p["grid"], A) - A[0] + oa) * sr)[:L]
        yb = stretch(xb, (np.interp(t, p["grid"], B) - B[0] + ob) * sr)[:L]
        # What plays next is the song itself from B's last beat, so end exactly on it:
        # the stretched copy can be a few ms off there.
        k = round(.03 * sr)
        at = round((B[-1] - B[0] + ob) * sr)
        g = np.linspace(0, 1, k)[:, None]
        yb[-k:] = yb[-k:] * (1 - g) + xb[at - k:at] * g
        fa = np.cos(np.clip((s - .4) / .5, 0, 1) * np.pi / 2)
        fb = np.sin(np.clip(s / .5, 0, 1) * np.pi / 2)
        # One bass at a time, swapped in the middle: two at once is mud.
        sos = signal.butter(2, 180, fs=sr, output="sos")
        la, lb = signal.sosfiltfilt(sos, ya, axis=0), signal.sosfiltfilt(sos, yb, axis=0)
        sw = np.clip((s - .47) / .06, 0, 1)
        mix = (ya - la) * fa + (yb - lb) * fb + la * (1 - sw) + lb * sw
        before = xa[round((oa - pad) * sr):][:PAD] if oa > pad else np.zeros((PAD, 2))
        after = xb[at:at + PAD]
    else:
        oa = min(p["to"], .5)
        xa = decode(a["path"], sr, 2, p["to"] - oa, p["dur"] + oa + .5)
        xb = decode(b["path"], sr, 2, p["st"], p["dur"] + .5)
        k = round(oa * sr)
        ya = np.zeros((L, 2))
        ya[:len(xa[k:k + L])] = xa[k:k + L]
        mix = ya * np.cos(s * np.pi / 2) + xb[:L] * np.sin(np.clip(s * 1.6, 0, 1) * np.pi / 2)
        before = xa[k - PAD:k] if k >= PAD else np.zeros((PAD, 2))
        after = xb[L:L + PAD]
    y = np.concatenate([before, mix, after])
    # Two songs at once can pass full scale: round the peaks off, leave the rest alone
    # (turning the whole blend down would be a step in level at each end).
    m = np.abs(y)
    return np.where(m > .85, np.sign(y) * (.85 + .15 * np.tanh((m - .85) / .15)), y).astype(np.float32)


# ---------------------------------------------------------------------------
# The library in memory, and choosing
# ---------------------------------------------------------------------------

WEIGHT = np.r_[np.ones(12), .6 * np.ones(12), 2, .8, 1.5, 1.5, 2, 1.5]
NEAR, STAY = .15, .24        # how unlike two neighbors, and a song and the set's first, may be


class Library:
    def __init__(self, rows):
        self.songs = []
        for path, id_, name, artist, genres, meta, v, T, off in rows:
            meta = json.loads(meta)
            if meta:
                self.songs.append(dict(meta, path=path, id=id_, name=name, artist=artist, genres=set(json.loads(genres)),
                                       vibe=np.frombuffer(v, np.float32), beats=np.frombuffer(T, np.float32), off=np.frombuffer(off, np.int8)))
        self.at = {s["id"]: i for i, s in enumerate(self.songs)}
        self.plans = {}
        if not self.songs:
            return
        X = np.stack([s["vibe"] for s in self.songs])
        X = X - np.median(X, 0)
        X = np.clip(X / (np.percentile(np.abs(X), 68, axis=0) + 1e-9), -4, 4)
        self.X = (X * np.sqrt(WEIGHT / WEIGHT.sum())).astype(np.float32)
        # Distances as "closer than x% of random pairs", which means the same in any library.
        r = np.random.default_rng(1)
        i, j = r.integers(0, len(X), (2, 200000))
        self.scale = np.sort(np.sqrt(((self.X[i] - self.X[j]) ** 2).sum(1)))
        names = sorted({g for s in self.songs for g in s["genres"]})
        self.G = np.array([[g in s["genres"] for g in names] for s in self.songs], np.float32).reshape(len(X), -1)
        self.bpm = np.array([s["bpm"] for s in self.songs])

    def unlike(self, i):
        """How unlike song i every other song is: 0 the same, 1 as different as it gets."""
        d = np.searchsorted(self.scale, np.sqrt(((self.X - self.X[i]) ** 2).sum(1))) / len(self.scale)
        both, tagged = self.G @ self.G[i], (self.G.sum(1) > 0) & (self.G[i].sum() > 0)
        return d + np.where(tagged, np.where(both > 0, -.08, .15), 0)

    def plan(self, i, j):
        p = self.plans.get((i, j))
        if p is None:
            if len(self.plans) > 50000:
                self.plans.clear()
            p = self.plans[(i, j)] = plan(self.songs[i], self.songs[j])
        return p

    def cost(self, i, j, far):
        a, b = self.songs[i], self.songs[j]
        r, _ = tempo_ratio(a, b)
        return (6 * far + min(abs(np.log2(r)) * 8, 1.5) + .2 * min(key_gap(a, b), 4) + .06 * abs(a["loud"] - b["loud"])
                + (0 if self.plan(i, j)["kind"] == "beat" else .7))

    def build(self, seed, n, allowed, rng):
        """The best chain of n songs from seed, following several at once. Stops early rather
        than reach for one that doesn't belong."""
        home = self.unlike(seed)
        rows = {}
        same = lambda s: (re.sub(r"\W*[(\[].*", "", s["name"].lower()).strip(), s["artist"].lower())
        beam = [(0.0, [seed])]
        for _ in range(n - 1):
            nxt = []
            for total, c in beam:
                last = c[-1]
                if last not in rows:
                    rows[last] = self.unlike(last)
                far = rows[last]
                ok = np.where(allowed & (far < NEAR) & (home < STAY))[0]
                ok = ok[np.argsort(far[ok] + .4 * np.abs(np.log2(self.bpm[ok] / self.bpm[last])))][:40]
                recent = {self.songs[k]["artist"].lower() for k in c[-5:]}
                used = {same(self.songs[k]) for k in c}
                for j in ok:
                    j = int(j)
                    s = self.songs[j]
                    if j in c or s["artist"].lower() in recent or same(s) in used:
                        continue
                    nxt.append((total + self.cost(last, j, far[j]) + 4 * home[j] + rng.random() * .6, c + [j]))
            if not nxt:
                break
            nxt.sort(key=lambda x: x[0])
            ends, beam = set(), []
            for t, c in nxt:
                if c[-1] not in ends:
                    ends.add(c[-1])
                    beam.append((t, c))
                    if len(beam) == 6:
                        break
        return beam[0][1]


_lib = None
_lib_stamp = None
_lib_at = 0.0
_lib_lock = threading.Lock()


def library():
    """The songs heard so far; read again when the nightly run has changed them."""
    global _lib, _lib_stamp, _lib_at
    with _lib_lock:
        if _lib is None or time.time() - _lib_at > 300:
            _lib_at = time.time()
            stamp = os.stat(DB).st_mtime_ns if os.path.exists(DB) else 0
            if _lib is None or stamp != _lib_stamp:
                rows, ok = [], True
                if stamp:
                    c = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
                    try:
                        rows = c.execute("SELECT path, id, name, artist, genres, meta, vibe, beats, off FROM songs WHERE stamp LIKE ?", (f"{VER}:%",)).fetchall()
                    except sqlite3.OperationalError as e:
                        log(f"songs.db: {e}")   # keep what's in memory, look again in 5 minutes
                        ok = False
                    finally:
                        c.close()
                if ok or _lib is None:
                    _lib, _lib_stamp = Library(rows), stamp if ok else None
                log(f"{len(_lib.songs)} songs to choose from")
        return _lib


# ---------------------------------------------------------------------------
# Blend files
# ---------------------------------------------------------------------------

_making = collections.defaultdict(threading.Lock)   # one maker per blend
_slots = threading.Semaphore(2)
_ahead = cf.ThreadPoolExecutor(1)


def blend_file(a, b, p):
    """Path of the finished blend, made now if it isn't there yet."""
    # The songs' own details are in the name: a replaced file gets a new blend.
    tag = hashlib.sha256(f"{VER}|{a['path']}|{b['path']}|{p['to']:.4f}|{p['frm']:.4f}|{p['dur']:.4f}".encode()).hexdigest()[:24]
    out = os.path.join(BLENDS, tag + ".aac")
    with _making[tag]:
        if not os.path.exists(out):
            with _slots:
                y = blend(a, b, p)
                tmp = f"{out}.{threading.get_ident()}"
                subprocess.run([FFMPEG, "-v", "error", "-nostdin", "-y", "-f", "f32le", "-ar", str(OUT_SR), "-ac", "2", "-i", "pipe:0",
                                "-c:a", "aac", "-b:a", "256k", "-f", "adts", tmp], input=y.tobytes(), check=True, capture_output=True, timeout=60)
                os.replace(tmp, out)
                trim_cache()
        else:
            os.utime(out)
    _making.pop(tag, None)
    return out


def trim_cache():
    files = sorted(((e.stat().st_mtime, e.stat().st_size, e.path) for e in os.scandir(BLENDS)), reverse=True)
    total = 0
    for _, size, path in files:
        total += size
        if total > BLEND_CACHE:
            try:
                os.unlink(path)
            except OSError:
                pass


def _early(a, b, p):
    try:
        blend_file(a, b, p)
    except Exception as e:
        log(f"blend {a['id']}-{b['id']}: {type(e).__name__}: {str(e)[:200]}")


# ---------------------------------------------------------------------------
# Who's asking, and what they can see
# ---------------------------------------------------------------------------

_auth, _ids = {}, {}
_asking = collections.defaultdict(threading.Lock)
_auth_lock = threading.Lock()


def jellyfin(path, auth, timeout=30):
    with urllib.request.urlopen(urllib.request.Request(f"{JF_URL}{path}", headers={"Authorization": auth}), timeout=timeout) as r:
        return json.load(r)


def who(auth):
    """The Jellyfin user id behind the phone's sign-in, or None (as in scores.py)."""
    if not auth or 'Token="' not in auth:
        return None
    k, now = hashlib.sha256(auth.encode()).hexdigest(), time.time()
    with _auth_lock:
        if k in _auth and _auth[k][0] > now:
            return _auth[k][1]
    try:
        uid = jellyfin("/Users/Me", auth, 8).get("Id")
    except Exception:
        return None
    if uid:
        with _auth_lock:
            for x in [x for x, v in _auth.items() if v[0] <= now]:
                del _auth[x]
            _auth[k] = (now + AUTH_TTL, uid)
    return uid


def visible(uid, auth):
    """Ids of the songs this person's own Jellyfin account shows them. Asking takes Jellyfin
    4 s or more, so it's asked ahead (status), and an answer over an hour old is still used
    while a new one is fetched."""
    age = time.time() - _ids[uid][0] if uid in _ids else IDS_KEEP
    if age < IDS_TTL:
        return _ids[uid][1]
    if age < IDS_KEEP:
        look_ahead(uid, auth)
        return _ids[uid][1]
    with _asking[uid]:           # one question at a time; whoever waited gets the same answer
        if uid in _ids and time.time() - _ids[uid][0] < IDS_TTL:
            return _ids[uid][1]
        return ask_visible(uid, auth)


def look_ahead(uid, auth):
    def run():
        if _asking[uid].acquire(blocking=False):
            try:
                if uid not in _ids or time.time() - _ids[uid][0] >= IDS_TTL:
                    ask_visible(uid, auth)
            except Exception as e:
                log(f"Jellyfin: {type(e).__name__}")
            finally:
                _asking[uid].release()
    threading.Thread(target=run, daemon=True).start()


def ask_visible(uid, auth):
    d = jellyfin("/Items?" + urllib.parse.urlencode(dict(
        userId=uid, Recursive="true", IncludeItemTypes="Audio", EnableImages="false", EnableUserData="false", EnableTotalRecordCount="false")), auth, 60)
    ids = {i["Id"] for i in d["Items"]}
    _ids[uid] = (time.time(), ids)
    return ids


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

ID = re.compile(r"[0-9a-f]{32}")
BLEND = re.compile(r"/dj/api/blend/([0-9a-f]{32})-([0-9a-f]{32})\.aac")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fretzpod-dj"
    sys_version = ""

    def log_message(self, *args):
        pass   # no request log, on purpose

    def send(self, code, body, kind="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def caller(self):
        auth = self.headers.get("Authorization")
        uid = who(auth)
        if not uid:
            self.send(403, {"error": "not allowed"})
            return None, None
        try:
            return uid, visible(uid, auth)
        except Exception as e:
            log(f"Jellyfin: {type(e).__name__}")
            self.send(502, {"error": "no answer from Jellyfin"})
            return None, None

    def do_GET(self):
        if self.path == "/healthz":
            return self.send(200, {"ok": True})
        if self.path == "/dj/api/status":
            auth = self.headers.get("Authorization")
            uid = who(auth)
            if not uid:
                return self.send(403, {"error": "not allowed"})
            look_ahead(uid, auth)    # the app asks this when it opens
            return self.send(200, {"songs": len(library().songs)})
        m = BLEND.fullmatch(self.path)
        if not m:
            return self.send(404, {"error": "not found"})
        uid, ids = self.caller()
        if not uid:
            return None
        lib = library()
        i, j = (lib.at.get(x) if x in ids else None for x in m.groups())
        if i is None or j is None:
            return self.send(404, {"error": "not found"})
        try:
            with open(blend_file(lib.songs[i], lib.songs[j], lib.plan(i, j)), "rb") as f:
                data = f.read()
        except Exception as e:
            log(f"blend {m[1]}-{m[2]}: {type(e).__name__}: {str(e)[:200]}")
            return self.send(500, {"error": "couldn't make it"})
        return self.send(200, data, "audio/aac")

    def do_POST(self):
        # The body first, or it's read as the next request (scores.py).
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if 0 < n <= 65536 else b""
        except Exception:
            n, raw = 0, b""
        if n > 65536:
            self.close_connection = True
            return self.send(413, {"error": "too big"})
        if self.path != "/dj/api/set":
            return self.send(404, {"error": "not found"})
        try:
            q = json.loads(raw or b"{}")
            seed, count = q.get("seed"), min(max(int(q.get("n") or SET), 2), 60)
            avoid = {x for x in q.get("avoid") or [] if isinstance(x, str) and ID.fullmatch(x)}
            if seed is not None and not ID.fullmatch(seed):
                raise ValueError
        except Exception:
            return self.send(400, {"error": "bad request"})
        uid, ids = self.caller()
        if not uid:
            return None
        lib = library()
        if len(lib.songs) < 50:
            return self.send(503, {"error": "still listening"})
        rng = np.random.default_rng()
        allowed = np.array([s["id"] in ids and s["id"] not in avoid for s in lib.songs])
        if seed is None:
            pick = [i for i, s in enumerate(lib.songs) if allowed[i] and solid(s)]
            if not pick:
                return self.send(404, {"error": "no songs"})
            # A song with company: a one-off would make a short set.
            chain = max((lib.build(int(i), min(count, SET), allowed, rng) for i in rng.choice(pick, min(3, len(pick)), replace=False)), key=len)
        elif seed in lib.at and seed in ids:
            chain = lib.build(lib.at[seed], min(count, SET), allowed, rng)
        else:
            return self.send(404, {"error": "don't know that one"})
        while len(chain) < count:
            allowed[chain] = False
            more = lib.build(chain[-1], min(count - len(chain) + 1, SET), allowed, rng)[1:]
            if not more:
                break
            chain += more
        out = []
        for k, i in enumerate(chain):
            s = {"id": lib.songs[i]["id"]}
            if k + 1 < len(chain):
                p = lib.plan(i, chain[k + 1])
                s["join"] = {"next": lib.songs[chain[k + 1]]["id"], "to": round(p["to"], 6), "from": round(p["frm"], 6),
                             "dur": round(round(p["dur"] * OUT_SR) / OUT_SR, 6), "lead": round(LEAD, 6), "beat": p["kind"] == "beat"}
                if count <= SET:      # a longer one is for a speaker, which plays no blends
                    _ahead.submit(_early, lib.songs[i], lib.songs[chain[k + 1]], p)
            out.append(s)
        return self.send(200, {"songs": out})


if __name__ == "__main__":
    sig.signal(sig.SIGTERM, lambda *_: sys.exit(0))
    if sys.argv[1:2] == ["analyze"]:
        analyze_all(int(os.environ.get("WORKERS", "3")))
    else:
        os.makedirs(BLENDS, exist_ok=True)
        threading.Thread(target=library, daemon=True).start()
        port = int(os.environ.get("PORT", "8080"))
        log(f"listening on :{port}")
        ThreadingHTTPServer(("", port), Handler).serve_forever()
