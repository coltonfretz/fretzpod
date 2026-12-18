// TV row comes back after a missed /Tuner/tv answer (0.39.3). Usage: node tvretry.mjs <url> <userId>
import { firefox } from 'playwright';
const [url, userId] = process.argv.slice(2);
const b = await firefox.launch();
const p = await b.newPage();
p.on('pageerror', (e) => console.log('pageerror', e.message));
let asks = 0;
await p.route('**/Tuner/tv', (r) => (++asks === 1 ? r.abort() : r.continue()));
await p.goto(url);
await p.evaluate((u) => { localStorage['fp.session'] = JSON.stringify({ token: 'dev', userId: u, name: 'test' }); }, userId);
asks = 0;
await p.reload();
await p.waitForFunction(() => window.fpDebug, null, { timeout: 15000 });
const rows = () => p.evaluate(() => document.body.innerText.split('\n').map((t) => t.trim()));
await p.waitForTimeout(3000);
console.log('after failed ask:', asks, 'asks,', (await rows()).includes('TV') ? 'TV shown' : 'no TV');
await p.waitForTimeout(28000);
await p.keyboard.press('ArrowDown');
await p.waitForTimeout(3000);
console.log('after 31 s + a turn:', asks, 'asks,', (await rows()).some((t) => t.startsWith('TV')) ? 'TV shown' : 'no TV');
for (let i = 0; i < 3; i++) { await p.keyboard.press('ArrowUp'); await p.waitForTimeout(500); }
await p.waitForTimeout(31000); await p.keyboard.press('ArrowDown'); await p.waitForTimeout(2000);
console.log('settled, a minute later:', asks, 'asks');
await b.close();
