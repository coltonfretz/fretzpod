// Fishing Trip's menu side: lures, fish, spots and the save. Split from
// fishing.js (0.35.2) so the menus, Settings > Body and the start-up don't
// load the game itself (~33 KB); it loads when a spot is picked (ui.js).
import { store } from './util.js';

const LURES = [
  { id: 'worm', name: 'Worm', need: 0, color: '#d07a62' },
  { id: 'spinner', name: 'Spinner', need: 300, color: '#e6e9f2' },
  { id: 'frog', name: 'Frog', need: 1500, color: '#63c24c' },
  { id: 'jig', name: 'Glow Jig', need: 4000, color: '#8ff0ff', glow: true },
];

// size in cm; str how hard it pulls (0..1); wild how often it runs; pts at
// average size; rarity is its share of the fish in its spot; look is for
// drawing (deep = height for its length, mark = stripes | bars | spots).
const FISH = [
  { id: 'bluegill', name: 'Bluegill', spot: 'pond', size: [12, 24], str: 0.15, wild: 0.4, pts: 25, rarity: 30, lures: ['worm', 'spinner'],
    look: { body: '#4f7fa0', belly: '#f0a050', deep: 0.5, mark: 'bars' } },
  { id: 'perch', name: 'Yellow Perch', spot: 'pond', size: [15, 32], str: 0.25, wild: 0.5, pts: 40, rarity: 24, lures: ['worm', 'spinner'],
    look: { body: '#c8b040', belly: '#f2e6b0', deep: 0.34, mark: 'bars', fin: '#e07030' } },
  { id: 'carp', name: 'Common Carp', spot: 'pond', size: [35, 80], str: 0.5, wild: 0.2, pts: 80, rarity: 16, lures: ['worm'],
    look: { body: '#9a7a3a', belly: '#e0c890', deep: 0.36, whiskers: true } },
  { id: 'bass', name: 'Largemouth Bass', spot: 'pond', size: [25, 58], str: 0.45, wild: 0.6, pts: 100, rarity: 16, lures: ['spinner', 'frog'],
    look: { body: '#5a8040', belly: '#e8eac0', deep: 0.34, mark: 'stripe' } },
  { id: 'catfish', name: 'Channel Catfish', spot: 'pond', size: [40, 95], str: 0.6, wild: 0.3, pts: 140, rarity: 10, lures: ['worm', 'frog'],
    look: { body: '#6a7078', belly: '#d8dce0', deep: 0.26, whiskers: true, mark: 'spots' } },
  { id: 'koi', name: 'Golden Koi', spot: 'pond', size: [50, 85], str: 0.55, wild: 0.35, pts: 500, rarity: 1.5, lures: ['worm'], legend: true,
    look: { body: '#f2b632', belly: '#fff0c0', deep: 0.33, whiskers: true, mark: 'spots', markColor: '#e05a2a' } },

  { id: 'rainbow', name: 'Rainbow Trout', spot: 'river', size: [25, 55], str: 0.35, wild: 0.6, pts: 70, rarity: 28, lures: ['worm', 'spinner'],
    look: { body: '#7a9a8a', belly: '#f4e8e0', deep: 0.27, mark: 'stripe', markColor: '#e07a8a' } },
  { id: 'brown', name: 'Brown Trout', spot: 'river', size: [30, 65], str: 0.45, wild: 0.5, pts: 95, rarity: 20, lures: ['spinner', 'frog'],
    look: { body: '#8a6a3a', belly: '#f0dcae', deep: 0.27, mark: 'spots', markColor: '#5a3418' } },
  { id: 'smallmouth', name: 'Smallmouth Bass', spot: 'river', size: [25, 50], str: 0.45, wild: 0.7, pts: 90, rarity: 20, lures: ['spinner', 'frog'],
    look: { body: '#8a7a40', belly: '#e8dcae', deep: 0.33, mark: 'bars' } },
  { id: 'pike', name: 'Northern Pike', spot: 'river', size: [50, 110], str: 0.7, wild: 0.8, pts: 200, rarity: 12, lures: ['spinner', 'frog'],
    look: { body: '#4f6a3a', belly: '#e0e6c0', deep: 0.2, mark: 'spots', markColor: '#d8e0a0' } },
  { id: 'salmon', name: 'Chinook Salmon', spot: 'river', size: [60, 110], str: 0.75, wild: 0.6, pts: 240, rarity: 9, lures: ['spinner', 'jig'],
    look: { body: '#6a7a8a', belly: '#f2f4f6', deep: 0.28, mark: 'spots', markColor: '#2a3440' } },
  { id: 'sturgeon', name: 'White Sturgeon', spot: 'river', size: [120, 260], str: 0.9, wild: 0.25, pts: 1000, rarity: 1.2, lures: ['worm'], legend: true,
    look: { body: '#7a8088', belly: '#e8eaec', deep: 0.2, whiskers: true, mark: 'scutes' } },

  { id: 'mackerel', name: 'Mackerel', spot: 'sea', size: [25, 42], str: 0.35, wild: 0.8, pts: 110, rarity: 28, lures: ['spinner', 'jig'],
    look: { body: '#3a7a8a', belly: '#f0f4f4', deep: 0.24, mark: 'waves' } },
  { id: 'seabass', name: 'Sea Bass', spot: 'sea', size: [35, 72], str: 0.5, wild: 0.5, pts: 160, rarity: 22, lures: ['worm', 'jig'],
    look: { body: '#4a5a6a', belly: '#d8dee4', deep: 0.33 } },
  { id: 'snapper', name: 'Red Snapper', spot: 'sea', size: [40, 85], str: 0.55, wild: 0.5, pts: 200, rarity: 18, lures: ['jig', 'frog'],
    look: { body: '#d85a50', belly: '#f8d0c8', deep: 0.38 } },
  { id: 'tuna', name: 'Yellowfin Tuna', spot: 'sea', size: [80, 170], str: 0.85, wild: 0.75, pts: 420, rarity: 9, lures: ['jig'],
    look: { body: '#2a4a7a', belly: '#e8eef4', deep: 0.3, fin: '#f2d040', mark: 'stripe', markColor: '#f2d040' } },
  { id: 'swordfish', name: 'Swordfish', spot: 'sea', size: [150, 300], str: 0.95, wild: 0.8, pts: 800, rarity: 3, lures: ['jig'],
    look: { body: '#4a4a6a', belly: '#c8ccd8', deep: 0.22, sword: true } },
  { id: 'opah', name: 'Opah', spot: 'sea', size: [80, 150], str: 0.75, wild: 0.4, pts: 1400, rarity: 1.2, lures: ['jig'], legend: true,
    look: { body: '#c05a6a', belly: '#f0a8b0', deep: 0.62, mark: 'spots', markColor: '#f4f0f0', fin: '#e8302a' } },
];

