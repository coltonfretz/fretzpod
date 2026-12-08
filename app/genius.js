// Listening history and Genius (0.36.0), kept on this phone only.
//
// History: each song that played through counts as a play, one left in its
// first moments as a skip. On the phone and on the speakers alike (it
// watches Output, so it doesn't care where the music is). Song ids and times
// only, in localStorage under the signed-in account; nothing goes to
// Jellyfin (player.js "No play reporting"), Settings > Listening History
// turns it off and clears it, and Sign Out wipes it.
//
// Genius: the iPod's "songs that go with this one", made here instead of on
// a server. From one song it ranks the others by how often they were played
// near it, then same artist, shared genre and nearby year, with songs mostly
// skipped pushed down. It works offline from the songs on the phone (the
// Android app), and online from Jellyfin's Instant Mix, the artist's songs
// and the songs played near it.
//
// Also the iPod Classic's smart playlists: Top 25 Most Played and Recently
// Played, at the top of Playlists.
import * as api from './api.js';
import { settings } from './settings.js';
import { store, log } from './util.js';

const KEY = 'fp.history.';
const MAX = 5000;            // entries kept (~150 KB): a year or so of listening
const PLAYED = 0.5;          // of a song heard (or 4 minutes) counts as a play
const PLAYED_SEC = 240;
const SKIPPED_SEC = 20;      // left before this: a skip
const NEAR = 4;              // history entries either side that count as "near"
const SESSION_GAP = 45 * 60; // seconds: further apart than this isn't the same listen
export const GENIUS_SIZE = 25;
const PER_ARTIST = 4;        // songs per artist in one Genius list (the chosen song's included)
const PER_ALBUM = 3;

const PLAY = 1, SKIP = 0;
const now = () => Math.round(Date.now() / 1000);

// ---------- the history ----------

let cache = null;   // {user, list}
function key() { const s = api.getSession(); return s ? KEY + s.userId : null; }
export const enabled = () => settings.get('history') !== 'off';

// [[id, t, kind], ...], oldest first.
export function entries() {
  const k = key();
  if (!k) return [];
  if (cache?.k !== k) {
    let list = [];
    try { list = JSON.parse(store.get(k, '[]')); } catch { list = []; }
    cache = { k, list: Array.isArray(list) ? list : [] };
  }
  return cache.list;
}

function add(id, kind) {
  if (!enabled() || !id) return;
  const list = entries();
  if (!cache) return;
  list.push([id, now(), kind]);
  if (list.length > MAX) list.splice(0, list.length - MAX);
  store.set(cache.k, JSON.stringify(list));
}

// Every account's history on this phone (Sign Out, and turning it off).
export function clearAll() {
  cache = null;
  try {
    for (const k of Object.keys(localStorage)) if (k.startsWith(KEY)) localStorage.removeItem(k);
  } catch { /* storage blocked: nothing kept anyway */ }
}

// Follows the player (Output): how far each song got before the next one
// (or nothing) took over. Switching phone and speakers keeps the same song,
// so it isn't counted twice.
export function watch(player) {
  let song = null, heard = 0, dur = 0;
  const settle = () => {
    if (!song) return;
    const full = dur > 0 ? Math.min(dur * PLAYED, PLAYED_SEC) : PLAYED_SEC;
    if (heard >= full) add(song, PLAY);
    else if (heard < SKIPPED_SEC && (dur === 0 || dur > SKIPPED_SEC * 2)) add(song, SKIP);
  };
  player.on((what) => {
    if (what === 'tick') {
      if (song && player.current?.Id === song) {
        heard = Math.max(heard, player.position() || 0);
        dur = player.duration() || dur;
      }
      return;
    }
    if (what !== 'song') return;
    const id = player.current?.Id || null;
    if (id === song) {
      // Same song again: Repeat One, or Previous back to its start. Counted
      // when it had played through, then followed afresh.
      if (player.position() < 2 && heard > SKIPPED_SEC) { settle(); heard = 0; }
      return;
    }
    settle();
    song = id;
    heard = 0;
    dur = player.current?.RunTimeTicks ? player.current.RunTimeTicks / 1e7 : 0;
  });
}

