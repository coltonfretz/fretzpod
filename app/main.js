// Wires the pieces together: settings -> body color, the player, the wheel,
// the screen stack, sign-in/out, and the battery icon.
import * as api from './api.js';
import * as update from './update.js';
import { settings, BITRATE, inHours, repeatMode } from './settings.js';
import { Player, streamType } from './player.js';
import { Wheel } from './wheel.js';
import { UI } from './ui.js';
import { CoverFlow } from './coverflow.js';
import { CarMode } from './carmode.js';
import { Output } from './speakers.js';
import { startRemote } from './remote.js';
import { Eq } from './eq.js';
import { log } from './util.js';
import * as genius from './genius.js';
import * as dj from './dj.js';
import { applyBodyExtras } from './bodies.js';
import { Sleep } from './sleep.js';
import { Alarms } from './alarms.js';

const $ = (s) => document.querySelector(s);

function applyBody() {
  const root = document.documentElement;
  const body = settings.get('body');
  root.dataset.body = body;
  applyBodyExtras(body);   // a gold body's emblem, the clear case's insides (bodies.js)
  // Settings > Wheel, except on a prize body (gold, clear), whose wheel is
  // part of the prize; Settings > Selection on every body (pod.css).
  const wheel = settings.get('wheel');
  if (wheel === 'body' || prizeBody(body)) delete root.dataset.wheel; else root.dataset.wheel = wheel;
  root.dataset.accent = settings.get('accent');
}
const prizeBody = (b) => b.startsWith('gold') || b === 'clear';
applyBody();
window.addEventListener('fp-setting', (e) => { if (['body', 'wheel', 'accent'].includes(e.detail)) applyBody(); });

// Settings > Screen: light or dark menus (pod.css "dark screen").
const phoneDark = matchMedia('(prefers-color-scheme: dark)');
function applyScreen() {
  const v = settings.get('screen');
  const dark = v === 'dark' || (v === 'night' && inHours('darkFrom', 'darkTo')) || (v === 'phone' && phoneDark.matches);
  document.documentElement.dataset.screen = dark ? 'dark' : 'light';
}
applyScreen();
window.addEventListener('fp-setting', (e) => { if (['screen', 'darkFrom', 'darkTo'].includes(e.detail)) applyScreen(); });
phoneDark.addEventListener('change', applyScreen);
// Scheduled turns over at its times; a minute's check catches it, and a phone
// waking from sleep fires visibilitychange before anyone looks.
setInterval(applyScreen, 60000);
document.addEventListener('visibilitychange', applyScreen);

// The hold menu's Repeat (ui.js) loops just the album, artist or playlist it
// started: player.loop is on until something else plays (Output.play) or
// Settings > Repeat is changed. WHY a flag and not the setting: flipping the
// setting to All would keep looping every album played after it.
// `player` is declared first so a repeat() call during Output's constructor
// (speakers restored from last time) can't hit it before it exists.
let player = null;
const repeat = () => repeatMode(player);
const phone = new Player($('#audio'), {
  bitrate: () => BITRATE[settings.get('quality')],
  repeat,
  join: dj.join,
  blend: dj.blend,
});
// Everything else talks to `player`: the phone, or a Sonos once one is picked
// under Speakers (optional, allowed accounts only; speakers.js).
player = new Output(phone, { repeat });
// Settings > EQ and Crossfeed, on the phone's own playback (eq.js).
const eq = new Eq(phone);
window.addEventListener('fp-setting', (e) => {
  if (e.detail === 'repeat') player.loop = null;
  if (e.detail === 'history' && !genius.enabled()) genius.clearAll();   // Off forgets it all
});
// Listening history for Genius (genius.js), wherever the music plays.
genius.watch(player);
// Fretzpod Watch can control the music here, on the same account (remote.js).
startRemote(player);

let ui = null;
let car = null;
let sleep = null;
// Keys (and the iPod wheel, though car mode covers it) go to car mode while it shows.
const target = () => (car && !car.root.hidden ? car : ui);
// The touch that wakes the sleep screen only wakes it (sleep.js).
const awake = () => !sleep?.swallow();
const wheel = new Wheel($('#wheel'), $('#center'), {
  turn: (dir) => awake() && target().turn(dir),
  // Play/Pause still works on the touch that wakes it (sleep.js).
  press: (b) => (b === 'play' || awake()) && target().press(b),
  hold: (b) => awake() && target().hold(b),
  holdEnd: (b) => awake() && target().holdEnd(b),
  raw: () => target().raw?.() === true,
  down: (b) => awake() && target().down?.(b),
  up: (b) => awake() && target().up?.(b),
}, {
  clicker: () => settings.get('clicker') === 'on',
  haptics: () => settings.get('haptics'),
});
wheel.keys($('#pod'));