// Water runs from `top` (the far bank or the horizon) down to the shore at 0.9.
const SPOTS = [
  { id: 'pond', name: 'Lily Pond', need: 0, top: 0.05, current: 0, count: 7,
    water: ['#2c6a5e', '#1e4d46'], deco: 'pond' },
  { id: 'river', name: 'Rocky River', need: 2000, top: 0.12, current: 0.035, count: 7,
    water: ['#2d6c98', '#1f4e76'], deco: 'river' },
  { id: 'sea', name: 'Sea Cliffs', need: 6000, top: 0.14, current: 0, count: 8,
    water: ['#1c5c96', '#0c2f5c'], deco: 'sea' },
];

// ---------- what's kept on the phone ----------
//
// {points: every catch added up, lure: the one in use, log: {fish id: {n, best}}}.
const SAVE_KEY = 'fp.fish.save';
export const fishSave = {
  load() {
    let d = {};
    try { d = JSON.parse(store.get(SAVE_KEY, '{}')) || {}; } catch { /* start over */ }
    return { points: 0, lure: 'worm', log: {}, ...d };
  },
  save(d) { store.set(SAVE_KEY, JSON.stringify(d)); },
};
export const fishOpen = (thing) => fishSave.load().points >= thing.need;
export const FISH_SPOTS = SPOTS;
export const FISH_LURES = LURES;
export const FISH_KINDS = FISH;
export const fishLockText = (thing) => `Locked · ${thing.need.toLocaleString()}`;