// ---------- counting ----------

// {id: {plays, skips, last}} over the whole history.
function tally(list = entries()) {
  const t = new Map();
  for (const [id, at, kind] of list) {
    let c = t.get(id);
    if (!c) t.set(id, c = { plays: 0, skips: 0, last: 0 });
    if (kind === PLAY) { c.plays++; c.last = Math.max(c.last, at); } else c.skips++;
  }
  return t;
}

// How often each song was played close to `id` (either side, nearer counting
// more), by plays only: a song skipped right after it isn't a good match.
function nearby(id, list = entries()) {
  const near = new Map();
  for (let i = 0; i < list.length; i++) {
    if (list[i][0] !== id || list[i][2] !== PLAY) continue;
    for (let j = Math.max(0, i - NEAR); j <= Math.min(list.length - 1, i + NEAR); j++) {
      const [other, at, kind] = list[j];
      if (j === i || other === id || kind !== PLAY || Math.abs(at - list[i][1]) > SESSION_GAP) continue;
      near.set(other, (near.get(other) || 0) + 1 / Math.abs(j - i));
    }
  }
  return near;
}

// ---------- Genius ----------

const artistsOf = (s) => new Set([
  ...(s.AlbumArtists || []).map((a) => a.Name), ...(s.Artists || []), ...(s.AlbumArtist ? [s.AlbumArtist] : []),
].filter(Boolean).map((n) => n.toLowerCase()));
const genresOf = (s) => new Set((s.Genres?.length ? s.Genres : (s.GenreItems || []).map((g) => g.Name)).map((g) => g.toLowerCase()));

// The songs to choose from, the chosen one among them.
// Online, from Jellyfin: its Instant Mix, the artist's songs, some of the
// genre's and the songs played near it, then all of them again with their
// genres (list answers leave genres out).
async function pool(seed) {
  const local = api.storedLibrary();
  if (local) return { songs: local.songs, mix: new Set(), seed: local.byId.get(seed.Id) || seed };
  const [full] = await api.itemsByIds([seed.Id]).catch(() => [seed]);
  seed = full || seed;
  const near = [...nearby(seed.Id).keys()].slice(0, 100);
  const artistId = seed.AlbumArtists?.[0]?.Id;
  const genreId = seed.GenreItems?.[0]?.Id;
  const [mix, byArtist, byGenre] = await Promise.all([
    api.instantMix(seed.Id).then((d) => d.Items, () => []),
    artistId ? api.artistSongs(artistId).then((d) => d.Items.slice(0, 200), () => []) : [],
    genreId ? api.randomGenreSongs(genreId, 150).then((d) => d.Items, () => []) : [],
  ]);
  const ids = new Set(near);
  for (const s of [...mix, ...byArtist, ...byGenre]) if (s.Type === 'Audio') ids.add(s.Id);
  const songs = await api.itemsByIds([...ids]).catch(() => [...mix, ...byArtist, ...byGenre]);
  return { songs: [seed, ...songs.filter((s) => s.Id !== seed.Id)], mix: new Set(mix.map((s) => s.Id)), seed };
}

// How well `s` goes with the chosen song.
function score(s, seed, ctx) {
  let sc = 3 * Math.min(ctx.near.get(s.Id) || 0, 3);
  const a = artistsOf(s);
  if ([...ctx.artists].some((n) => a.has(n))) sc += 2;
  const g = genresOf(s);
  if (ctx.genres.size && g.size) {
    let both = 0;
    for (const x of g) if (ctx.genres.has(x)) both++;
    sc += 2.5 * both / new Set([...g, ...ctx.genres]).size;
  }
  if (sc === 0 && !ctx.mix.has(s.Id)) return 0;   // nothing in common: not a match at all
  if (ctx.mix.has(s.Id)) sc += 1.5;
  if (seed.ProductionYear && s.ProductionYear) {
    const dy = Math.abs(seed.ProductionYear - s.ProductionYear);
    sc += dy <= 3 ? 1 : dy <= 8 ? 0.5 : 0;
  }
  const c = ctx.tally.get(s.Id);
  if (c) {
    sc += 0.4 * Math.log2(1 + c.plays);
    sc -= 3 * c.skips / (c.plays + c.skips + 1);
  }
  return sc + Math.random() * 0.75;   // a little different each time
}

