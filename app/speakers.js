// Speakers: Fretzpod playing on Sonos speakers through Home Assistant
// (optional; allowed accounts only). DESIGN.md "Speakers".
//
// The phone never sends audio to a speaker. It asks fretzpod-speakers (through
// this page's own nginx, /speakers/api/) to load songs into the speaker's own
// queue; the speaker then downloads each song by itself. So while a speaker
// plays, this page is a remote control: it watches the speaker's state and
// maps the speaker's queue position back onto Fretzpod's queue. Watching is
// one request held open (speakers.py watch), answered when something changes
// or after 25 s; it was a request every 2 s until 0.35.0.
//
// SpeakerPlayer has the same face as Player (current, index, queue, paused,
// position(), play(), next(), ...), and Output sits in front of both, so the
// menus, Now Playing and the wheel don't care where the music is.
//
// The speakers keep playing when the app closes, but Android reloads the page
// when it's opened again. So the speaker session (which speakers, the queue,
// where the speaker's queue sits in it) is saved on the phone and picked back
// up on open (without it, reopening showed "This phone" and no Now
// Playing). Gone again on This phone, Sign Out, or when the speaker turns out
// to be playing something else. It holds song names, only on an allowed account's own phone.
import * as api from './api.js';
import { arrange } from './player.js';
import { log, store, Emitter, newId } from './util.js';

const TICK_MS = 2000;     // progress redraw between answers (car mode listens for 'tick')
const RETRY_MS = 2000;    // after a failed watch, before asking again
const WATCH_LIMIT_MS = 40000;   // a watch is answered within 25 s; past this it's stuck (Wi-Fi dropped)
const BEHIND = 5;      // songs before the current one loaded too, so Previous works
const AHEAD = 40;      // songs after it loaded at the start
const TOPUP = 25;      // added when the speaker gets within LOW songs of the end
const LOW = 5;
const SAVE_KEY = 'fp.speakers';
const MAX_ADD = 60;    // songs per add request (speakers.py MAX_ITEMS)
const ADD_LIMIT_MS = 65000;   // an add answers once its songs are in (nginx allows 60 s)
const LINK_LIFE_MS = 11 * 3600e3;   // song links last 12 h (speakers.py); reload before then
const GRACE_MS = 15000;             // after a load, the speaker may still show its old track
const REGROUP_MS = 8000;            // after a join or leave here, Sonos needs a moment to catch up
const LIST_MAX = 2000;              // songs sent as the session's list (speakers.py MAX_LIST)
const LIST_BEHIND = 100;            // of them, before the window (Previous past the window)

const call = (path, body, signal) => api.podCall('speakers', path, body, signal);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

// The speakers this person may use, or [] (friends, the dev server, or the
// service being down all land here). Works on both copies: the account is
// the lock, not the address.
export async function listSpeakers() {
  if (!api.getSession() || !api.HELPERS) return [];
  try { return await call('list'); } catch { return []; }
}

class SpeakerPlayer extends Emitter {
  constructor(speaker, opts) {
    super();
    this.speaker = speaker;       // {id, name}: the lead; its queue is what plays
    this.members = [speaker];     // every speaker playing it (Sonos group)
    this.solo = true;             // first load takes the lead out of any old group
    this.opts = opts;             // same as Player's: repeat()
    this.queue = [];
    this.index = -1;
    this.refill = null;
    this.base = 0;                // Fretzpod queue index of the speaker's first queued song
    this.sent = 0;                // how many songs the speaker's queue holds
    this.st = { state: 'idle', position: 0, at: 0 };
    this.vol = null;
    this.volTimer = null;
    this.timer = null;            // the tick interval; also "watching" while set
    this.abort = null;            // calls off the watch request in flight
    this.growing = false;
    this.basic = false;
    this.loadedAt = 0;
    this.notOurs = 0;             // answers in a row where the speaker played something else
    this.polls = 0;               // answers taken
    this.regroupedAt = 0;         // last join/leave done from here, or handoff followed
    this.all = null;              // every speaker this account may use, asked once
    // The shared session (speakers.py, 2026-12-10): the token of the list this
    // phone follows. Another app (the watch) starting music changes the
    // speaker's session; the phone then takes that list instead of its own.
    this.session = null;
    this.rev = null;              // the session list's revision this phone has (speakers.py sessionRev)
    this.serverTops = false;      // the service tops the speaker up itself (newer speakers.py)
    this.adopting = false;
  }

