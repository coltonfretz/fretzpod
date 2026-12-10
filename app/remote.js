// Phone remote (2026-12-10): Fretzpod Watch controls this phone's music.
//
// While music plays here (or the app is open), the phone tells the pod
// service what it plays and holds one request open for commands from a watch
// signed in to the same account (speakers.py "Phone remote"). Works for any
// Fretzflix account: no speaker is touched. Nothing is reported to Jellyfin
// (see player.js "lock screen"); the service keeps the current song in memory
// only, for this account's own devices.
import * as api from './api.js';
import { log, inAndroidApp } from './util.js';

const call = (path, body, signal) => api.podCall('speakers', path, body, signal);
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
const HOLD_LIMIT_MS = 40000;   // a commands request is answered within 25 s
const RETRY_MS = 5000;
const IDLE_MS = 10 * 60e3;     // paused this long with the app hidden: stop listening
const RESEND_MS = 60e3;        // while playing, the state again now and then (position drift)

export function startRemote(player) {
  if (api.OFFLINE || !api.HELPERS || typeof document === 'undefined') return;
  const device = api.deviceId();
  const name = `${api.deviceName() === 'Browser' ? 'Computer' : api.deviceName()}${inAndroidApp ? '' : ' (web)'}`;
  let running = false;
  let lastActive = Date.now();
  let sendTimer = null;
  let lastSent = 0;
  let refused = false;   // the service isn't there for this copy: stay quiet

  const active = () => {
    if (player.playing && !player.paused) lastActive = Date.now();
    return !document.hidden || (player.playing && Date.now() - lastActive < IDLE_MS);
  };

  function stateNow() {
    const it = player.current;
    if (!player.playing || !it) return { state: 'idle' };
    const from = player.upNextFrom ?? player.index + 1;
    return {
      songId: it.Id, name: it.Name || '', artist: api.artistOf(it) || '', album: it.Album || '',
      albumId: it.AlbumId || '', imageTag: it.AlbumPrimaryImageTag || '',
      state: player.paused ? 'paused' : 'playing',
      position: player.position() || 0, duration: player.duration() || 0,
      volume: player.canVolume ? player.volume : 0, canVolume: !!player.canVolume,
      upNext: player.queue.slice(from, from + 50).map((x) => x.Id),
    };
  }

  // Coalesced: a burst of events sends one report.
  function send() {
    if (refused || sendTimer || !running) return;
    sendTimer = setTimeout(() => {
      sendTimer = null;
      lastSent = Date.now();
      call('remote/state', { device, name, state: stateNow() }).catch((e) => {
        if (e.status === 403 || e.status === 404) refused = true;
      });
    }, 300);
  }

  async function items(ids) {
    const byId = new Map((await api.itemsByIds(ids)).map((x) => [x.Id, x]));
    return ids.map((id) => byId.get(id)).filter(Boolean);
  }

  async function run(c) {
    switch (c.cmd) {
      case 'play': {
        const list = await items(c.ids);
        if (!list.length) return;
        const start = Math.max(0, list.findIndex((x) => x.Id === c.ids[c.start]));
        player.play(list, start, c.endless ? { refill: () => api.randomSongs(100).then((r) => r.Items) } : {});
        return;
      }
      case 'add': {
        const list = await items(c.ids);
        if (list.length) (c.next ? player.playNext(list) : player.playLater(list));
        return;
      }
      case 'toggle': player.toggle(); return;
      case 'pause': if (player.playing && !player.paused) player.toggle(); return;
      case 'resume': if (player.playing && player.paused) player.toggle(); return;
      case 'next': player.next(); return;
      case 'prev': player.prev(); return;
      case 'seek': player.seek(Number(c.value) || 0); return;
      case 'volume': if (player.canVolume) player.volume = Math.min(1, Math.max(0, Number(c.value) || 0)); return;
      case 'jump': {
        const from = player.upNextFrom ?? player.index + 1;
        player.jump(from + Math.max(0, Math.floor(Number(c.value) || 0)));
        return;
      }
      default:
    }
  }

  async function loop() {
    if (running) return;
    running = true;
    let after = -1;
    send();
    while (active() && !refused && api.getSession()) {
      const ctrl = new AbortController();
      const limit = setTimeout(() => ctrl.abort(), HOLD_LIMIT_MS);
      try {
        const r = await call(`remote/commands?device=${encodeURIComponent(device)}&after=${after}`, undefined, ctrl.signal);
        // The first answer (after -1) only says where the numbering is.
        for (const c of r.cmds || []) {
          try { await run(c); } catch (e) { log(`remote ${c.cmd}: ${e.message}`); }
        }
        after = r.last ?? after;
        if (player.playing && !player.paused && Date.now() - lastSent > RESEND_MS) send();
      } catch (e) {
        if (e.status === 403 || e.status === 404) { refused = true; break; }
        await wait(RETRY_MS);
      } finally {
        clearTimeout(limit);
      }
    }
    running = false;
    if (!refused && api.getSession()) {
      // Gone quiet: tell a watching watch, so it doesn't show stale music as playing.
      call('remote/state', { device, name, state: stateNow() }).catch(() => {});
    }
  }

  player.on((what) => {
    if (what === 'tick') return;
    if (what === 'state' || what === 'song') lastActive = Date.now();
    if (!running && active()) loop();
    send();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden && !running) loop(); });
  loop();
}