// A Genius list starting with `seed` (a song item), or [] when too little
// goes with it.
export async function genius(seed) {
  const { songs, mix, seed: self } = await pool(seed);
  const ctx = {
    near: nearby(seed.Id), tally: tally(), mix,
    artists: artistsOf(self), genres: genresOf(self),
  };
  const ranked = [];
  for (const s of songs) {
    if (s.Id === seed.Id || s.Type !== 'Audio') continue;
    const sc = score(s, self, ctx);
    if (sc > 1.2) ranked.push([sc, s]);
  }
  ranked.sort((x, y) => y[0] - x[0]);
  const perArtist = new Map(), perAlbum = new Map();
  const count = (m, k) => { m.set(k, (m.get(k) || 0) + 1); return m.get(k); };
  const firstArtist = (s) => [...artistsOf(s)][0] || '';
  count(perArtist, firstArtist(self));
  if (self.AlbumId) count(perAlbum, self.AlbumId);
  const names = new Set([`${(self.Name || '').toLowerCase()}|${firstArtist(self)}`]);
  const picked = [];
  for (const [, s] of ranked) {
    if (picked.length >= GENIUS_SIZE - 1) break;
    // The same song on two albums (single and album) only once.
    const name = `${(s.Name || '').toLowerCase()}|${firstArtist(s)}`;
    if (names.has(name)) continue;
    if ((perArtist.get(firstArtist(s)) || 0) >= PER_ARTIST) continue;
    if (s.AlbumId && (perAlbum.get(s.AlbumId) || 0) >= PER_ALBUM) continue;
    count(perArtist, firstArtist(s));
    if (s.AlbumId) count(perAlbum, s.AlbumId);
    names.add(name);
    picked.push(s);
  }
  log(`genius: ${picked.length} from ${songs.length} songs, ${ctx.near.size} played near it`);
  if (picked.length < 5) return [];
  return [self, ...spread(picked)];
}

// Shuffled, then nudged so one artist doesn't play twice in a row where it
// can be helped.
function spread(list) {
  const a = list.slice();
  for (let i = a.length - 1; i > 0; i--) {
    const j = Math.floor(Math.random() * (i + 1));
    [a[i], a[j]] = [a[j], a[i]];
  }
  for (let i = 1; i < a.length; i++) {
    const same = (x, y) => [...artistsOf(x)][0] === [...artistsOf(y)][0];
    if (!same(a[i], a[i - 1])) continue;
    const k = a.findIndex((s, j) => j > i && !same(s, a[i - 1]));
    if (k > 0) [a[i], a[k]] = [a[k], a[i]];
  }
  return a;
}

// ---------- smart playlists ----------

async function songsFor(ids) {
  if (!ids.length) return [];
  const local = api.storedLibrary();
  const items = local ? ids.map((id) => local.byId.get(id)).filter(Boolean) : await api.itemsByIds(ids);
  const byId = new Map(items.map((s) => [s.Id, s]));
  return ids.map((id) => byId.get(id)).filter(Boolean);   // in the order asked
}

// Most played first; ties go to the one played last.
export function topPlayed(n = 25) {
  const t = tally();
  const ids = [...t].filter(([, c]) => c.plays > 0)
    .sort((x, y) => y[1].plays - x[1].plays || y[1].last - x[1].last).slice(0, n).map(([id]) => id);
  return songsFor(ids);
}

// Played lately, newest first, each song once.
export function recentlyPlayed(n = 50) {
  const seen = new Set();
  const list = entries();
  for (let i = list.length - 1; i >= 0 && seen.size < n; i--) if (list[i][2] === PLAY) seen.add(list[i][0]);
  return songsFor([...seen]);
}

export const hasPlays = () => entries().some((e) => e[2] === PLAY);