  // ---------- surviving a reopened app ----------

  save() {
    const keep = (x) => ({
      Id: x.Id, Name: x.Name, AlbumArtist: x.AlbumArtist, Artists: x.Artists, Album: x.Album,
      AlbumId: x.AlbumId, AlbumPrimaryImageTag: x.AlbumPrimaryImageTag, RunTimeTicks: x.RunTimeTicks, HasLyrics: x.HasLyrics,
    });
    store.set(SAVE_KEY, JSON.stringify({
      lead: this.speaker, members: this.members, queue: this.queue.map(keep),
      index: this.index, base: this.base, sent: this.sent, loadedAt: this.loadedAt, session: this.session,
      serverTops: this.serverTops,
      // Shuffle Songs keeps topping itself up with random songs.
      random: !!this.refill && !this.refill.dj,
    }));
  }

  static restore(opts) {
    if (!api.getSession()) return null;
    let d = null;
    try { d = JSON.parse(store.get(SAVE_KEY, 'null')); } catch { /* bad save: start fresh */ }
    if (!d || !d.lead || !Array.isArray(d.queue) || !d.queue.length || !(d.index >= 0)) return null;
    const sp = new SpeakerPlayer(d.lead, opts);
    Object.assign(sp, {
      members: d.members?.length ? d.members : [d.lead],
      queue: d.queue, index: d.index, base: d.base || 0, sent: d.sent || 0, loadedAt: d.loadedAt || 0, solo: false,
      session: d.session || null, serverTops: !!d.serverTops,
    });
    if (d.random) sp.refill = () => api.randomSongs(100).then((r) => r.Items);
    sp.st = { state: 'paused', position: 0, at: Date.now() };   // until the first answer
    log(`back on ${sp.outputName}`);
    return sp;
  }

  get outputName() { return this.members.map((m) => m.name).join(' + '); }

  get current() { return this.queue[this.index] || null; }
  get playing() { return this.index >= 0; }
  get paused() { return this.st.state !== 'playing'; }

  // The speaker reports where it was at some moment; count on from there.
  position() {
    const s = this.st;
    const run = s.state === 'playing' ? (Date.now() - s.at) / 1000 : 0;
    return Math.max(0, Math.min((s.position || 0) + run, this.duration()));
  }
  duration() { return this.current ? this.current.RunTimeTicks / 1e7 : 0; }

  get canVolume() { return true; }   // Sonos group volume over UPnP
  get volume() { return this.vol ?? 0.3; }
  // Wheel turns come fast; the speaker gets the latest value at most ~4x a second.
  set volume(v) {
    this.vol = Math.min(1, Math.max(0, v));
    if (this.volTimer) return;
    this.volTimer = setTimeout(() => {
      this.volTimer = null;
      this.cmd('volume', this.vol);
    }, 250);
  }

  cmd(cmd, value) {
    return call('command', { speaker: this.speaker.id, cmd, value }).catch((e) => log(`speaker ${cmd}: ${e.message}`));
  }

  // ---------- controls ----------

  play(items, index = 0, { shuffle = false, refill = null, offset = 0 } = {}) {
    const a = arrange(items, index, shuffle);
    this.queue = a.queue;
    this.refill = refill;
    this.load(a.index, offset);
  }

