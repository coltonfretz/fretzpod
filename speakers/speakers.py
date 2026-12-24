"""fretzpod-speakers: lets Fretzpod play on Sonos speakers (optional; only
the Jellyfin accounts in ALLOWED_USERS).

See DESIGN.md, "Speakers". In short:

- The phone (through nginx at /speakers/api/) asks this service to play
  songs on a speaker. This service tells Home Assistant, which already
  controls the Sonos speakers, to queue them up.
- A Sonos downloads each song itself, from PUBLIC_BASE + /speakers/audio/,
  which lands here. Where I run it the speakers sit on a separate network
  that must never reach into the server's, so PUBLIC_BASE is Fretzpod's
  public https address and the songs come in from outside like any visitor.
- The addresses handed to the speakers carry no Jellyfin key, only a signed,
  12-hour link to one song. HA's history stores every address a speaker
  played, and anything on the speakers' network can read a Sonos queue, so a key
  in there would be a key handed out. This service holds the real key and
  fetches the song from Jellyfin itself.

Standard library only, so the pod runs the stock python image with this file
mounted from a ConfigMap (no image to build). Logs nothing about requests or
songs (privacy: gather nothing that isn't needed).
"""
import base64
import hashlib
import hmac
import html
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from xml.sax.saxutils import escape

HA_URL = os.environ["HA_URL"].rstrip("/")
HA_TOKEN = os.environ["HA_TOKEN"].strip()   # the token file ends in a newline
JF_URL = os.environ["JF_URL"].rstrip("/")
JF_KEY = os.environ["JF_KEY"].strip()
SIGN_KEY = os.environ["SIGN_KEY"].encode()
ALLOWED_USERS = set(os.environ["ALLOWED_USERS"].split(","))
# entity_id=LAN address, e.g. media_player.kitchen=192.168.1.20
SPEAKER_HOSTS = dict(x.strip().split("=", 1) for x in os.environ["SPEAKERS"].split(",") if x.strip())
SPEAKERS = list(SPEAKER_HOSTS)
# Where the speakers fetch songs: an address of Fretzpod they can reach.
PUBLIC_BASE = os.environ["PUBLIC_BASE"].rstrip("/")

LINK_TTL = 12 * 3600      # a queued song stays playable this long
AUTH_TTL = 600            # how long a checked phone sign-in is trusted
MAX_ITEMS = 60            # per request; the app tops the queue up as it goes

JF_AUTH = f'MediaBrowser Client="Fretzpod speakers", Device="k8s", DeviceId="fretzpod-speakers", Version="1", Token="{JF_KEY}"'
ID_RE = re.compile(r"^[0-9a-f]{32}$")


def log(msg):
    # Only service-level events (start, upstream failures); never songs or callers.
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Upstreams
# ---------------------------------------------------------------------------

