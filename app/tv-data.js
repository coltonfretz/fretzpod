// TV's lineup and guide, shared by the channel list (ui.js) and the TV screen
// (tv.js). Split from tv.js (0.35.2) so opening the menus doesn't load the
// TV screen; it loads when a channel is picked.
import * as api from './api.js';
import { log } from './util.js';

const GUIDE_MAX_AGE = 5 * 60e3;

// Lineup and guide, shared by the channel list and the TV screen.
export const tvData = {
  ticket: '',
  channels: [],
  guide: {},
  guideAt: 0,
  async load() {
    const d = await api.request('/Tuner/tv');
    this.ticket = d?.enabled ? d.ticket : '';
    try { allowed = (await (await fetch('tv-hosts.json')).json()).hosts; } catch { allowed = []; }
    // Channels on servers outside the list are left out rather than relayed:
    // the CSP would block them anyway, and the relay would route their
    // viewing through the home connection.
    const free = d?.enabled ? d.channels.filter((c) => c.kind === 'free') : [];
    this.channels = free.filter((c) => hostOk(c.url));
    if (this.channels.length < free.length) log(`tv: ${free.length - this.channels.length} channels on servers not in tv-hosts.json`);
    // The guide can take a while when the plugin rebuilds it (every 10 min);
    // the channel list doesn't wait more than a moment for it.
    await Promise.race([this.refreshGuide(), new Promise((r) => setTimeout(r, 2000))]);
    return this.channels;
  },
  async refreshGuide() {
    if (Date.now() - this.guideAt < GUIDE_MAX_AGE) return;
    try { this.guide = (await api.request('/Tuner/tv/guide')) || {}; this.guideAt = Date.now(); } catch { /* keep the old one */ }
  },
  now(ch) { return this.guide[ch.number]?.now?.title || ''; },
  logo(ch) { return ch.hasLogo ? `${api.JF}/${ch.logo}?t=${encodeURIComponent(this.ticket)}` : ''; },
};

// The servers TV may stream from (tv-hosts.json, also the page's CSP).
let allowed = [];
export const hostOk = (url) => {
  let h;
  try { h = new URL(url).hostname; } catch { return false; }
  return allowed.some((a) => (a.startsWith('*.') ? h.endsWith(a.slice(1)) : h === a));
};