  // The hold menu's Play Next and Play Later (ui.js), same as the phone's.
  // Songs past the window the speaker holds get there by topUp(); ones
  // inside it go into the speaker's queue right after the song playing
  // (speakers.py add with next), so the music doesn't stop or restart.
  playNext(items) {
    if (!this.playing) { this.play(items, 0); return; }
    const at = this.index + 1;
    const inWindow = at < this.base + this.sent;
    // One add request takes MAX_ADD songs, and a second one couldn't land in
    // the middle in the right order, so a bigger pick (an artist's All Songs)
    // only puts its first MAX_ADD next.
    if (inWindow) items = items.slice(0, MAX_ADD);
    this.queue.splice(at, 0, ...items);
    this.save();
    if (!inWindow) return;
    // Counted when the speaker says they're in (speakers.py add answers with
    // how many). Any that didn't make it move to just past what the speaker
    // holds, so topUp() sends them next instead of the list and speaker
    // disagreeing about what comes after this song.
    // topUp() waits (growing) until these are counted, or it would read the
    // window before them and send a song the speaker already has.
    const loaded = this.loadedAt;
    this.growing = true;
    call('add', { speaker: this.speaker.id, ids: items.map((x) => x.Id), next: true, session: this.session }, AbortSignal.timeout(ADD_LIMIT_MS))
      .then((r) => r.added ?? items.length, (e) => { log(`speaker add: ${e.message}`); if (e.status === 409) this.adopt(this.speaker); return 0; })
      .then((n) => {
        if (this.loadedAt !== loaded) return;   // a new Play replaced the queue meanwhile
        const missed = items.slice(n);
        if (missed.length) {
          const from = this.queue.indexOf(missed[0]);
          if (from >= 0) this.queue.splice(from, missed.length);
          this.queue.splice(this.base + this.sent + n, 0, ...missed);
        }
        this.sent += n;
        this.save();
      })
      .finally(() => { this.growing = false; });
  }

  playLater(items) {
    if (!this.playing) { this.play(items, 0); return; }
    this.queue.push(...items);
    this.save();
    if (!this.serverTops) { this.topUp(); return; }
    // The service holds the list: they go at its end there (the next watch
    // answer brings the list back with them in place).
    call('add', { speaker: this.speaker.id, ids: items.slice(0, MAX_ADD).map((x) => x.Id), later: true, session: this.session },
      AbortSignal.timeout(ADD_LIMIT_MS))
      .catch((e) => { log(`speaker add: ${e.message}`); if (e.status === 409) this.adopt(this.speaker); });
  }

  // Up Next (ui.js UpNext), same as the phone's. The speaker holds its own
  // copy of the next AHEAD songs and has no "take one out", so a change
  // inside that window loads the window again at the same spot (a short
  // pause in the music); past it, only the queue here changes.
  get upNextFrom() { return this.playing ? this.index + 1 : this.queue.length; }

  remove(qi) {
    if (!this.playing || qi < this.upNextFrom || qi >= this.queue.length) return false;
    const inWindow = qi < this.base + this.sent;
    this.queue.splice(qi, 1);
    if (inWindow) this.load(this.index, this.position()); else this.save();
    return true;
  }

  moveNext(qi) {
    const at = this.upNextFrom;
    if (!this.playing || qi <= at || qi >= this.queue.length) return qi === at;
    const inWindow = qi < this.base + this.sent;
    const [item] = this.queue.splice(qi, 1);
    if (!inWindow) { this.playNext([item]); return true; }
    this.queue.splice(at, 0, item);
    this.load(this.index, this.position());
    return true;
  }

  jump(qi) {
    if (!this.playing || qi < 0 || qi >= this.queue.length) return;
    this.load(qi);
  }

