// Star Pinball's menu side: saves, unlock points, table and ball names.
// Split from pinball.js (0.35.2) so the menus, Settings > Body and the
// start-up don't load the game itself (~31 KB); it loads when a table is
// picked (ui.js).
import * as scores from './scores.js';
import { store } from './util.js';

const ID = 'pinball';               // the score board's name for it (also in pinball.js)

// The tables' names and unlock points; their layout is in pinball.js.
export const PINBALL_TABLES = [
  { id: 'run', name: 'Star Run', need: 0 },
  { id: 'nebula', name: 'Nebula', need: 200_000 },
  { id: 'horizon', name: 'Event Horizon', need: 500_000 },
];

const BALL_STYLES = [
  { id: 'steel', name: 'Steel', need: 0, light: '#ffffff', dark: '#8a90ab' },
  { id: 'moon', name: 'Moon Rock', need: 50_000, light: '#eceef3', dark: '#5f626e', craters: true },
  { id: 'mars', name: 'Red Planet', need: 125_000, light: '#ffc09a', dark: '#9c3518' },
  { id: 'comet', name: 'Comet', need: 300_000, light: '#ffffff', dark: '#4fb6e8', trail: '150,220,255' },
  { id: 'sun', name: 'Sun', need: 700_000, light: '#fffbe0', dark: '#ff8a1f', glow: true, trail: '255,170,60' },
];
export const PINBALL_BALLS = BALL_STYLES;

const SAVE_KEY = 'fp.pinball.save';
export const pinballSave = {
  load() {
    let d = {};
    try { d = JSON.parse(store.get(SAVE_KEY, '{}')) || {}; } catch { /* start over */ }
    return { points: scores.localBest(ID), ball: 'steel', best: {}, ...d };
  },
  save(d) { store.set(SAVE_KEY, JSON.stringify(d)); },
};
export const pinballOpen = (thing) => pinballSave.load().points >= thing.need;

// What a locked one shows in the menu: "Locked · 200k".
export const lockText = (thing) => `Locked · ${thing.need >= 1e6 ? thing.need / 1e6 + 'M' : thing.need / 1000 + 'k'}`;