// ---------- password sign-in (a real form; typing with a wheel is no fun) ----------

const overlay = $('#pw-overlay');
const form = $('#pw-form');
$('#server-name').textContent = api.SERVER_NAME;
function showPassword() {
  overlay.hidden = false;
  $('#pw-error').textContent = '';
  $('#pw-user').focus();
}
$('#pw-cancel').addEventListener('click', () => { overlay.hidden = true; });
form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const pass = $('#pw-pass');
  try {
    await api.passwordSignIn($('#pw-user').value, pass.value);
    overlay.hidden = true;
  } catch (err) {
    $('#pw-error').textContent = err.message.startsWith('401') ? 'Wrong username or password.' : `Couldn't sign in: ${err.message}`;
  } finally {
    pass.value = '';
  }
});

// ---------- the app build: which server (api.js BYOS) ----------

const srvOverlay = $('#srv-overlay');
const srvAddr = $('#srv-addr');
function showServer() {
  srvOverlay.hidden = false;
  $('#srv-error').textContent = '';
  srvAddr.value = api.hasServer() ? api.JF.replace(/^https:\/\//, '') : '';
  srvAddr.focus();
}
$('#srv-cancel').addEventListener('click', () => { srvOverlay.hidden = true; });
$('#srv-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const go = $('#srv-go');
  go.disabled = true;
  $('#srv-error').textContent = 'Looking…';
  try {
    api.useServer(await api.findServer(srvAddr.value));
    srvOverlay.hidden = true;
  } catch (err) {
    $('#srv-error').textContent = err.message;
  } finally {
    go.disabled = false;
  }
});

ui = new UI($('#screen'), { player, wheel, onPassword: showPassword, onServer: showServer });
window.addEventListener('fp-signin', () => ui.reset(ui.home()));
window.addEventListener('fp-signout', () => { player.stop(); ui.reset(ui.signIn()); });
window.addEventListener('fp-server', () => {
  $('#server-name').textContent = api.SERVER_NAME;
  if (!api.getSession()) ui.reset(ui.signIn());
});

// Signed in but the server doesn't answer (down, or the phone is offline):
// say so, over whatever was showing, instead of menus that each fail on
// their own. Checked at startup, on coming back to the app (a phone keeps
// it running for days), when the phone goes offline, and when a menu fails
// to load. Closes itself, and reloads what failed, once the server answers.
let downScreen = null;
let checking = false;
async function checkServer(pressed = false) {
  if (checking || !api.getSession()) return;
  checking = true;
  const up = await api.reachable();
  checking = false;
  if (up) {
    if (api.OFFLINE) { api.setOffline(false); ui.toast(`Back on ${api.SERVER_NAME}`); }
    if (downScreen && ui.top === downScreen) {
      downScreen = null;
      ui.leaveTop();
      ui.top?.retry?.();
    }
    return;
  }
  if (!api.getSession()) return;
  // The Android app with songs on the phone: carry on with those instead
  // (offline.js), and keep checking for the server in the background.
  if (api.CAN_STORE && api.storedCount() > 0) {
    if (downScreen && ui.stack.includes(downScreen)) { ui.reset(ui.home()); downScreen = null; }
    if (!api.OFFLINE) {
      api.setOffline(true);
      ui.offlineChanged();
      ui.toast('Offline · music on this phone');
    } else if (pressed) ui.toast(`Still can't reach ${api.SERVER_NAME}`);
    return;
  }
  if (downScreen && ui.stack.includes(downScreen)) {
    if (pressed) ui.toast(`Still can't reach ${api.SERVER_NAME}`);
    return;
  }
  log("server didn't answer");
  downScreen = ui.unreachable(() => checkServer(true));
  ui.push(downScreen);
}
window.addEventListener('online', checkServer);
// Turning Wi-Fi off goes offline for a moment before mobile data takes
// over; wait that out instead of flashing the screen open and shut.
let offlineTimer = null;
window.addEventListener('offline', () => {
  clearTimeout(offlineTimer);
  offlineTimer = setTimeout(checkServer, 4000);
});
window.addEventListener('fp-loadfail', checkServer);
// Offline, look for the server now and then (Wi-Fi can come back without
// an 'online' event, when it never went away and the server did).
setInterval(() => { if (api.OFFLINE && !document.hidden) checkServer(); }, 60000);
document.addEventListener('visibilitychange', () => { if (!document.hidden) checkServer(); });