  // Loads a window of the queue into the speaker and starts at song qi.
  load(qi, offset = 0) {
    this.index = qi;
    this.base = Math.max(0, qi - BEHIND);
    const ids = this.queue.slice(this.base, qi + 1 + AHEAD).map((s) => s.Id);
    this.sent = ids.length;
    this.st = { state: 'playing', position: offset, at: Date.now() };
    this.loadedAt = Date.now();
    this.notOurs = 0;
    this.save();
    this.emit('song');
    this.emit('state');
    const alone = this.solo;
    this.solo = false;
    this.startPolling();
    // The whole list goes along (up to LIST_MAX around the window), so another
    // app can follow it; base: where the window starts in what's sent.
    this.session = newId(8);
    const from = Math.max(0, this.base - LIST_BEHIND);
    const all = this.queue.slice(from, from + LIST_MAX).map((s) => s.Id);
    this.rev = null;
    const token = this.session;
    return call('play', { speaker: this.speaker.id, ids, start: qi - this.base, offset, alone,
      session: token, by: 'phone', all, base: this.base - from, random: !!this.refill && !this.refill.dj })
      .then((r) => {
        // Newer service: it keeps the speaker topped up (and an endless shuffle going) itself.
        if (r && r.topsUp && this.session === token) { this.serverTops = true; this.save(); }
        return r;
      })
      .then(() => log(`playing on ${this.speaker.name}`))
      .catch((e) => { log(`speaker play: ${e.message}`); this.st.state = 'idle'; this.emit('state'); });
  }

  toggle() {
    if (!this.playing) return;
    const pause = !this.paused;
    // Paused for most of a day: the links in the speaker's queue are about to
    // run out, so load fresh ones at the same spot instead of resuming.
    if (!pause && Date.now() - this.loadedAt > LINK_LIFE_MS) { this.load(this.index, this.position()); return; }
    this.st = { state: pause ? 'paused' : 'playing', position: this.position(), at: Date.now() };
    this.emit('state');
    this.cmd(pause ? 'pause' : 'play');
  }

  next() {
    if (!this.playing) return;
    if (this.index + 1 >= this.base + this.sent) {
      // Past what the speaker holds (end of the list): Repeat All starts over.
      if (this.opts.repeat() === 'all' && this.queue.length) this.load(0);
      return;
    }
    this.cmd('next');
  }

  // Like the iPod: more than 3 s in restarts the song, otherwise goes back one.
  prev() {
    if (!this.playing) return;
    if (this.position() > 3) { this.seek(0); return; }
    if (this.index > this.base) { this.cmd('prev'); return; }
    if (this.index > 0) this.load(this.index - 1);    // before the loaded window
    else this.seek(0);
  }

  seek(sec) {
    if (!this.playing) return;
    sec = Math.max(0, Math.min(sec, this.duration() - 1));
    this.st = { ...this.st, position: sec, at: Date.now() };
    this.emit('tick');
    this.cmd('seek', sec);
  }

  // Stops following the speaker. pause: also pause it (handing the music on).
  stop(pause = true) {
    clearInterval(this.timer);
    this.timer = null;
    this.abort?.abort();
    if (pause && this.playing) this.cmd('pause');
    store.del(SAVE_KEY);
    this.queue = [];
    this.index = -1;
    this.emit('song');
    this.emit('state');
  }

  // ---------- both speakers ----------

  // Another speaker joins in: Sonos plays the lead's queue on it too, in
  // sync, with no restart.
  join(sp) {
    this.members.push(sp);
    this.regroupedAt = Date.now();
    this.save();
    this.emit('song');
    call('join', { speaker: this.speaker.id, member: sp.id }).catch((e) => log(`speaker join: ${e.message}`));
  }

  // A speaker drops out; the rest keep playing. Even the lead (whose queue is
  // playing) just leaves: Sonos hands the queue and the spot to a speaker that
  // stays, mid-song, with no restart, and we follow it.
  leave(sp) {
    if (this.members.length < 2) return;
    this.members = this.members.filter((m) => m.id !== sp.id);
    if (sp.id === this.speaker.id) this.speaker = this.members[0];
    this.regroupedAt = Date.now();
    this.save();
    this.emit('song');
    call('unjoin', { speaker: sp.id }).catch((e) => log(`speaker unjoin: ${e.message}`));
  }

