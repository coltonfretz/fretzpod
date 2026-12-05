// Tiki Golf's menu side: the shop, the save, which courses are open. Split
// from golf.js (0.35.2) so the menus, Settings > Body and the start-up don't
// load the game itself (~47 KB); it loads when a course is picked (ui.js).
import { COURSES, coursePar } from './golf-holes.js';
import { store } from './util.js';

const SAVE_KEY = 'fp.golf';

export const SHOP = [
  { id: 'white', kind: 'ball', name: 'White ball', price: 0, color: '#ffffff' },
  { id: 'coconut', kind: 'ball', name: 'Coconut ball', price: 15, color: '#8b5a2b' },
  { id: 'lagoon', kind: 'ball', name: 'Lagoon ball', price: 15, color: '#2ea3e0' },
  { id: 'hibiscus', kind: 'ball', name: 'Hibiscus ball', price: 20, color: '#ff5fa2' },
  { id: 'lava', kind: 'ball', name: 'Lava ball', price: 25, color: '#ff5a1f' },
  { id: 'gold', kind: 'ball', name: 'Gold ball', price: 60, color: '#f2c230' },
  // The far reaches: something to grind for. A round
  // earns somewhere around 20 to 70 coins.
  { id: 'rainbow', kind: 'ball', name: 'Rainbow ball', price: 400, color: null },
  { id: 'none', kind: 'trail', name: 'No trail', price: 0 },
  { id: 'sparkle', kind: 'trail', name: 'Sparkle trail', price: 30 },
  { id: 'flame', kind: 'trail', name: 'Flame trail', price: 45 },
  { id: 'comet', kind: 'trail', name: 'Comet trail', price: 750 },
];

export const golfSave = {
  load() {
    const d = { coins: 0, owned: ['white', 'none'], ball: 'white', trail: 'none', best: {} };
    try { return { ...d, ...JSON.parse(store.get(SAVE_KEY, '{}')) }; } catch { return d; }
  },
  save(d) { store.set(SAVE_KEY, JSON.stringify(d)); },
};

// The first course is always open; each next one opens with a round at par
// or better on the one before.
export function courseOpen(i) {
  if (i === 0) return true;
  const prev = COURSES[i - 1];
  const best = golfSave.load().best[prev.id];
  return !!best && best <= coursePar(prev);
}

// Buys an item, or wears it if it's already owned. False if coins are short.
export function shopPick(item) {
  const d = golfSave.load();
  if (!d.owned.includes(item.id)) {
    if (d.coins < item.price) return false;
    d.coins -= item.price;
    d.owned.push(item.id);
  }
  d[item.kind] = item.id;
  golfSave.save(d);
  return true;
}