// Android Auto (android AutoService/MediaService): something picked in the
// car's lists or asked for by voice, from the songs on the phone. Plays
// like a pick on the phone, and shows Now Playing.
function playFromCar(json) {
  let w;
  try { w = JSON.parse(json); } catch { return; }
  if (!api.getSession()) return;
  if (w.shuffle) { ui.shuffleSongs(); return; }
  const items = api.storedItems(w.ids || []);
  if (!items.length) { ui.shuffleSongs(); return; }
  const at = Math.max(0, items.findIndex((s) => s.Id === w.ids[w.index || 0]));
  ui.playSongs(items, at);
}
if (window.FretzpodAndroid?.autoPending) {
  window.fretzpodAuto = playFromCar;
  try { const waiting = window.FretzpodAndroid.autoPending(); if (waiting) setTimeout(() => playFromCar(waiting), 0); } catch { /* none */ }
}

// Software Update (sideloaded Android app, update.js): look now and then,
// and when there's a new version put it on screen, but only over the main
// menu, never in the middle of something.
let offered = 0;
function offerUpdate() {
  const s = update.status;
  if (!update.shouldOffer(s) || offered === s.code) return;
  if (!api.getSession() || ui.stack.length !== 1 || document.hidden) return;
  offered = s.code;
  ui.push(ui.softwareUpdate());
}
if (update.CAN_UPDATE) {
  window.addEventListener('fp-update', offerUpdate);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { update.checkIfDue(); offerUpdate(); } });
  setInterval(() => { if (!document.hidden) { update.checkIfDue(); offerUpdate(); } }, 60000);
  update.checkIfDue();
}

// Asks the browser to keep this site's storage (listening history, settings,
// the offline app copy) when the phone runs low on space. Chrome-based
// browsers (userAgentData) decide on their own, without a prompt; an
// installed app is usually kept. Firefox would ask the person, so not there.
if (navigator.userAgentData) navigator.storage?.persist?.().catch(() => {});

if (api.getSession()) {
  ui.reset(ui.home());
  checkServer();
} else {
  ui.reset(ui.signIn());
}

// ---------- Cover Flow: a touch phone turned sideways ----------

// pointer: coarse keeps it to phones and tablets; a PC window is "landscape"
// too, and friends on a computer should get the iPod, not a wall of covers.
const sideways = matchMedia('(orientation: landscape) and (pointer: coarse)');
let forceCoverFlow = false;
const cf = new CoverFlow($('#coverflow'), {
  play: (items, i) => ui.playSongs(items, i),
  tick: () => wheel.feedback(),
});
// Car mode (Settings > In the Car) wins over everything: half of a split screen
// is often wider than tall, which would otherwise read as "sideways" and open
// Cover Flow next to Maps.
car = new CarMode($('#car'), {
  player,
  feedback: (press) => wheel.feedback(press),
  onChange: () => applyOrientation(),
});
window.addEventListener('fp-car', (e) => car.set(e.detail));
function applyOrientation() {
  if (car.on && api.getSession()) {
    document.body.classList.remove('cf-on');
    cf.hide();
    car.show();
    return;
  }
  car.hide();
  const on = (sideways.matches || forceCoverFlow) && !!api.getSession();
  // Watching TV, sideways means a full-screen picture instead of Cover Flow.
  const tv = ui.top?.setFull ? ui.top : null;
  if (tv) {
    document.body.classList.remove('cf-on');
    cf.hide();
    tv.setFull(on);
    return;
  }
  document.body.classList.toggle('cf-on', on);
  if (on) cf.show(); else cf.hide();
}
sideways.addEventListener('change', applyOrientation);
window.addEventListener('fp-orient', applyOrientation);   // TV opened or closed
window.addEventListener('fp-signin', applyOrientation);
window.addEventListener('fp-signout', applyOrientation);
window.addEventListener('resize', () => cf.resize());
applyOrientation();

sleep = new Sleep($('#screen'), player, {
  calm: () => ui.calm() && !car.on && !document.body.classList.contains('cf-on'),
  reading: () => ui.reading() && !car.on,
});
window.addEventListener('fp-sleep', () => sleep.showClock());

// Extras > Alarms: the alarm wakes the screen and starts its music; the
// sleep timer stops the music (alarms.js).
ui.alarms = new Alarms(player, {
  wake: () => sleep.wake(),
  start: (plays) => ui.alarmMusic(plays),
});

// Test hook for the dev server only (Claude's browser pane has no rotation).
if (location.hostname === 'localhost') {
  window.fpDebug = {
    coverflow(on) { forceCoverFlow = on; applyOrientation(); },
    basic() { player.basic = true; },
    player: phone,
    eq,
    ui: () => ui,
    // Tiki Golf: fpDebug.golf().startHole(6) jumps to hole 7.
    golf() { return ui.top; },
    sleep: () => sleep,
    alarms: () => ui.alarms,
  };
}