def call(url, method="GET", body=None, headers=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def ha(path, body=None, method=None):
    return call(f"{HA_URL}/api/{path}", method or ("POST" if body is not None else "GET"), body,
                {"Authorization": f"Bearer {HA_TOKEN}"}, timeout=30)


def ha_service(domain, service, **data):
    return ha(f"services/{domain}/{service}", data)


def jf(path):
    return call(f"{JF_URL}{path}", headers={"Authorization": JF_AUTH})


# ---------------------------------------------------------------------------
# Signed song links
# ---------------------------------------------------------------------------
#
# <id>.<mode>.<expiry>.<sig>.<ext>   mode o = the original file, t = converted
# to 320k MP3. The extension is for the speaker's benefit; the signature covers
# id, mode and expiry, so a link can't be bent into a different song, a longer
# life or a different conversion.

def _sig(payload):
    mac = hmac.new(SIGN_KEY, payload.encode(), hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


# Sonos (S2) plays these as they are; FLAC only up to 48 kHz.
SONOS_OK = {"mp3": "mp3", "flac": "flac", "m4a": "m4a", "aac": "m4a"}


def song_links(ids):
    """Signed links for the given song ids, in order. One Jellyfin call finds
    each file's format, so the speaker gets the original whenever it can."""
    found = jf("/Items?" + urllib.parse.urlencode({
        "Ids": ",".join(ids), "Fields": "MediaSources", "EnableImages": "false"}))["Items"]
    info = {}
    for it in found:
        src = (it.get("MediaSources") or [{}])[0]
        audio = next((s for s in src.get("MediaStreams", []) if s.get("Type") == "Audio"), {})
        ext = SONOS_OK.get((src.get("Container") or "").lower())
        rate = audio.get("SampleRate") or 0
        if ext and not (ext == "flac" and rate > 48000):
            info[it["Id"]] = ("o", ext)
        else:
            info[it["Id"]] = ("t", "mp3")
    exp = int(time.time()) + LINK_TTL
    links = []
    for i in ids:
        mode, ext = info.get(i, ("t", "mp3"))
        payload = f"{i}.{mode}.{exp}"
        links.append(f"{PUBLIC_BASE}/speakers/audio/{payload}.{_sig(payload)}.{ext}")
    return links


def check_link(name):
    """(song id, mode) for a good link; "expired" for a genuine one past its
    12 hours; None for anything else."""
    parts = name.split(".")
    if len(parts) != 5:
        return None
    sid, mode, exp, sig, _ext = parts
    if not ID_RE.match(sid) or mode not in ("o", "t") or not exp.isdigit():
        return None
    if not hmac.compare_digest(sig, _sig(f"{sid}.{mode}.{exp}")):
        return None
    if int(exp) < time.time():
        return "expired"
    return sid, mode


# A Sonos left paused on one of our songs past the link's 12 hours keeps
# asking for it, about once a second, for as long as it sits there (seen
# 2026-12-04: a day and a half, ~1 request/s, half the public edge's
# traffic). Nothing else will ever end that, so the speaker stuck on the
# expired link gets its queue cleared, as if someone pressed Clear Queue.
# Only a speaker that is NOT playing: one playing a long queue whose next song
# went stale just skips it, and stopping its music would be worse.
STALE_RETRY = 300          # look at the same dead link at most every 5 minutes
_stale_seen = {}
_stale_lock = threading.Lock()


def clear_stale(name):
    now = time.time()
    with _stale_lock:
        if _stale_seen.get(name, 0) > now:
            return
        _stale_seen[name] = now + STALE_RETRY
        for k in [k for k, t in _stale_seen.items() if t < now]:
            del _stale_seen[k]
    threading.Thread(target=_clear_stale, args=(name,), daemon=True).start()


def _clear_stale(name):
    for sp, host in SPEAKER_HOSTS.items():
        try:
            uri = _tag(_soap(host, "AVTransport", "GetPositionInfo"), "TrackURI") or ""
            if not uri.endswith("/speakers/audio/" + name):
                continue
            transport = _tag(_soap(host, "AVTransport", "GetTransportInfo"), "CurrentTransportState")
            if transport in ("PLAYING", "TRANSITIONING"):
                return
            _soap(host, "AVTransport", "RemoveAllTracksFromQueue")
            log(f"cleared {sp}'s queue: left paused on an expired song link")
            return
        except Exception as e:
            log(f"checking {sp} for an expired queue failed: {e}")


# ---------------------------------------------------------------------------
# Who may use the control API
# ---------------------------------------------------------------------------

_auth_cache = {}   # sha256(header) -> (expiry, Jellyfin user id)
_auth_lock = threading.Lock()


def who(auth_header):
    """The Jellyfin user a sign-in belongs to (any account), or None."""
    if not auth_header or 'Token="' not in auth_header:
        return None
    key = hashlib.sha256(auth_header.encode()).hexdigest()
    now = time.time()
    with _auth_lock:
        hit = _auth_cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
    try:
        me = call(f"{JF_URL}/Users/Me", headers={"Authorization": auth_header}, timeout=8)
    except Exception:
        return None
    uid = me.get("Id")
    if not uid:
        return None
    with _auth_lock:
        if len(_auth_cache) > 5000:
            _auth_cache.clear()
        _auth_cache[key] = (now + AUTH_TTL, uid)
    return uid


def allowed(auth_header):
    """The phone sends its own Jellyfin sign-in. Jellyfin says whose it is;
    only the users in ALLOWED_USERS get through. Returns the user's id (the
    session keeps it: whose music it is, and whose library refills come
    from), or None."""
    uid = who(auth_header)
    return uid if uid in ALLOWED_USERS else None


# ---------------------------------------------------------------------------
# Speaker control (through Home Assistant)
# ---------------------------------------------------------------------------

# Bumped by every play request per speaker, so a slow background top-up from
# an earlier play stops instead of mixing old songs into the new queue.
_gen = {}
_gen_lock = threading.Lock()


def _bump(speaker):
    with _gen_lock:
        _gen[speaker] = _gen.get(speaker, 0) + 1
        return _gen[speaker]


def _current(speaker, gen):
    with _gen_lock:
        return _gen.get(speaker) == gen


# One queue change at a time per speaker (2026-12-05, after a review). The
# server answers requests on threads, so two Plays close together (or a Play and
# a top-up) could clear and fill the queue interleaved, a mix of both lists. Every
# change to a queue holds its speaker's lock: Play while it clears and loads,
# the background fill for the whole fill (a newer Play bumps the generation, so
# the fill gives way at the next song), each add for its songs.
_locks = {}


def _lock(speaker):
    with _gen_lock:
        return _locks.setdefault(speaker, threading.Lock())


# ---------------------------------------------------------------------------
# The session: one list per lead speaker, shared by every app (2026-12-10)
# ---------------------------------------------------------------------------
#
# The phone and the watch app can both start music on a speaker. Each used to
# keep its own idea of the list, so when one started something new the other
# went on showing (and topping up!) its old list. Now whoever starts music
# hands the whole list to this service with a token of its own (the session),
# the speaker's queue holds a stretch of it starting at list index base, and
# every answer about the speaker says which session is on. An app that sees a
# session that isn't its own asks for it (/session) and follows that list. An
# add that names an old session is refused (409), so a top-up from the old
# list can't land in the new one. Older apps send no session: their adds are
# taken as before, and the list here follows along.
#
# This service also keeps the speaker topped up itself (2026-12-10, _filler
# below): the next songs of the list as the speaker gets near the end of what
# it holds, and for Shuffle Songs (random) more random songs from the
# starter's own library once the list runs out. So the music goes on the same
# way whichever app follows it, or with none open. An app that sees "topsUp"
# in /play's answer leaves the topping up to this service.

MAX_LIST = 2000   # songs kept per session (a whole Shuffle Songs night is ~200)
_sessions = {}    # lead speaker -> {"id", "by", "user", "random", "rev", "ids", "base", "sent"}
_rev = [int(time.time())]   # bumped on every list change; apps following it fetch it again


def _bump_rev(s):
    _rev[0] += 1
    s["rev"] = _rev[0]


def _session_start(speaker, token, by, all_ids, base, sent, user=None, random=False):
    with _gen_lock:
        s = _sessions[speaker] = {"id": token or f"s{int(time.time() * 1000)}", "by": by or "",
                                  "user": user, "random": bool(random),
                                  "ids": list(all_ids)[:MAX_LIST], "base": base, "sent": sent}
        _bump_rev(s)


def session_id(speaker):
    with _gen_lock:
        s = _sessions.get(speaker)
        return s["id"] if s else None


def session_rev(speaker):
    with _gen_lock:
        s = _sessions.get(speaker)
        return s["rev"] if s else None


def session_of(speaker, user=None):
    """The session for an app. mine: started from the same Jellyfin account
    (an app only picks up its own account's music). The user id isn't given out."""
    with _gen_lock:
        s = _sessions.get(speaker)
        if not s:
            return None
        out = {k: v for k, v in s.items() if k not in ("user", "seen")}
        out["ids"] = list(s["ids"])
        out["mine"] = user is not None and s["user"] == user
        return out


def _session_added(speaker, ids, n, next_at=None):
    """n of ids went into the speaker's queue: after the song at queue position
    next_at (Play Next), or at the end. Keeps the list matching the queue."""
    if n <= 0:
        return
    with _gen_lock:
        s = _sessions.get(speaker)
        if not s:
            return
        ids = ids[:n]
        if next_at is not None:
            at = s["base"] + next_at
            s["ids"][at:at] = ids
        else:
            end = s["base"] + s["sent"]
            if s["ids"][end:end + n] != ids:   # not the list's next songs (Play Later): put them there
                s["ids"][end:end] = ids
        s["sent"] += n
        _bump_rev(s)


def _session_later(speaker, ids):
    """Play Later while the list still has songs the speaker doesn't hold yet:
    they go at the list's end, and the filler sends them when it gets there.
    False when the list is all on the speaker already (then it's a plain add)."""
    with _gen_lock:
        s = _sessions.get(speaker)
        if not s or s["base"] + s["sent"] >= len(s["ids"]):
            return False
        s["ids"].extend(ids)
        _bump_rev(s)
        return True


def _add(speaker, link):
    ha_service("media_player", "play_media", entity_id=speaker, media_content_id=link,
               media_content_type="music", enqueue="add")


def _add_rest(speaker, links, gen, ids=None):
    """Appends links in order; returns how many made it (for /add's answer).
    ids: the songs, when the session list should follow (an /add, not Play's own fill)."""
    n = 0
    with _lock(speaker):
        for link in links:
            if not _current(speaker, gen):
                break
            try:
                _add(speaker, link)
            except Exception as e:
                log(f"adding to queue failed: {e}")
                break
            n += 1
    if ids is not None:
        _session_added(speaker, ids, n)
    return n


def play(speaker, ids, start, offset, alone=False, session=None, by=None, all_ids=None, base=0,
         user=None, random=False):
    """Replace the speaker's queue with ids and start at ids[start], offset
    seconds in. Songs up to the start one go in first (so Previous works),
    the rest are added in the background so the music starts right away.
    alone: take the speaker out of any group first (music just moved to this
    one speaker; a group lead would otherwise drag its followers along, and a
    follower would hand the songs to its lead).
    session, by, all_ids, base: the shared session (see above): the app's
    token, its name, the whole list and where ids starts in it. Older apps
    send none of these: the list is then just ids."""
    gen = _bump(speaker)
    if all_ids is None:
        all_ids, base = ids, 0
    _session_start(speaker, session, by, all_ids, base, len(ids), user, random)
    links = song_links(ids)
    with _lock(speaker):
        if not _current(speaker, gen):
            return   # a newer Play came in while this one waited; it wins
        if alone:
            unjoin(speaker)
        ha_service("media_player", "clear_playlist", entity_id=speaker)
        for link in links[:start + 1]:
            _add(speaker, link)
        # play_queue counts from 0 (it's SoCo's play_from_queue underneath).
        ha_service("sonos", "play_queue", entity_id=speaker, queue_position=start)
        if offset > 2:
            # The speaker has to be playing the song before it can seek in it.
            time.sleep(1.5)
            try:
                ha_service("media_player", "media_seek", entity_id=speaker, seek_position=offset)
            except Exception as e:
                log(f"seek after start failed: {e}")
    threading.Thread(target=_add_rest, args=(speaker, links[start + 1:], gen), daemon=True).start()


class StaleSession(Exception):
    """An add for a list that's no longer playing (another app started music)."""


def add(speaker, ids, after_current=False, session=None, later=False):
    """Adds before answering and returns how many songs made it into the queue,
    so the app counts only those (it used to count a request as all sent, and a
    failure left it believing the speaker held songs it never got). Waits behind
    a Play's background fill, so its songs land after them, in order."""
    with _gen_lock:
        gen = _gen.get(speaker, 0)
        cur = _sessions.get(speaker)
        if session and cur and cur["id"] != session:
            raise StaleSession()
    if later and not after_current and _session_later(speaker, ids):
        return len(ids)
    links = song_links(ids)
    if after_current:
        return _add_next(speaker, links, gen, ids)
    return _add_rest(speaker, links, gen, ids)


# ---------------------------------------------------------------------------
# The filler: keeps every session's speaker topped up (see "The session")
# ---------------------------------------------------------------------------

FILL_EVERY = 15     # s between looks
FILL_LOW = 5        # songs left on the speaker that start a top-up
FILL_N = 25         # songs per top-up
FILL_IDLE = 6 * 3600   # s paused (or on something else) before a session is let go


def _random_ids(user, n):
    """Random songs from this user's own library view (Jellyfin applies the
    user's blocked tags with userId, checked 2026-12-10: no quartz-only song
    in 2,000 picks for a blocked account)."""
    d = jf("/Items?" + urllib.parse.urlencode({
        "userId": user, "Recursive": "true", "IncludeItemTypes": "Audio", "SortBy": "Random",
        "Limit": n, "EnableImages": "false", "EnableUserData": "false"}))
    return [it["Id"] for it in d.get("Items", [])]


def _fill_one(speaker):
    with _gen_lock:
        s = _sessions.get(speaker)
        if not s:
            return
        gen, token = _gen.get(speaker, 0), s["id"]
        end = s["base"] + s["sent"]
        more = s["ids"][end:end + FILL_N]
        random, user, sent = s["random"], s["user"], s["sent"]
    try:
        st = state(speaker)
    except Exception:
        return
    now = time.time()
    with _gen_lock:
        if _sessions.get(speaker) is not s:
            return
        ours = bool(st["songId"]) and st["songId"] in s["ids"] and not st["follows"]
        if ours and st["state"] == "playing":
            s["seen"] = now
        elif now - s.setdefault("seen", now) > FILL_IDLE:
            _sessions.pop(speaker, None)   # long quiet, or the speaker moved on: stop filling
            return
    if not ours or (st["queuePosition"] or 0) < sent - FILL_LOW:
        return
    if not more and random and user:
        more = _random_ids(user, FILL_N)
        with _gen_lock:
            if _sessions.get(speaker) is not s:
                return
            # Past MAX_LIST is fine here: an endless shuffle grows 25 songs at a time
            # and a list index has to keep matching a place in the speaker's queue.
            s["ids"].extend(more)
    if not more or session_id(speaker) != token:
        return
    _add_rest(speaker, song_links(more), gen, more)


def _filler():
    while True:
        time.sleep(FILL_EVERY)
        with _gen_lock:
            speakers_now = list(_sessions)
        for sp in speakers_now:
            try:
                _fill_one(sp)
            except Exception as e:
                log(f"topping up {sp} failed: {e}")


# The DIDL-Lite SoCo builds for a plain link (add_uri_to_queue), which is what
# HA's play_media sends for ours: no title of its own, so the speaker reads
# the song's tags like it does for the rest of the queue.
_DIDL = ('<DIDL-Lite xmlns:dc="http://purl.org/dc/elements/1.1/" '
         'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/" '
         'xmlns:r="urn:schemas-rinconnetworks-com:metadata-1-0/" '
         'xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/">'
         '<item id="" parentID="" restricted="true"><dc:title></dc:title><upnp:class>object</upnp:class>'
         '<desc id="cdudn" nameSpace="urn:schemas-rinconnetworks-com:metadata-1-0/">RINCON_AssociatedZPUDN</desc>'
         '<res protocolInfo="x-rincon-playlist:*:*:*">{uri}</res></item></DIDL-Lite>')


def _add_next(speaker, links, gen, ids=None):
    """Play Next: the links go in right after the song playing, in order.
    WHY not HA's play_media with enqueue "next": HA works out "after the song
    playing" from its own copy of the speaker's state, which runs ~30 s stale
    here (see state() below), so near a song change it would land a song off.
    The speaker is asked where it is instead, and given exact positions."""
    host = SPEAKER_HOSTS[speaker]
    n = 0
    with _lock(speaker):
        try:
            track = int(_tag(_soap(host, "AVTransport", "GetPositionInfo"), "Track") or 0)
        except Exception as e:
            log(f"play next: couldn't read the speaker's place: {e}")
            return 0
        for k, link in enumerate(links):
            if not _current(speaker, gen):
                break
            meta = escape(_DIDL.format(uri=escape(link)))
            try:
                _soap(host, "AVTransport", "AddURIToQueue",
                      f"<EnqueuedURI>{escape(link)}</EnqueuedURI><EnqueuedURIMetaData>{meta}</EnqueuedURIMetaData>"
                      f"<DesiredFirstTrackNumberEnqueued>{track + 1 + k}</DesiredFirstTrackNumberEnqueued>"
                      "<EnqueueAsNext>0</EnqueueAsNext>")
            except Exception as e:
                log(f"play next: adding to queue failed: {e}")
                break
            n += 1
    if ids is not None:
        _session_added(speaker, ids, n, next_at=track)
    return n


# Reading state goes to the speaker itself, not HA. HA's copy of a Sonos runs
# ~30 s stale when the speakers sit on another network and can't push their
# change events back to HA (they can't on my setup, on purpose), and HA's
# "refresh now" doesn't help since it believes its subscription is live.
# Asking the speaker (UPnP on :1400, the same calls HA makes, server ->
# speaker) takes ~0.1 s.

def _soap(host, service, action, args=""):
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:{service}:1"><InstanceID>0</InstanceID>{args}'
            f'</u:{action}></s:Body></s:Envelope>').encode()
    req = urllib.request.Request(
        f"http://{host}:1400/MediaRenderer/{service}/Control", data=body, method="POST",
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPACTION": f'"urn:schemas-upnp-org:service:{service}:1#{action}"'})
    with urllib.request.urlopen(req, timeout=4) as r:
        return r.read().decode()


def queue(speaker, start, count):
    """The speaker's own queue, songs start..start+count-1 (counting from 1 like
    state()'s queuePosition): which of ours each one is, None for anything else.
    For the watch app's Up Next, which (unlike the phone) didn't necessarily
    load the queue itself. Read from the speaker with ContentDirectory Browse
    of Q:0, the same list the Sonos app shows."""
    host = SPEAKER_HOSTS[speaker]
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            '<u:Browse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1"><ObjectID>Q:0</ObjectID>'
            '<BrowseFlag>BrowseDirectChildren</BrowseFlag><Filter>res</Filter>'
            f'<StartingIndex>{max(0, start - 1)}</StartingIndex><RequestedCount>{count}</RequestedCount>'
            '<SortCriteria></SortCriteria></u:Browse></s:Body></s:Envelope>').encode()
    req = urllib.request.Request(
        f"http://{host}:1400/MediaServer/ContentDirectory/Control", data=body, method="POST",
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPACTION": '"urn:schemas-upnp-org:service:ContentDirectory:1#Browse"'})
    with urllib.request.urlopen(req, timeout=6) as r:
        xml = r.read().decode()
    total = int(_tag(xml, "TotalMatches") or 0)
    didl = html.unescape(_tag(xml.replace("\n", " "), "Result") or "")
    items = []
    for m in re.finditer(r'<item id="Q:0/(\d+)".*?</item>', didl, re.S):
        ours = re.search(r"/speakers/audio/([0-9a-f]{32})\.", m.group(0))
        items.append({"pos": int(m.group(1)), "songId": ours.group(1) if ours else None})
    return {"total": total, "items": items}


def _tag(xml, tag):
    m = re.search(f"<{tag}>(.*?)</{tag}>", xml)
    return m.group(1) if m else None


def _secs(hms):
    try:
        h, m, sec = (int(x) for x in (hms or "").split(":"))
        return h * 3600 + m * 60 + sec
    except ValueError:
        return 0


_uuids = {}


def _uuid(host):
    """The speaker's Sonos id (RINCON_...), which group links point at. Fixed
    for the life of the speaker, so asked once."""
    if host not in _uuids:
        with urllib.request.urlopen(f"http://{host}:1400/xml/device_description.xml", timeout=4) as r:
            m = re.search(r"<UDN>uuid:(RINCON_[0-9A-Za-z]+)</UDN>", r.read().decode())
        _uuids[host] = m.group(1) if m else None
    return _uuids[host]


def _follows(host):
    """The speaker this one plays along with in a Sonos group, or None if it
    plays its own queue (alone, or as the group's lead). A follower's source
    is x-rincon:<lead's id>."""
    uri = _tag(_soap(host, "AVTransport", "GetMediaInfo"), "CurrentURI") or ""
    if not uri.startswith("x-rincon:"):
        return None
    lead = uri.split(":", 1)[1]
    for sp, h in SPEAKER_HOSTS.items():
        try:
            if _uuid(h) == lead:
                return sp
        except Exception:
            continue
    return None


def _lead_of(speaker):
    """Who takes this speaker's commands right now: the lead of its group, or
    itself. A follower refuses group volume (UPnP error 701)."""
    try:
        return _follows(SPEAKER_HOSTS[speaker]) or speaker
    except Exception:
        return speaker


# Grouping, one change at a time and checked (2026-12-24). Sonos takes ~3 s to
# group. An unjoin sent while the join was still going found nothing to undo
# (HA answered at once), then the join finished: Fretzpod showed one speaker,
# Sonos played on two, and the volume went to a follower, which refuses it. So
# joins and unjoins wait their turn, and each is done when the speakers
# themselves (not HA's copy) say so.
GROUP_WAIT = 4        # s for Sonos to show a change before trying again
_group_lock = threading.Lock()


def _wait_for(check):
    end = time.monotonic() + GROUP_WAIT
    while True:
        try:
            if check():
                return True
        except Exception:
            pass   # busy regrouping: ask again
        if time.monotonic() >= end:
            return False
        time.sleep(0.25)


def _is_alone(speaker):
    return not _follows(SPEAKER_HOSTS[speaker]) and not any(
        _follows(h) == speaker for sp, h in SPEAKER_HOSTS.items() if sp != speaker)


def join(lead, member):
    """member plays along with lead."""
    with _group_lock:
        done = lambda: _follows(SPEAKER_HOSTS[member]) == lead
        for _ in range(2):
            ha_service("media_player", "join", entity_id=lead, group_members=[member])
            if _wait_for(done):
                return
        raise RuntimeError("Sonos didn't group the speakers")


def unjoin(speaker):
    """speaker leaves its group; the others keep playing."""
    with _group_lock:
        done = lambda: _is_alone(speaker)
        ha_service("media_player", "unjoin", entity_id=speaker)
        if _wait_for(done):
            return
        # HA does nothing when its own copy says there's no group. This is the
        # call it would have made, straight to the speaker.
        _soap(SPEAKER_HOSTS[speaker], "AVTransport", "BecomeCoordinatorOfStandaloneGroup")
        if not _wait_for(done):
            raise RuntimeError("Sonos didn't ungroup the speaker")


def state(speaker):
    host = SPEAKER_HOSTS[speaker]
    pos = _soap(host, "AVTransport", "GetPositionInfo")
    transport = _tag(_soap(host, "AVTransport", "GetTransportInfo"), "CurrentTransportState")
    # Group volume: for one speaker it's just its volume; for a group it's the
    # Sonos app's group slider (members keep their balance). A follower may
    # refuse it (the group's volume lives on the lead); that's not an error here.
    try:
        volume = _tag(_soap(host, "GroupRenderingControl", "GetGroupVolume"), "CurrentVolume")
    except Exception:
        volume = None
    track = _tag(pos, "Track")
    # Which song, if it's one of ours: our links carry the song id. Anything
    # else (the PC stream, the Sonos app, nothing) gives None, which tells a
    # reopened Fretzpod the speaker has moved on.
    ours = re.search(r"/speakers/audio/([0-9a-f]{32})\.", _tag(pos, "TrackURI") or "")
    return {
        "songId": ours.group(1) if ours else None,
        # TRANSITIONING is the moment between songs; count it as playing.
        "state": "playing" if transport in ("PLAYING", "TRANSITIONING") else "paused",
        "volume": int(volume) / 100 if volume and volume.isdigit() else None,
        "queuePosition": int(track) if track and track.isdigit() else None,   # counts from 1
        "position": _secs(_tag(pos, "RelTime")),
        "positionAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        # Grouped under another speaker (joined from the Sonos app, Home
        # Assistant or Fretzpod), so the app can show who's playing and follow
        # the music if it moves. A follower reports no song of its own.
        "follows": _follows(host),
    }



# ---------------------------------------------------------------------------
# Watching a speaker (long poll, 2026-12-05)
# ---------------------------------------------------------------------------
#
# The app used to ask for state() every 2 s while music played on a speaker
# (~1,800 requests an hour through the public edge, plus a CORS preflight
# before every third). The speakers can't push changes to this service (they
# sit on a network that can't reach in, see above), so this service does the
# asking instead, from the inside, once a second and only while a phone
# watches. The phone holds one request open (/speakers/api/watch) that is
# answered as soon as something it shows changes: the song, play/pause,
# volume, who's grouped with whom, or a jump in position (a seek). With
# nothing changing it's answered after WATCH_HOLD s anyway, with a fresh
# position, and the phone asks again.

WATCH_EVERY = 1.0     # s between looks at a watched speaker
WATCH_HOLD = 25       # s a watch request waits for a change (nginx allows 60)
WATCH_IDLE = 30       # s without a watcher before the looking stops
SEEK_JUMP = 3         # s off from where the song should be by now = a seek

_watches = {}
_watches_lock = threading.Lock()


class _Watch:
    def __init__(self, speaker):
        self.speaker = speaker
        self.cond = threading.Condition()
        # Not 0: a phone still holding a number from before a restart shouldn't
        # match by chance and wait out a full hold.
        self.version = int(time.time() * 1000) % 1_000_000_000
        self.view = None        # state() plus "members"
        self.sampled = 0.0      # time.monotonic() of the view
        self.wanted = time.monotonic()
        self.waiting = 0
        self.done = False
        self.member_of = {}     # other speaker -> followed us at the last look
        threading.Thread(target=self.run, daemon=True).start()

    def look(self):
        v = state(self.speaker)
        for other in SPEAKERS:
            if other == self.speaker:
                continue
            try:
                self.member_of[other] = _follows(SPEAKER_HOSTS[other]) == self.speaker
            except Exception:
                pass   # unplugged or busy: keep what it was, don't flap
        v["members"] = [o for o in SPEAKERS if self.member_of.get(o)]
        v["session"] = session_id(self.speaker)
        v["sessionRev"] = session_rev(self.speaker)
        return v

    def changed(self, old, new, gap):
        if old is None:
            return True
        keys = ("songId", "state", "volume", "queuePosition", "follows", "members", "session", "sessionRev")
        if any(old.get(k) != new.get(k) for k in keys):
            return True
        expected = old["position"] + (gap if old["state"] == "playing" else 0)
        return abs(new["position"] - expected) > SEEK_JUMP

    def run(self):
        while True:
            with _watches_lock:
                if not self.waiting and time.monotonic() - self.wanted > WATCH_IDLE:
                    self.done = True
                    _watches.pop(self.speaker, None)
                    return
            t0 = time.monotonic()
            try:
                v = self.look()
            except Exception as e:
                v = None
                if self.view is not None and t0 - self.sampled > 10:
                    log(f"watching {self.speaker} failed: {e}")
            if v is not None:
                with self.cond:
                    if self.changed(self.view, v, t0 - self.sampled):
                        self.version += 1
                        self.cond.notify_all()
                    self.view, self.sampled = v, t0
            time.sleep(max(0.0, WATCH_EVERY - (time.monotonic() - t0)))

    def wait(self, since):
        """The view once its version differs from since, or after WATCH_HOLD s
        either way. None if the speaker hasn't answered in a while."""
        end = time.monotonic() + WATCH_HOLD
        with self.cond:
            while self.version == since or self.view is None:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self.cond.wait(left)
            age = time.monotonic() - self.sampled
            if self.view is None or age > 10:
                return None
            return {**self.view, "version": self.version, "ageMs": int(age * 1000)}


def watch(speaker, since):
    with _watches_lock:
        w = _watches.get(speaker)
        if w is None or w.done:
            w = _watches[speaker] = _Watch(speaker)
        w.wanted = time.monotonic()
        w.waiting += 1
    try:
        return w.wait(since)
    finally:
        with _watches_lock:
            w.waiting -= 1
            w.wanted = time.monotonic()


# ---------------------------------------------------------------------------
# Phone remote (2026-12-10): the watch app controls Fretzpod on the same
# account's phone
# ---------------------------------------------------------------------------
#
# Any Fretzflix account (not just ALLOWED_USERS: no speaker is touched). A
# phone playing music tells this service what it plays (/remote/state) and
# holds one request open for commands (/remote/commands); the watch lists the
# account's phones (/remote/players), follows one (/remote/watch) and sends it
# commands (/remote/command). WHY here and not Jellyfin's own remote control:
# that needs the phone to report every song to Jellyfin (activity log, play
# counts), which Fretzpod doesn't do on purpose (player.js "lock screen").
# Kept in memory only, per account, never logged; a phone not heard from for
# REMOTE_GONE s drops off the list.

REMOTE_HOLD = 25          # s a long poll waits
REMOTE_GONE = 90          # s without a word from a phone before it's off the list
REMOTE_CMDS = ("play", "toggle", "pause", "resume", "next", "prev", "seek", "volume", "add", "jump")
STATE_KEYS = {"songId": str, "name": str, "artist": str, "album": str, "albumId": str, "imageTag": str,
              "state": str, "position": (int, float), "duration": (int, float), "volume": (int, float),
              "canVolume": bool, "upNext": list, "index": int}

_remote = {}              # user -> {"cond", "version", "devices": {device: {...}}}
_remote_lock = threading.Lock()


def _remote_of(user):
    with _remote_lock:
        r = _remote.get(user)
        if r is None:
            r = _remote[user] = {"cond": threading.Condition(), "version": 1, "devices": {}}
        return r


def _clean_state(st):
    out = {}
    if not isinstance(st, dict):
        return out
    for k, t in STATE_KEYS.items():
        v = st.get(k)
        if isinstance(v, t) and not isinstance(v, bool) or (t is bool and isinstance(v, bool)):
            if isinstance(v, str):
                v = v[:200]
            if k == "upNext":
                v = [i for i in v if isinstance(i, str) and ID_RE.match(i)][:50]
            out[k] = v
    return out


def remote_state(user, device, name, st):
    r = _remote_of(user)
    with r["cond"]:
        d = r["devices"].setdefault(device, {"cmds": [], "seq": 0})
        d["name"] = (name or "Phone")[:60]
        d["state"] = _clean_state(st)
        d["at"] = d["seen"] = time.time()
        r["version"] += 1
        r["cond"].notify_all()


def _alive(d, now):
    return now - d.get("seen", 0) < REMOTE_GONE


def remote_players(user):
    r = _remote_of(user)
    now = time.time()
    with r["cond"]:
        return [{"device": dev, "name": d.get("name", "Phone"), "state": d.get("state") or {},
                 "ageMs": int((now - d.get("at", now)) * 1000)}
                for dev, d in r["devices"].items() if _alive(d, now)]


def remote_watch(user, device, since):
    """The phone's state once the account's version differs from since, or after the hold."""
    r = _remote_of(user)
    end = time.monotonic() + REMOTE_HOLD
    with r["cond"]:
        while r["version"] == since:
            left = end - time.monotonic()
            if left <= 0:
                break
            r["cond"].wait(left)
        now = time.time()
        d = r["devices"].get(device)
        online = bool(d) and _alive(d, now)
        return {"version": r["version"], "online": online,
                "name": d.get("name") if d else None,
                "state": (d.get("state") or {}) if online else {},
                "ageMs": int((now - d.get("at", now)) * 1000) if d else 0}


def remote_command(user, device, cmd):
    r = _remote_of(user)
    with r["cond"]:
        d = r["devices"].get(device)
        if not d or not _alive(d, time.time()):
            return False
        d["seq"] += 1
        cmd["n"] = d["seq"]
        cmd["t"] = time.time()
        d["cmds"] = [c for c in d["cmds"] if time.time() - c["t"] < 60][-19:] + [cmd]
        r["cond"].notify_all()
        return True


def remote_commands(user, device, after):
    """Commands for this phone numbered past after; waits up to the hold for one."""
    r = _remote_of(user)
    end = time.monotonic() + REMOTE_HOLD
    with r["cond"]:
        d = r["devices"].setdefault(device, {"cmds": [], "seq": 0, "name": "Phone"})
        if after < 0 or after > d["seq"]:
            # First ask (or a number from before a restart): just where the numbering is.
            d["seen"] = time.time()
            return {"cmds": [], "last": d["seq"]}
        while True:
            d["seen"] = time.time()
            new = [c for c in d["cmds"] if c["n"] > after and time.time() - c["t"] < 60]
            left = end - time.monotonic()
            if new or left <= 0:
                return {"cmds": [{k: v for k, v in c.items() if k != "t"} for c in new], "last": d["seq"]}
            r["cond"].wait(left)


COMMANDS = {
    "play": ("media_player", "media_play", None),
    "pause": ("media_player", "media_pause", None),
    "next": ("media_player", "media_next_track", None),
    "prev": ("media_player", "media_previous_track", None),
    "seek": ("media_player", "media_seek", "seek_position"),
    "jump": None,     # play the speaker's queue from song N (counting from 1), below
    "volume": None,   # straight to the speaker, below
}


def command(speaker, cmd, value):
    # The app can be a moment behind on who leads the group.
    speaker = _lead_of(speaker)
    if cmd == "volume":
        # HA only sets one speaker's own volume; the group volume lives on the
        # group's lead speaker. 0..1 from the app, 0..100 on the speaker.
        v = max(0, min(100, round(float(value) * 100)))
        _soap(SPEAKER_HOSTS[speaker], "GroupRenderingControl", "SetGroupVolume", f"<DesiredVolume>{v}</DesiredVolume>")
        return
    if cmd == "jump":
        # play_queue counts from 0 (SoCo's play_from_queue underneath).
        ha_service("sonos", "play_queue", entity_id=speaker, queue_position=max(0, int(value) - 1))
        return
    domain, service, field = COMMANDS[cmd]
    data = {"entity_id": speaker}
    if field:
        data[field] = float(value)
    ha_service(domain, service, **data)


def speakers():
    out = []
    for sp in SPEAKERS:
        try:
            s = ha(f"states/{sp}")
            out.append({"id": sp, "name": s["attributes"].get("friendly_name", sp), "state": s["state"]})
        except Exception:
            out.append({"id": sp, "name": sp, "state": "unavailable"})
    return out


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

PASS_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified", "ETag")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "fretzpod-speakers"
    sys_version = ""

    def log_message(self, *args):
        pass   # no request log, on purpose (see top of file)

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def deny(self, code=404):
        self.send_json(code, {"error": "not found" if code == 404 else "not allowed"})

    # ---- song links (fetched by the speakers from PUBLIC_BASE) ----

    def audio(self, head):
        name = self.path.rsplit("/", 1)[-1].split("?")[0]
        link = check_link(name)
        if link == "expired":
            clear_stale(name)
            return self.deny()
        if not link:
            return self.deny()
        sid, mode = link
        if mode == "o":
            url = f"{JF_URL}/Audio/{sid}/stream?static=true"
        else:
            url = f"{JF_URL}/Audio/{sid}/stream.mp3?" + urllib.parse.urlencode(
                {"static": "false", "AudioCodec": "mp3", "AudioBitRate": "320000"})
        headers = {"Authorization": JF_AUTH}
        # Byte ranges only make sense on the original file; a conversion is
        # made on the fly and has no fixed bytes to point into.
        if mode == "o" and self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        req = urllib.request.Request(url, method="HEAD" if head else "GET", headers=headers)
        try:
            up = urllib.request.urlopen(req, timeout=30)
        except urllib.error.HTTPError as e:
            if e.code == 416:
                up = e
            else:
                log(f"song fetch failed: {e.code}")
                return self.deny(502)
        except Exception as e:
            log(f"song fetch failed: {e}")
            return self.deny(502)
        with up:
            self.send_response(up.status)
            for h in PASS_HEADERS:
                if up.headers.get(h):
                    self.send_header(h, up.headers[h])
            length = up.headers.get("Content-Length")
            if not length:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if head:
                return
            try:
                while chunk := up.read(64 * 1024):
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass   # the speaker skipped or seeked; it asks again

    def do_HEAD(self):
        if self.path.startswith("/speakers/audio/"):
            return self.audio(head=True)
        self.deny()

    # ---- control API (both copies; only allowed Jellyfin accounts) ----

    def api_ok(self):
        self.user = allowed(self.headers.get("Authorization", ""))
        if not self.user:
            self.deny(403)
            return False
        return True

    def speaker_arg(self, value):
        if value not in SPEAKERS:
            self.deny(404)
            return None
        return value

    def remote_ok(self):
        self.user = who(self.headers.get("Authorization", ""))
        if not self.user:
            self.deny(403)
            return False
        return True

    @staticmethod
    def device_arg(value):
        return value if isinstance(value, str) and 0 < len(value) <= 64 else None

    def remote_get(self):
        if not self.remote_ok():
            return None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        num = lambda k: int((q.get(k) or ["-1"])[0]) if (q.get(k) or ["-1"])[0].lstrip("-").isdigit() else -1
        dev = self.device_arg((q.get("device") or [""])[0])
        if u.path == "/speakers/api/remote/players":
            return self.send_json(200, remote_players(self.user))
        if u.path == "/speakers/api/remote/watch" and dev:
            return self.send_json(200, remote_watch(self.user, dev, num("since")))
        if u.path == "/speakers/api/remote/commands" and dev:
            return self.send_json(200, remote_commands(self.user, dev, num("after")))
        return self.deny()

    def remote_post(self, raw):
        if not self.remote_ok():
            return None
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return self.send_json(400, {"error": "bad request"})
        dev = self.device_arg(body.get("device"))
        if not dev:
            return self.send_json(400, {"error": "bad request"})
        if self.path == "/speakers/api/remote/state":
            name = body.get("name") if isinstance(body.get("name"), str) else None
            remote_state(self.user, dev, name, body.get("state"))
            return self.send_json(200, {"ok": True})
        if self.path == "/speakers/api/remote/command" and body.get("cmd") in REMOTE_CMDS:
            cmd = {"cmd": body["cmd"]}
            v = body.get("value")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                cmd["value"] = v
            if body["cmd"] in ("play", "add"):
                ids = [i for i in (body.get("ids") or []) if isinstance(i, str) and ID_RE.match(i)][:MAX_LIST]
                if not ids:
                    return self.send_json(400, {"error": "bad request"})
                cmd["ids"] = ids
                cmd["start"] = max(0, min(int(body.get("start") or 0), len(ids) - 1))
                cmd["next"] = bool(body.get("next"))
                cmd["endless"] = bool(body.get("random"))   # Shuffle Songs: keep it going
            if not remote_command(self.user, dev, cmd):
                return self.send_json(404, {"error": "that phone isn't there"})
            return self.send_json(200, {"ok": True})
        return self.deny()

    def do_GET(self):
        if self.path.startswith("/speakers/audio/"):
            return self.audio(head=False)
        if self.path == "/healthz":
            return self.send_json(200, {"ok": True})
        if self.path.startswith("/speakers/api/remote/"):
            return self.remote_get()
        if not self.path.startswith("/speakers/api/"):
            return self.deny()
        if not self.api_ok():
            return None
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        try:
            if u.path == "/speakers/api/list":
                return self.send_json(200, speakers())
            if u.path == "/speakers/api/state":
                sp = self.speaker_arg((q.get("speaker") or [""])[0])
                return sp and self.send_json(200, state(sp))
            if u.path == "/speakers/api/session":
                # The list playing on the speaker and who started it, for an app
                # that sees a session it didn't start (see "The session" above).
                sp = self.speaker_arg((q.get("speaker") or [""])[0])
                return sp and self.send_json(200, session_of(sp, self.user)
                                             or {"id": None, "ids": [], "base": 0, "sent": 0, "by": "", "mine": False})
            if u.path == "/speakers/api/queue":
                sp = self.speaker_arg((q.get("speaker") or [""])[0])
                if not sp:
                    return None
                try:
                    start = max(1, int((q.get("from") or ["1"])[0]))
                    count = max(1, min(100, int((q.get("count") or ["50"])[0])))
                except ValueError:
                    return self.send_json(400, {"error": "bad request"})
                return self.send_json(200, queue(sp, start, count))
            if u.path == "/speakers/api/watch":
                sp = self.speaker_arg((q.get("speaker") or [""])[0])
                if not sp:
                    return None
                try:
                    since = int((q.get("since") or ["-1"])[0])
                except ValueError:
                    since = -1
                v = watch(sp, since)
                return self.send_json(200, v) if v else self.send_json(502, {"error": "the speaker didn't answer"})
        except Exception as e:
            log(f"api failed: {e}")
            return self.send_json(502, {"error": "home assistant didn't answer"})
        self.deny()

    def do_POST(self):
        # Read the body before anything can refuse the request: an unread body
        # stays on the connection and gets parsed as the next request.
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if 0 < n <= 128 * 1024 else b""
        except Exception:
            n, raw = 0, b""
        if n > 128 * 1024:   # a session's whole list (2,000 ids) is ~70 KB
            self.close_connection = True
            return self.send_json(413, {"error": "too big"})
        if self.path.startswith("/speakers/api/remote/"):
            return self.remote_post(raw)
        if not self.path.startswith("/speakers/api/"):
            return self.deny()
        if not self.api_ok():
            return None
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            return self.send_json(400, {"error": "bad request"})
        sp = self.speaker_arg(body.get("speaker"))
        if not sp:
            return None
        ids = [i for i in (body.get("ids") or []) if isinstance(i, str) and ID_RE.match(i)][:MAX_ITEMS]
        try:
            if self.path == "/speakers/api/play" and ids:
                start = max(0, min(int(body.get("start") or 0), len(ids) - 1))
                # The shared session (optional, newer apps): a token, the app's
                # name, the whole list and where ids sits in it.
                all_ids = body.get("all")
                if isinstance(all_ids, list):
                    all_ids = [i for i in all_ids if isinstance(i, str) and ID_RE.match(i)][:MAX_LIST]
                else:
                    all_ids = None
                base = int(body.get("base") or 0) if all_ids else 0
                token = body.get("session") if isinstance(body.get("session"), str) else None
                by = body.get("by") if isinstance(body.get("by"), str) else None
                play(sp, ids, start, float(body.get("offset") or 0), bool(body.get("alone")),
                     session=(token or "")[:64] or None, by=(by or "")[:32] or None, all_ids=all_ids, base=base,
                     user=self.user, random=bool(body.get("random")))
                return self.send_json(200, {"ok": True, "session": session_id(sp), "topsUp": True})
            # Both speakers at once: Sonos groups them, the lead's queue plays
            # on both in sync. join: member follows speaker (the lead).
            if self.path == "/speakers/api/join":
                member = body.get("member")
                if member not in SPEAKERS or member == sp:
                    return self.deny()
                join(sp, member)
                return self.send_json(200, {"ok": True})
            if self.path == "/speakers/api/unjoin":
                unjoin(sp)
                return self.send_json(200, {"ok": True})
            if self.path == "/speakers/api/add" and ids:
                token = body.get("session") if isinstance(body.get("session"), str) else None
                try:
                    return self.send_json(200, {"ok": True, "added": add(sp, ids, bool(body.get("next")), token,
                                                                         bool(body.get("later")))})
                except StaleSession:
                    return self.send_json(409, {"error": "another app started music", "session": session_id(sp)})
            if self.path == "/speakers/api/command" and body.get("cmd") in COMMANDS:
                command(sp, body["cmd"], body.get("value") or 0)
                return self.send_json(200, {"ok": True})
        except Exception as e:
            log(f"api failed: {e}")
            return self.send_json(502, {"error": "home assistant didn't answer"})
        self.send_json(400, {"error": "bad request"})


if __name__ == "__main__":
    # As the container's first process, Python ignores SIGTERM unless told
    # otherwise, so every restart would wait out the 30 s grace period.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    log(f"listening on :8080 for {len(SPEAKERS)} speakers")
    threading.Thread(target=_filler, daemon=True).start()
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
