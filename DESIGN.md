# Fretzpod design notes

Why Fretzpod works the way it does. The code comments point here by section name.

## How it fits together

```
phone ──► Fretzpod (nginx: static files, plus /speakers/, /scores/api/ and /dj/api/ to the optional helpers)
  │
  └──────► Jellyfin (every music, art and library request, straight from the browser)
```

**The browser talks to Jellyfin directly, not through Fretzpod.** Jellyfin answers cross-site requests (`Access-Control-Allow-Origin: *`), so no proxy is needed. That keeps two things true:

- Music requests take the same path as any other Jellyfin client. If your Jellyfin tells home from away by the client's address (for remote bitrate limits), that keeps working. A relay in the middle would make everyone look like they're at home.
- Fretzpod itself is static files: no Jellyfin key, no secrets, nothing worth breaking into.

**Fretzpod gets its own address, not a path under Jellyfin's.** Pages on the same address share browser storage, and Jellyfin's web player keeps its login there. On separate addresses, a bug in one can't read the other's login.

**Which Jellyfin a copy uses** comes from `site.json` (`jellyfin.byHost`, else `jellyfin.default`). An https page isn't allowed to call plain http, so a copy opened over https from outside needs Jellyfin's https address, while a home copy on plain http can use the LAN one. nginx's Content Security Policy allows each copy only the Jellyfin it uses.

## Sign-in

- **Quick Connect** (the default): the app shows a code, you approve it in another Jellyfin app or the web UI. No password typed on a phone.
- **Username and password**: `POST /Users/AuthenticateByName`.
- The session token stays in the app's own browser storage. The phone shows up in Jellyfin under Dashboard > Devices as "Fretzpod"; delete it there and the session ends. Sign Out logs the session out and wipes storage.
- Songs are fetched with `fetch()` and the `Authorization` header, so the token never sits in a URL. The one exception is basic mode (below), where a plain `<audio src>` can't send headers; that URL carries `ApiKey=` like Jellyfin's own web player does, and is never logged.

## Playback

**One continuous stream.** One `<audio>` element plays one endless Media Source stream, and the app appends the next song before the current one runs out. To the browser it's a single long track.

Why: tested on an Android phone with the screen off, every approach that started a new song (a second player, swapping the source, either on the `ended` event or on a timer) stopped at the first song change. Once the screen is off, Android Chrome freezes a page that stops making sound, even for a moment, and won't start audio again until the screen is on. Only the continuous stream kept playing: three song changes in eleven minutes, locked, each within a second.