// ---------- battery icon ----------

// navigator.getBattery only exists on https pages in Chrome; on the home copy
// the icon simply stays hidden.
if (navigator.getBattery) {
  navigator.getBattery().then((b) => {
    const icon = $('.bar-batt');
    const fill = icon.querySelector('.batt-fill');
    const upd = () => {
      icon.hidden = false;
      fill.style.width = `${Math.round(b.level * 100)}%`;
      icon.classList.toggle('low', b.level < 0.2 && !b.charging);
    };
    upd();
    b.addEventListener('levelchange', upd);
    b.addEventListener('chargingchange', upd);
  }).catch(() => {});
}

// Installable app + offline shell. Browsers only allow service workers on
// https, so a plain http copy of the app skips it.
// The app build carries its files inside the app already.
if ('serviceWorker' in navigator && window.isSecureContext && location.hostname !== 'localhost' && !api.BYOS) {
  navigator.serviceWorker.register('sw.js').then(openedOld).catch((e) => log(`service worker: ${e.message}`));
  // The web copy's Software Update (the Android app has update.js). An
  // installed copy can stay open on a phone for days, so a deploy only
  // reached it on a reload. Coming back to it after WEB_LOOK_MS, it asks for
  // a new sw.js; a new one takes over (sw.js skipWaiting + claim), and the
  // page reloads onto it, but only on the main menu with nothing queued, so
  // music and anything open are never cut off. Otherwise it waits for the
  // next return.
  const WEB_LOOK_MS = 6 * 3600e3;
  let looked = Date.now();
  let fresh = false;
  // The very first install takes over too (claim), but that's not news.
  let had = !!navigator.serviceWorker.controller;
  // A page opened over the network is already the new version even while the
  // old sw.js still controls it; the new one taking over just after isn't news
  // either (it made a needless reload on the next return, seen 2026-12-18).
  // Its cache is named for its version (sw.js CACHE, build.py __BUILD__).
  navigator.serviceWorker.addEventListener('controllerchange', () => {
    const was = had;
    had = true;
    if (!was) return;
    // This fires while the new worker is still activating, before it has
    // deleted the old version's cache: looked at then, the old name was always
    // there, so no update was ever news (0.39.4 to 1.0.1). Wait it out first.
    const sw = navigator.serviceWorker.controller;
    const active = new Promise((done) => {
      if (!sw || sw.state === 'activated') { done(); return; }
      sw.addEventListener('statechange', () => { if (sw.state === 'activated') done(); });
    });
    active.then(() => caches.keys()).then((keys) => keys.some((k) => k.startsWith(`fretzpod-shell-${api.VERSION}-`)))
      .catch(() => false)
      .then((same) => { if (!same) { fresh = true; log('a new version is ready'); } });
  });
  // This page itself may be old already: a tab Chrome brought back can come
  // from its cache (sw.js, no-cache). Once sw.js is up to date, its saved copy
  // says which version is current. Reloads right away if nothing's going on,
  // once per version, so it can never go round in circles.
  async function openedOld(reg) {
    await reg.update().catch(() => {});
    const sw = reg.installing || reg.waiting || reg.active;
    if (!sw) return;
    if (sw.state !== 'activated') {
      await new Promise((done) => sw.addEventListener('statechange', () => { if (sw.state === 'activated') done(); }));
    }
    const shells = (await caches.keys()).filter((k) => k.startsWith('fretzpod-shell-'));
    // Both halves: the page can be old with new scripts, or the other way around.
    const page = `fretzpod-shell-${document.documentElement.dataset.build}`;
    if (!shells.length || (shells.includes(page) && page.startsWith(`fretzpod-shell-${api.VERSION}-`))) return;
    fresh = true;
    const key = 'fp.reloadedFor';
    if (sessionStorage.getItem(key) === shells[0]) return;
    log('opened an old copy');
    // On a later return instead, if anything's going on (typing a password too).
    if (player.playing || (ui && ui.stack.length > 1) || document.activeElement?.tagName === 'INPUT') return;
    sessionStorage.setItem(key, shells[0]);
    location.reload();
  }
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    if (fresh && !player.playing && ui.stack.length === 1) { location.reload(); return; }
    if (Date.now() - looked < WEB_LOOK_MS) return;
    looked = Date.now();
    navigator.serviceWorker.getRegistration().then((r) => r?.update()).catch(() => {});
  });
}

log(`opened v${api.VERSION} (${streamType ? streamType.mime : 'no stream support'}, ${api.AWAY ? 'away' : 'home'})`);
