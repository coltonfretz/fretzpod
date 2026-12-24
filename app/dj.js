// DJ Mode: an endless set of songs that go together, each blended into the
// next. The optional fretzpod-dj helper (dj/dj.py; DESIGN.md "DJ Mode") knows
// how every song sounds, picks the order and makes the blends; this asks it
// for a set, and the player (player.js "blends") puts the blends in.
//
// Speakers play their own queue, so there it's the picks without the blends.
import * as api from './api.js';
import { log } from './util.js';

const SET = 12;              // songs asked for at a time
const SPEAKER_SET = 60;      // a speaker is handed its songs up front
const AVOID = 400;           // songs back before one may come around again
const ASK_AGAIN = 30000;     // ms between looks for the helper

let songs = 0;               // how many songs the helper knows (0: not there)
let asked = 0;
let asking = null;
const joins = new Map();     // "a b" -> how a goes into b

// Whether DJ Mode can be offered. Asked again now and then until it's a yes,
// so a missed answer at start-up doesn't hide it for good.
export const ready = () => songs >= 50 && !api.OFFLINE;
export function look() {
  if (songs >= 50 || api.OFFLINE || !api.HELPERS) return Promise.resolve(ready());
  if (asking) return asking;
  if (Date.now() - asked < ASK_AGAIN) return Promise.resolve(false);
  asked = Date.now();
  asking = api.podCall('dj', 'status').then((d) => { songs = d.songs || 0; }, () => {})
    .then(() => { asking = null; return ready(); });
  return asking;
}
export function forget() { songs = 0; asked = 0; joins.clear(); }   // signed out

async function ask(seed, avoid, n) {
  const d = await api.podCall('dj', 'set', { seed, avoid: [...avoid].slice(-AVOID), n });
  const byId = new Map((await api.itemsByIds(d.songs.map((s) => s.id))).map((x) => [x.Id, x]));
  if (joins.size > 500) joins.clear();
  for (const s of d.songs) if (s.join) joins.set(`${s.id} ${s.join.next}`, s.join);
  return d.songs.map((s) => byId.get(s.id)).filter(Boolean);
}

// A set: {items, refill}, from a song (it comes first) or from one the helper
// picks. refill() carries on from the last song, for as long as it's played.
export async function set(seed, { speaker = false } = {}) {
  const n = speaker ? SPEAKER_SET : SET;
  const played = [];
  const items = await ask(seed?.Id, played, n);
  if (seed && items[0]?.Id === seed.Id) items[0] = seed;
  played.push(...items.map((x) => x.Id));
  const refill = async () => {
    let more = (await ask(played[played.length - 1], played.slice(0, -1), SET)).slice(1);
    // Nothing left that goes with it: somewhere new.
    if (!more.length) more = await ask(undefined, played, SET);
    played.push(...more.map((x) => x.Id));
    return more;
  };
  refill.dj = true;          // the speakers' own top-up is random songs (speakers.js)
  log(`DJ Mode: ${items.length} songs`);
  return { items, refill };
}

// For the player (main.js).
export const join = (a, b) => (a && b && joins.get(`${a} ${b}`)) || null;
export const blend = (a, b, signal) => api.podBytes('dj', `blend/${a}-${b}.aac`, signal);