- One stream means one format, so Jellyfin transcodes every song to AAC (320k, or 128k on Data saver). Gapless playback comes almost free: the encoder silence AAC adds at each song edge (~55 ms) is trimmed as songs enter the stream (player.js trimEdges, 0.35.7).
- About 90 s is kept buffered ahead of the playhead and anything older than 60 s behind is trimmed, so memory stays small however long it plays.
- Skip, previous and seeking far back restart the stream at the new spot (allowed, since they're user actions).
- **Play Next** (the hold menu) can't just slot a song into the queue: the next song is usually already fetched and sitting in the stream. So songs already in the stream after the current one are dropped, their audio is cut off the end of the stream, and the new next song is appended in their place. The song playing is never touched, so there's no gap. Chrome refuses to move where the next append lands while its parser is mid-song, so the parser is reset first.
- **Up Next** (Remove, and moving a song up) works the same way: drop what's in the stream after the song playing, change the queue, let pump() fetch the new next song. The song a second from starting already counts as playing, so Up Next leaves it out rather than offer a change that can't take. On Sonos the speaker holds its own copy of the next 40 songs and has no remove, so a change inside those reloads them at the same spot (a short pause).
- Lock screen and notification controls through the Media Session API.
- **Basic mode** is the last resort for browsers with no usable Media Source: a plain `<audio>` per song. It works anywhere, but on Android the music may stop between songs with the screen off.
- Lyrics from Jellyfin when it has them. Timed lyrics follow the song (word by word or line by line); untimed ones are a page you scroll with your finger, since an even pace through them is a guess. Nothing fetched from outside.

## EQ

`app/eq.js`. The `<audio>` element goes through Web Audio: a preamp (the precut), ten peaking filters an octave wide at the iTunes graphic EQ's bands (32 Hz to 16 kHz), then crossfeed (each side also gets the other, low-passed at 700 Hz and 0.3 ms late; direct 0.72 + crossed 0.28, so bass stays level). Presets are the iPod's list, with shapes by ear; Custom is the ten bands set on the wheel, ±12 dB in half-dB steps, drawn as the filters' real response.

- **Precut:** the whole chain is lowered by the curve's highest point plus 0.5 dB (from 200 points, 20 Hz to 20 kHz), like RepriseOS's Auto precut, so boosts can't clip. Bass Booster comes out about 7 dB quieter for it; that's the trade.
- **Nothing is rerouted until it's needed and safe.** An element given to Web Audio can't be taken back, and a suspended context passes silence. So the graph is only built once EQ or Crossfeed is turned on, and only after the context reports `running` (the autoplay rule needs a tap; every tap and key tries `resume()`). Turned off again, the filters go flat and crossfeed to 0, but the audio stays routed until the page reloads.
- **Screen off, tested on unit 1 (Galaxy A15, WebView 157) 2026-11-25:** Bass Booster + Crossfeed, locked for 10 minutes: the context stayed `running`, the output level was sampled every 5 s (an AnalyserNode on the output) and was never silent except the last fade-out of a song, and it went through 3 song changes. The wheel volume still works (the element's volume applies before Web Audio: 0.25 volume measured 0.24 of the level).
- **Not on iPhone** (Safari suspends Web Audio when the phone locks) and not in Basic mode (audio from Jellyfin's address reaches Web Audio as silence). A Sonos isn't affected; it has its own EQ.
- `eq.tick()` logs "10 s of silence while playing" if the output goes quiet with the music running, the failure this design is guarding against.

## The dedicated players' look

The two Galaxy A15 players wear the Fretzflix colors. `Phone.dressOnce` (sideloaded build only) sets the FzFx wallpaper on the lock and home screens the first time the app runs as the home screen, and never again, so a wallpaper picked by hand stays. The image is `fretzflix-logo/solid.py`'s `fretzflix-phone-1080x2340.png`, kept in the APK as a quality-98 WebP (30 KB; the PNG's 170 KB pushed the APK past deploy.sh's 760 KB ConfigMap cap). An app can't set Samsung's Color palette, so Settings > Phone Colors opens that screen: turn it on, pick the violet swatch (it comes from the wallpaper), Apply. Dark mode dims wallpapers by default (`settings put system display_night_theme_wallpaper 0` stops it, adb only).

## Other browsers and computers

Measured in real engines with Playwright:

| Engine | audio/aac | audio/mpeg | audio/mp4 (AAC) |
|---|---|---|---|
| Chrome | plays | n/a | plays |
| Firefox | refuses | refuses | plays |
| WebKit | says yes, then fails | says yes | plays |

So `app/mp4mux.js` rewraps Jellyfin's ADTS AAC into fragmented MP4 in the page: frames copied byte for byte, no re-encoding (checked sample-identical against the original). Format order: AAC, then MP4, then MP3; a format that claims support but errors hands over to the next, then basic mode. Settings > About shows which one a device got.

- **iPhone:** iOS doesn't let a page set the volume, so on Now Playing the wheel scrubs instead and the phone's buttons do volume. Safari has no web vibration. On iOS 18 and later, Haptics uses a workaround instead: toggling a switch-style checkbox gives the system's haptic tick, so each tick clicks a hidden one (`app/util.js`, `vibrate()`). Not yet confirmed on a real iPhone; the open question is whether iOS allows it while a finger slides round the wheel, or only on a tap (button presses). `tools/engines/haptics-check.mjs` checks the mechanics in WebKit; only a phone can tell whether it buzzes. iOS 17 and older get the click sound only and the Haptics setting is hidden.
- **Computers:** arrow keys turn the wheel, left/right are previous/next, Enter is the center button, Space is play/pause, Esc or Backspace is MENU. The mouse or trackpad scroll wheel turns it too.
- `tools/engines` holds the Playwright checks (`sweep.mjs` walks the whole app in Firefox and WebKit dressed as an iPhone).

## Privacy

Gather nothing about listeners that the app doesn't strictly need.

- **No play reporting** to Jellyfin (`/Sessions/Playing*`): listening on Fretzpod never lands in Jellyfin's activity log, play counts or "now playing". Jellyfin still sees the sign-in, the device, and the requests for the songs and art it serves.
- **Listening history stays on the device** (genius.js, 0.36.0): song ids, times, and played-or-skipped, in localStorage under the account, for Genius and the Top 25 Most Played / Recently Played playlists. Never sent anywhere; Settings > Listening History Off erases it, and so does Sign Out.
- **DJ Mode** asks the helper for a set by song: it sees the song a set starts from and the ones not to repeat, while it answers, and keeps none of it.
- nginx keeps no access log, so no visitor addresses or requests are recorded.
- The app's own log (Settings > About > Log) holds no song names, and Sign Out wipes it.
- No analytics, no CDNs, no outside requests (the Content Security Policy enforces it).

## Security

- Content Security Policy: scripts and styles only from Fretzpod itself, no inline code; network, images and media only to that copy's Jellyfin (plus the TV servers in `app/tv-hosts.json`); no frames.
- Everything from Jellyfin (titles, names) goes into the page as text, never as HTML.
- The example deployments run as non-root with a read-only root filesystem, all capabilities dropped and no service account token.
- Making Fretzpod public adds a static site, not a new way into Jellyfin: sign-in is Jellyfin's own, with its normal failed-login lockout.

## TV

The free channels from the Tuner Jellyfin plugin, on the iPod screen. The TV menu only appears when the plugin is installed.

- Lineup, guide and a playback ticket from the plugin (`/Tuner/tv`, `/Tuner/tv/guide`) with the person's own sign-in. Antenna channels are left out.
- Channels play straight from their own servers with hls.js, and only servers listed in `app/tv-hosts.json` (also the Content Security Policy). The few servers that refuse a web page go through the plugin's relay. A channel on an unlisted server is hidden rather than relayed, so viewers' streams don't ride on the server's connection.
- Turning the wheel surfs (tunes once the wheel settles, so a fast spin skips channels). Turning the phone sideways goes full screen.

## Speakers

Optional, for Sonos speakers controlled by Home Assistant. Pick a speaker and the music moves there; the wheel then drives the speaker. Pick "This phone" and it comes back at the same song and spot. One or more speakers can play together as a Sonos group.

```
phone --/speakers/api--> fretzpod-speakers --HA REST--> Home Assistant --> Sonos
Sonos --PUBLIC_BASE/speakers/audio/<signed link>--> nginx --> fretzpod-speakers --> Jellyfin
```

- `fretzpod-speakers` (stdlib Python) holds the Home Assistant token and its own Jellyfin key, so neither reaches a phone or a speaker.
- **Only allowed accounts.** It checks the phone's own Jellyfin sign-in (`/Users/Me`) against `ALLOWED_USERS`. Anyone else gets "not allowed" and never sees a Speakers menu.
- **From the Android app too.** The app's pages have no site behind them, so it calls a site's helpers at the site's full address (`site.json` `android.url`), only while signed in to that site's Jellyfin (`api.js` `helperBase`). nginx gives the app's origin (`https://appassets.androidplatform.net`) CORS headers on the helpers' `/api/` paths only and answers their preflight. High Scores comes along the same way.
- **Signed song links, not keys.** A Sonos downloads songs itself, and Home Assistant's history stores every address a speaker played. So the speakers only ever get links like `/speakers/audio/<song>.<mode>.<expiry>.<signature>.flac`: one song, 12 hours, useless for anything else. A speaker left paused on one of these past its 12 hours keeps asking for it about once a second, indefinitely; the helper notices the expired link, finds the speaker sitting on it, and clears that speaker's queue (never one that's playing).
- Original files where Sonos can play them (MP3, AAC, FLAC up to 48 kHz), with byte ranges so the speaker can seek. Anything else is converted to 320k MP3.
- Speaker state is read from the speaker itself over UPnP, because Home Assistant's copy can run about 30 s stale when the speakers can't push events back to it. Commands still go through Home Assistant.
- **Watching, not polling (0.35.0).** While music plays on a speaker the app holds one request open (`/speakers/api/watch`). The helper looks at the speaker once a second, from inside, only while a phone is watching, and answers as soon as something the app shows changes: the song, play/pause, volume, grouping, or a jump in position (a seek). With nothing changing it answers after 25 s anyway with a fresh position, and the app asks again. Until 0.34 the app asked every 2 s: about 1,800 requests an hour through the public edge, plus a CORS preflight before every third. The speakers can't push changes to the helper (see the last point), which is why the helper still does the asking. nginx's `Access-Control-Max-Age` keeps the app from re-asking the preflight.
- **Play Next on a speaker** goes into the speaker's queue right after the song playing, by asking the speaker where it is and adding at exact positions over UPnP. Home Assistant's own "play next" works from its stale copy, so near a song change it would land a song off.
- **Grouping from elsewhere.** Home Assistant (or the Sonos app) can add or drop a speaker too. The helper reports which speaker each one follows, so the app keeps its "Living Room + Sunroom" name right. When the lead speaker leaves a group, Sonos hands its queue and spot to a speaker that stays, mid-song; the app notices the lead went quiet while another speaker plays its songs, and follows the music there. Dropping the lead from the Speakers menu works the same way, so neither path restarts the song.
- On my setup the speakers sit on a separate network that must never reach into the server's, so `PUBLIC_BASE` is Fretzpod's public https address and songs come in from outside like any visitor.

## DJ Mode

Optional (1.1.0). An endless set where each song is blended into the next. `fretzpod-dj` (`dj/dj.py`) does the listening, the picking and the mixing; the app plays the result.

```
nightly:  music files ──► dj.py analyze ──► songs.db (tempo, beats, key, levels, how it sounds)
playing:  phone ──/dj/api/set──► songs in order, each with where it hands over to the next
          phone ──/dj/api/blend/A-B.aac──► A's end mixed into B's start
stream:   ...A up to the cut │ blend │ B from where the blend leaves it...
```

- **Why the server mixes.** Overlapping two songs takes two players, and Android won't start the second one with the screen off ("Playback"). So the overlap is made ahead of time and is just more audio in the one stream.
- **What goes together.** How a song sounds comes first (tone color, brightness, busyness, dynamics, and shared genres), tempo second. In listening tests a perfect beat match between two moods was the worst result, and a plain fade between two that belong together was fine. Each step has to be close, and the whole set stays near its first song, since small steps alone wander from metal to bedroom pop. A song nothing goes with makes a short set, and then it moves somewhere new.
- **The blend.** If both have a steady beat within 8% in tempo: 8 or 16 beats (3-9 s) on one shared beat grid that slides from A's tempo to B's, one bass at a time. It ends as B reaches its full level, and starts while A is still at its own, so nothing fades for long or into a quiet intro. Otherwise: a 1.8 s hand-over. Where the beats found don't match what's heard at that spot (more than 35 ms), it's a hand-over too.
- **To the sample.** A stays whole in the stream until its blend has arrived. Then its end is cut off, the blend goes in through an append window without its encoder silence, and B is fetched from the exact spot. Recorded from Chrome and compared with the files, everything sat within 1 ms.
- **Nothing depends on it.** No blend within 20 s, the helper gone, or the queue changed: the songs follow each other gapless, as always. Play Next after a blend is in the stream takes it out again and fetches the end of the song playing.
- **Not everywhere.** Blends need the raw AAC stream: Chrome and the Android app. Firefox and iPhone get the same songs in the same order, gapless or nearly. So do speakers, which play their own queue; they're handed 60 songs up front. Offline there's no DJ Mode.
- **Who sees what.** The helper asks Jellyfin with the phone's own sign-in which songs that person can see, and picks only from those.
- **Asked ahead.** Which songs a person can see takes Jellyfin 4 s or more to list, so the helper asks as soon as the app opens (`status`), and keeps the answer.
- **Two pods.** The nightly job has the Jellyfin key and the internet, and nothing can call it. The service has neither, runs as nobody, and gets the music and `songs.db` read-only. The job also puts numpy, scipy and ffmpeg on their shared volume, so there's no image to build.

## High scores

Optional. One shared board per game (Star Pinball, Fishing Trip) for everyone on the server. Fishing Trip's board is each person's points total, which only goes up, so it's sent after every catch.

- `fretzpod-scores` (stdlib Python) holds no secrets. It asks Jellyfin `/Users/Me` with the phone's own sign-in to know who's posting.
- It keeps, per Jellyfin user id, a number and a name the person picked, and per game their best score and the day they set it. One JSON file, no request log. Jellyfin names are never stored or shown: you're "Player 3" until you pick a name with the wheel (A-Z, 0-9, space, dash, up to 10, unique).
- Scores that can't be sent wait on the phone and go with the next submit.
- Anyone signed in could post a made-up score with curl. It's a board among friends; to drop one, delete it from `/data/scores.json`.

## Tiki Golf

An original minigolf game inspired by the tiki minigolf in the PS2 game *Madagascar* (2005). Original holes and art; nothing copied. Two courses of nine holes. Turn the wheel to aim, press the center to lock it, then again to stop the power meter. Gadgets include gates, pool bumpers, tubes, moles, cranes, slopes and moving obstacles. Every hole is checked in `tools/sims` to be finishable at or under par. Coins from good holes buy balls and trails in the Shop.

## Star Pinball

An original space pinball table, in the spirit of the pinball game that came with old Windows. Original table, rules and art; nothing copied. Previous and next are the left and right flippers, holding the center pulls the plunger. Missions in a loop fly you planet to planet: light the three top lanes, hit the bumpers, ride the ramp, knock down the drop targets, shoot the black hole (that one ends in multiball). Lanes also raise the multiplier, and a full loop of missions gives an extra ball. The table is drawn in perspective from a fixed camera behind the flippers: the far end is narrower, the ball shrinks as it rolls away and has a shadow, and walls, bumpers and the ramp have height. The physics stays flat; only the ramp (a set path the ball rides above the table, rolling back out if it's too slow) and the drawing use height. `tools/sims/pinball.mjs` checks the table holds the ball and nothing gets stuck.

Three tables, all sharing the lower half (flippers, slingshots, inlanes, plunger) so the flippers feel the same everywhere: Star Run (the first), Nebula (a planet bumper with a moon going round it, the ramp on the right) and Event Horizon (a star with two moons, two ramps crossing over the top, the black hole in the middle). Moons are bumpers on the move; a hit is worked out against the moon's own speed. Every game's score adds to a points total kept on the phone, which opens the other tables (200k, 500k) and four more balls (50k to 700k) from the Star Pinball menu. The balls only change the look (a comet and the sun leave a tail), so scores stay comparable, and all tables share the one high score board. The total starts from the best score already on the phone, so games from before count.

Flippers can't wait for a thumb to lift, which is when the wheel normally counts a press, and both get held at once. So a screen can turn on the wheel's raw mode (`rawButtons`): each button reports when it's touched and when it's let go, one per thumb, and turning is off. Only Star Pinball uses it; everywhere else the wheel works as before.

## Fishing Trip

Fishing from the shore, in the spirit of the console RPG fishing minigames (Breath of Fire 3's in particular): pick out the fish you want, get it to take the lure, fight it in, and fill a Fish Log. It replaced Space Sheep (2026-11-08), which asked for too many buttons in too small a ring. Original fish art, places and rules; nothing copied.

The wheel is the reel. Aim by turning, center starts the power bar and center again casts. With the lure in the water, turning forward reels it in (a moving lure is what draws fish), previous and next steer it sideways, and center twitches it. Each kind of fish only takes certain lures. A fish that likes the lure comes over and nibbles; the phone buzzes when it bites and center hooks it. Center during the nibble is too early and missing the bite is too late; either way the fish leaves, and the screen says which. Reeling fast (a quarter turn inside a second) spooks fish that are coming over; a slow, steady reel draws them. In the fight, reeling raises the line tension and the fish's pull raises it more, and both sag when you stop: no steady pace holds the marker in the green, so you watch the bar, spinning forward or back. The green also drifts along the bar, further and faster for stronger, wilder fish and faster still during a run. Too high for too long snaps the line, too slack lets the fish throw the hook, and tapping center during a run breaks it. `tools/sims/fishing.mjs` checks a careful player lands nearly everything and one who just spins forward loses everything.

Three spots (Lily Pond, Rocky River at 2,000 points, Sea Cliffs at 6,000), four lures (Worm, Spinner at 300, Frog at 1,500, Glow Jig at 4,000) and 18 kinds of fish, one rare legend per spot. Points from every catch add up on the phone, and a first catch of a kind counts double. Play/pause does nothing in the game, because the reel spins right past it. A bite gets its own double buzz and a water drop sound (with the Clicker on), so it stands out from the reel's ticks.

## Pausing the games

All three games share one pause menu (`app/pause.js`): Resume, or quit. A fresh-eyes playtest found MENU did something different in each game, and in Star Pinball one tap quit the game, with the flippers on the same ring. Now, mid-game, a MENU tap only shows "Hold MENU to pause", and holding MENU about a second opens the menu. In the menu the wheel picks, center chooses and a MENU tap resumes. End screens (Game Over, the scorecard) still leave on a tap. Play/pause also opens the menu in Tiki Golf; in Star Pinball it only resumes, because a thumb sliding off a flipper during multiball kept pausing the game. The game decides with `back()` (true keeps MENU) and `holdMenu()` (true leaves; the games open the menu themselves and return false), both in `ui.js`. In raw mode the wheel doesn't time holds, so `ui.js` times MENU's hold itself, and Star Pinball drops raw mode while paused so the wheel can turn and click through the menu.

## Prize bodies

Three gold bodies and a clear case, in Settings > Body once unlocked (`app/bodies.js`). Each game's lifetime total, kept on the phone, unlocks a gold body with that game's symbol pressed into the bottom right corner: 5,000,000 Star Pinball points (two flippers), 1,500 Tiki Golf coins ever earned (a club and ball on a tee; worked out as coins in hand plus what the owned shop items cost), 100,000 Fishing Trip points (a rod with its line and hook). They're meant to take a long while. Having all three unlocks the clear case: the insides (hard drive, ribbon cable, battery, logic board) drawn behind smoky plastic with a frosted wheel. Locked bodies aren't offered in Settings, and a saved one that isn't open (cleared storage) falls back to silver. Each game's title menu shows a Gold Body row with progress; once it's open, picking it puts it on. A new body is announced once, on the end screen of whichever game is played next (`newBodies`).