  // ---------- speakers grouped from elsewhere ----------
  //
  // Home Assistant's speaker tiles, and the Sonos app, can add or drop a
  // speaker too. Dropping the lead hands the music to the other speaker, so
  // the lead we watch goes quiet (or starts following another speaker) while
  // our songs play on elsewhere. These keep up with that.

  async others() {
    if (!this.all) {
      try { this.all = await call('list'); } catch { return []; }
    }
    return this.all.filter((sp) => sp.id !== this.speaker.id).map((sp) => ({ id: sp.id, name: sp.name }));
  }

  // Another speaker now plays our queue on its own (Sonos moved the music to
  // it): make it the lead. Returns whether it did.
  async followMusic() {
    for (const sp of await this.others()) {
      let o;
      try { o = await call('state?speaker=' + encodeURIComponent(sp.id)); } catch { continue; }
      const ours = o.songId && this.queue.some((x, i) => i >= this.base && x.Id === o.songId);
      if (o.state === 'playing' && !o.follows && ours) {
        log(`the music moved to ${sp.name}`);
        this.speaker = sp;
        this.members = [sp];
        this.regroupedAt = Date.now();
        this.notOurs = 0;
        this.save();
        this.emit('song');   // its members come with the first watch answer about it
        return true;
      }
    }
    return false;
  }

  // Which speakers play along with the lead right now, for the name shown
  // ("Living Room + Sunroom"). ids: the speakers following the lead, from
  // the watch answer.
  async setMembers(lead, ids) {
    const now = [lead, ...(await this.others()).filter((sp) => ids.includes(sp.id))];
    if (this.speaker !== lead || Date.now() - this.regroupedAt < REGROUP_MS) return;
    const key = (list) => list.map((m) => m.id).join();
    if (key(now) === key(this.members)) return;
    this.members = now;
    this.save();
    this.emit('song');
  }

  // ---------- following the speaker ----------

  startPolling() {
    if (this.timer) return;
    const run = this.timer = setInterval(() => this.emit('tick'), TICK_MS);
    this.follow(run);
  }

  // One watch request at a time while run is the current timer. A change of
  // lead (followMusic, leave) shows up as an answer for the old lead, which
  // is dropped, and the next ask is about the new one.
  async follow(run) {
    let since = -1;
    let asked = null;
    while (this.timer === run) {
      const lead = this.speaker;
      if (lead !== asked) { since = -1; asked = lead; }
      const ctrl = this.abort = new AbortController();
      const limit = setTimeout(() => ctrl.abort(), WATCH_LIMIT_MS);
      let s;
      try {
        s = await call(`watch?speaker=${encodeURIComponent(lead.id)}&since=${since}`, undefined, ctrl.signal);
      } catch {
        if (this.timer === run) await wait(RETRY_MS);
        continue;
      } finally {
        clearTimeout(limit);
      }
      if (this.timer !== run || this.speaker !== lead) continue;
      since = s.version;
      await this.take(s, lead);
    }
  }

  // One answer about the lead: what it plays, where, and who plays along.
  async take(s, lead) {
    if (!this.playing || this.speaker !== lead) return;
    // The lead went quiet while we thought it played (or on the first look
    // after reopening), or it now follows another speaker: the music may have
    // moved to the other speaker. Not within a moment of our own join/leave,
    // while Sonos is still regrouping.
    const quiet = s.state !== 'playing' && (this.st.state === 'playing' || this.polls === 0);
    if ((s.follows || quiet) && Date.now() - this.regroupedAt > REGROUP_MS / 2 && await this.followMusic()) return;
    this.polls++;
    if (s.members) this.setMembers(lead, s.members);
    if (this.vol === null && s.volume !== null) this.vol = s.volume;
    const was = this.st.state;
    this.st = {
      state: s.state,
      position: s.position || 0,
      // ageMs: how old the speaker's answer is, by the server's own clock,
      // so a phone whose clock is off still counts on from the right spot.
      at: Date.now() - (s.ageMs || 0),
    };
    // Which song: the speaker's current track is one of our links, which
    // carry the song id. Matched near where the queue position says first,
    // since a playlist can hold the same song twice.
    if (s.songId) {
      this.notOurs = 0;
      if (!this.current || this.current.Id !== s.songId) {
        const guess = this.base + (s.queuePosition || 1) - 1;
        const qi = this.queue[guess] && this.queue[guess].Id === s.songId
          ? guess : this.queue.findIndex((x, i) => i >= this.base && x.Id === s.songId);
        if (qi >= 0) {
          this.index = qi;
          this.save();
          this.emit('song');
        }
      }
    } else if (Date.now() - this.loadedAt > GRACE_MS && Date.now() - this.regroupedAt > REGROUP_MS
               && ++this.notOurs >= 2) {
      // Twice in a row on something that isn't ours (the PC stream, the Sonos
      // app, grouped under another speaker): the speakers moved on. Let go
      // without pausing whatever they're playing now.
      log('the speakers are playing something else now');
      this.stop(false);
      this.emit('gone');
      return;
    }
    if (s.state !== was) this.emit('state');
    // Another app started music here (its session, not ours): follow its list.
    // Not right after our own Play, whose session the speaker may not show yet.
    // Our own session's list changed there (a top-up, a Play Later): fetch it again.
    if (s.session && (s.session !== this.session || (this.serverTops && s.sessionRev !== this.rev))
        && Date.now() - this.loadedAt > GRACE_MS / 3) {
      await this.adopt(lead, s);
      return;
    }
    this.topUp();
    this.emit('tick');
  }

  // Takes the speaker's session as this phone's list: music another app on
  // this account (the watch) started, or this phone's own list after the
  // service topped it up. Another account's music: let go (it's theirs).
  // Songs come from Jellyfin by id (only ones not already here); the speaker's
  // queue holds the stretch of the list from base on.
  async adopt(lead, s = null) {
    if (this.adopting) return;
    this.adopting = true;
    try {
      const r = await call('session?speaker=' + encodeURIComponent(lead.id));
      if (this.speaker !== lead) return;
      if (!r.id || !r.ids?.length) return;
      if (!r.mine) {
        log('someone else is playing on the speakers now');
        this.stop(false);
        this.emit('gone');
        return;
      }
      const same = r.id === this.session;
      const known = new Map(this.queue.map((x) => [x.Id, x]));
      const missing = [...new Set(r.ids.filter((id) => !known.has(id)))];
      if (missing.length) for (const x of await api.itemsByIds(missing)) known.set(x.Id, x);
      const queue = [];
      let base = r.base;
      r.ids.forEach((id, i) => {
        const it = known.get(id);
        if (it) queue.push(it);
        else if (i < r.base) base--;   // a song Jellyfin no longer has: the window starts one earlier
      });
      if (!queue.length || this.speaker !== lead) return;
      this.queue = queue;
      this.base = Math.max(0, base);
      this.sent = r.sent;
      this.rev = r.rev ?? null;
      this.serverTops = true;   // a service with sessions tops up too
      if (!same) {
        this.session = r.id;
        this.loadedAt = Date.now();
        // Shuffle Songs goes on endlessly (the service adds the songs); kept
        // here too so This phone carries it on the same way.
        this.refill = r.random ? () => api.randomSongs(100).then((x) => x.Items) : null;
        log(`following the list ${r.by ? `the ${r.by}` : 'another app'} started`);
      }
      const st = s || await call('state?speaker=' + encodeURIComponent(lead.id)).catch(() => null);
      const guess = this.base + ((st && st.queuePosition) || 1) - 1;
      const qi = st && st.songId && this.queue[guess]?.Id !== st.songId
        ? this.queue.findIndex((x, i) => i >= this.base && x.Id === st.songId) : guess;
      this.index = Math.max(0, Math.min(this.queue.length - 1, qi >= 0 ? qi : guess));
      this.save();
      this.emit('song');
      this.emit('state');
    } catch (e) {
      log(`speaker session: ${e.message}`);
    } finally {
      this.adopting = false;
    }
  }

  // Keeps a few songs queued ahead on the speaker, the way the phone keeps
  // 90 s of audio ahead.
  async topUp() {
    if (this.serverTops) return;   // the service does it (speakers.py _filler)
    const end = this.base + this.sent;
    if (end - this.index > LOW || this.growing) return;
    if (end >= this.queue.length && this.refill) {
      this.growing = true;
      try { this.queue.push(...await this.refill()); } catch (e) { log(`refill: ${e.message}`); }
      this.growing = false;
    }
    const more = this.queue.slice(end, end + TOPUP).map((s) => s.Id);
    if (!more.length) return;
    // One top-up at a time; counted only as the speaker confirms them, so a
    // failed one is simply tried again on a later tick.
    this.growing = true;
    const loaded = this.loadedAt;
    try {
      const r = await call('add', { speaker: this.speaker.id, ids: more, session: this.session }, AbortSignal.timeout(ADD_LIMIT_MS));
      if (this.loadedAt === loaded) this.sent += r.added ?? more.length;
    } catch (e) {
      log(`speaker add: ${e.message}`);
      if (e.status === 409) { this.growing = false; await this.adopt(this.speaker); }
    }
    this.growing = false;
    this.save();
  }
}

// What the rest of the app talks to: the phone's Player, or a SpeakerPlayer
// after a speaker was picked. Switching carries the queue, song and spot over.
export class Output extends Emitter {
  constructor(phone, opts) {
    super();
    this.phone = phone;
    this.opts = opts;
    this.p = phone;
    this.looping = null;   // hold menu Repeat: id of the set that starts over at its end (main.js repeat)
    this.watch(phone);
    // Speakers playing from before the app was closed: follow them again.
    const back = SpeakerPlayer.restore(opts);
    if (back) {
      this.watch(back);
      this.p = back;
      back.startPolling();
    } else {
      setTimeout(() => this.pickUp(), 1500);
    }
    // Back to the app with nothing playing here: the watch may have started
    // something on the speakers meanwhile.
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => { if (!document.hidden) this.pickUp(); });
    }
  }

  // Music another app (the watch) started on a speaker, with this phone idle:
  // follow it, so the phone shows and controls it too (the shared session,
  // speakers.py). Only while nothing plays here, so it never takes over.
  async pickUp() {
    if (this.p !== this.phone || this.phone.playing || this.picking) return;
    this.picking = true;
    try {
      for (const sp of await listSpeakers()) {
        let st;
        try { st = await call('state?speaker=' + encodeURIComponent(sp.id)); } catch { continue; }
        if (st.state !== 'playing' || !st.songId || st.follows) continue;
        if (this.p !== this.phone || this.phone.playing) return;
        const to = new SpeakerPlayer({ id: sp.id, name: sp.name }, this.opts);
        to.solo = false;
        await to.adopt(to.speaker, st);   // only this account's music (adopt checks)
        if (!to.playing || this.p !== this.phone || this.phone.playing) return;
        this.watch(to);
        this.p = to;
        to.startPolling();
        this.emit('song');
        this.emit('state');
        return;
      }
    } finally {
      this.picking = false;
    }
  }

  watch(p) {
    p.on((what) => {
      if (p !== this.p) return;
      if (what === 'gone') {     // the speakers moved on: back to an idle phone
        this.p = this.phone;
        this.emit('song');
        this.emit('state');
        return;
      }
      this.emit(what);
    });
  }

  get speaker() { return this.p === this.phone ? null : this.p.speaker; }
  // Ids of the speakers playing (none: the phone is).
  get speakerIds() { return this.p === this.phone ? [] : this.p.members.map((m) => m.id); }
  get outputName() { return this.p.outputName || ''; }
  get current() { return this.p.current; }
  get index() { return this.p.index; }
  get queue() { return this.p.queue; }
  get paused() { return this.p.paused; }
  get playing() { return this.p.playing; }
  get basic() { return this.phone.basic; }
  position() { return this.p.position(); }
  duration() { return this.p.duration(); }
  get volume() { return this.p.volume; }
  set volume(v) { this.p.volume = v; }
  get canVolume() { return this.p.canVolume; }
  // Every new play from the app comes through here, so a Repeat loop ends
  // when anything else starts. Moving the music between phone and speakers
  // (use) skips this, so the loop goes along with it.
  play(items, index, o = {}) {
    this.loop = o.loop || null;
    return this.p.play(items, index, o);
  }

  // Set from here, the hold menu (Repeat again = off) and main.js (Settings >
  // Repeat changed). 'state' redraws the top bar's repeat icon.
  get loop() { return this.looping; }
  set loop(id) {
    if (id === this.looping) return;
    this.looping = id;
    this.emit('state');
  }
  // DJ Mode from the song playing: it plays on and the set follows. A speaker
  // gets the whole list again, at the same spot.
  follow(items, refill) {
    this.loop = null;
    if (this.p === this.phone) { this.phone.follow(items.slice(1), refill); return; }
    this.p.play(items, 0, { refill, offset: this.p.position() });
  }
  playNext(items) { return this.p.playNext(items); }
  playLater(items) { return this.p.playLater(items); }
  // TV borrows the lock screen's media panel (tv.js claimMedia). The phone's
  // player is the one that fills it, so it's the one lent. Missing here
  // from 0.28.0 to 0.33.0: TV threw "lendMediaSession is not a function".
  lendMediaSession() { this.phone.lendMediaSession(); }
  takeBackMediaSession() { this.phone.takeBackMediaSession(); }
  get upNextFrom() { return this.p.upNextFrom; }
  remove(qi) { return this.p.remove(qi); }
  moveNext(qi) { return this.p.moveNext(qi); }
  jump(qi) { return this.p.jump(qi); }
  toggle() { return this.p.toggle(); }
  next() { return this.p.next(); }
  prev() { return this.p.prev(); }
  seek(s) { return this.p.seek(s); }
  stop() {
    this.p.stop();
    if (this.p !== this.phone) this.use(null);
  }

  // What the Speakers menu does. This phone: music back to the phone. A
  // speaker while on the phone: music moves to it. A speaker while speakers
  // play: it joins in, or drops out if it was already playing (never the last
  // one; pick This phone for that). Phone and speakers never play together.
  pick(speaker) {
    if (!speaker || this.p === this.phone) { this.use(speaker); return; }
    if (this.speakerIds.includes(speaker.id)) this.p.leave(speaker);
    else this.p.join(speaker);
  }

  // speaker: {id, name} or null for this phone.
  use(speaker) {
    const from = this.p;
    const already = speaker ? from.speaker?.id === speaker.id : from === this.phone;
    if (already) return;
    const take = from.playing
      ? { queue: from.queue.slice(), index: from.index, offset: from.position(), refill: from.refill }
      : null;
    let to = this.phone;
    if (speaker) {
      to = new SpeakerPlayer(speaker, this.opts);
      this.watch(to);
    }
    // Switch first, then stop the old one: its "nothing playing" events are
    // ignored (they'd close Now Playing mid-handoff).
    this.p = to;
    from.stop();
    // Picking an output means "play here", so a paused song starts playing.
    if (take) to.play(take.queue, take.index, { refill: take.refill, offset: take.offset });
    this.emit('song');
    this.emit('state');
  }
}
