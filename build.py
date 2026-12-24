#!/usr/bin/env python3
"""Builds Fretzpod for one site: python3 build.py [site_dir] [out_dir]
   or the app build (BYOS):    python3 build.py --app [out_dir]

Reads site_dir/site.json (default: site/) and writes out_dir (default: build/):
  html/          the app, ready to serve (from app/, minus vendor/ and guide/)
  vendor/        hls.js, served at /vendor/ (TV only)
  guide/         the User Guide, served at /guide/ (from app/guide/)
  default.conf   the nginx config

WHY a build step at all, when the app is plain JavaScript: a few things
differ per site or per deploy, and filling them in here keeps the repo files
generic and nobody hand-editing them:
- app/config.js is replaced with the site's settings (server name, which
  Jellyfin each address of the app talks to).
- sw.js (and index.html) gets __BUILD__ = version + a fingerprint of the app files, so any
  change makes phones install a fresh copy (no hand-bumped cache name), and
  __SHELL__ = every app file, so the offline copy never misses a new one.
- nginx/default.conf gets the same Jellyfin table (for its Content Security
  Policy), the TV servers from app/tv-hosts.json, and the optional helpers
  (Speakers, High Scores): their sections become a plain 404 when the site
  doesn't run them, which is also how the app knows to hide Speakers.

The User Guide gets the server name and version filled in, and the site
folder's guide-support.html (if there is one) replaces its generic support
chapter: how to reach the person who runs this server is the site's own
business and stays out of the repo.

--app builds the copy the Android app carries inside it (android/build.sh):
no site, no server. The person types their own Jellyfin's address at
sign-in (api.js BYOS). Everything lands in one folder, out_dir/www/
(default build-app/), served by the app at its root: the app files plus
guide/ (not vendor/: TV loads hls.js from the site, tv.js loadHls). No nginx config and no helpers of its own (Speakers,
High Scores); if site/site.json has android.url and helpers, the app uses
that site's helpers while it's signed in to that site's Jellyfin.

site.json (see examples/site.json):
  serverName   "Sign in to <serverName>"
  purpleName   Settings > Body name for the purple body (default "Purple")
  jellyfin     {"default": URL, "byHost": {"host[:port]": URL}}
  helpers      optional {"resolver": DNS IP, "speakers": URL, "scores": URL, "dj": URL}
  namespace    Kubernetes only, used by deploy.sh
  prizesOpenFor optional [{"server": https URL, "user": Jellyfin username}]
               accounts that get every prize body open (bodies.js). --app also reads this one key from
               site/site.json if it's there, so the owner's app has them too.
"""
import hashlib
import json
import os
import re
import shutil
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(ROOT, "app")
APP_BUILD = len(sys.argv) > 1 and sys.argv[1] == "--app"
if APP_BUILD:
    SITE = None
    OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, "build-app")
else:
    SITE = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "site")
    OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, "build")


def fail(msg):
    sys.exit(f"build.py: {msg}")


if APP_BUILD:
    site = {"jellyfin": {"default": "", "byHost": {}}}
    try:
        with open(os.path.join(ROOT, "site", "site.json")) as f:
            own = json.load(f)
        site["prizesOpenFor"] = own.get("prizesOpenFor") or []
        # The owner's site's helpers (Speakers, High Scores), for when the
        # app is signed in to that site's Jellyfin (api.js helperBase).
        pod = ((own.get("android") or {}).get("url") or "").strip()
        server = ((own.get("jellyfin") or {}).get("default") or "").strip()
        if pod and server and own.get("helpers"):
            site["podHelpers"] = {"server": server.rstrip("/"), "url": pod.rstrip("/") + "/"}
    except FileNotFoundError:
        pass
else:
    try:
        with open(os.path.join(SITE, "site.json")) as f:
            site = json.load(f)
    except FileNotFoundError:
        fail(f"no {SITE}/site.json. Copy examples/site.json there and fill it in (README, Install).")

jf = site.get("jellyfin") or {}
default_jf = (jf.get("default") or "").rstrip("/")
by_host = {h: u.rstrip("/") for h, u in (jf.get("byHost") or {}).items()}
if not default_jf and not APP_BUILD:
    fail('site.json needs jellyfin.default, the Jellyfin address the app uses (e.g. "https://jellyfin.example.com")')
for url in [default_jf, *by_host.values()] if not APP_BUILD else []:
    if not re.fullmatch(r"https?://[^\s/\"';]+", url):
        fail(f"not a plain http(s)://host[:port] address: {url!r}")
for host in by_host:
    if not re.fullmatch(r"[A-Za-z0-9.-]+(:\d+)?", host):
        fail(f"byHost keys are the app's host[:port] as typed in the browser, got {host!r}")

shutil.rmtree(OUT, ignore_errors=True)
# The app build serves everything from one root; a site serves html/ at /
# and vendor/, guide/ beside it (nginx).
WEB = os.path.join(OUT, "www") if APP_BUILD else OUT
html = WEB if APP_BUILD else os.path.join(OUT, "html")
os.makedirs(html)

# ---- app ----
for name in sorted(os.listdir(APP)):
    src = os.path.join(APP, name)
    if os.path.isfile(src):
        shutil.copy(src, html)
# Not in the app build (2026-12-05): hls.js was a quarter of the APK (189 KB
# of ~730, against the ~760 KB a ConfigMap can serve), and TV, its only user,
# needs this site's Tuner plugin and a connection anyway. The app loads it
# from the site's helpers address instead (tv.js loadHls).
if not APP_BUILD:
    shutil.copytree(os.path.join(APP, "vendor"), os.path.join(WEB, "vendor"))
# A folder of its own (served at /guide/), not part of the app's files: the
# guide's pictures would crowd the app's ConfigMap toward its 1 MiB limit,
# and the offline copy of the app (sw.js) has no need for them.
shutil.copytree(os.path.join(APP, "guide"), os.path.join(WEB, "guide"))

config = {
    "serverName": site.get("serverName") or "Jellyfin",
    "purpleName": site.get("purpleName") or "Purple",
    "jellyfin": {"default": default_jf, "byHost": by_host},
}
if site.get("prizesOpenFor"):
    config["prizesOpenFor"] = list(site["prizesOpenFor"])
if APP_BUILD:
    config["byos"] = True
    if site.get("podHelpers"):
        config["podHelpers"] = site["podHelpers"]
with open(os.path.join(html, "config.js"), "w") as f:
    f.write("// Written by build.py from site/site.json. Edit that, not this.\n")
    f.write("export default " + json.dumps(config, indent=2) + ";\n")

with open(os.path.join(APP, "api.js")) as f:
    version = re.search(r"^export const VERSION = '([^']*)'", f.read(), re.M).group(1)
digest = hashlib.sha256()
files = sorted(n for n in os.listdir(html) if os.path.isfile(os.path.join(html, n)))
for name in files:
    with open(os.path.join(html, name), "rb") as f:
        digest.update(f.read())
shell = ",".join(n for n in files if n != "sw.js")
sw = os.path.join(html, "sw.js")
with open(sw) as f:
    text = f.read()
text = text.replace("__BUILD__", f"{version}-{digest.hexdigest()[:10]}").replace("__SHELL__", shell)
with open(sw, "w") as f:
    f.write(text)
# The page carries the same mark, so it can tell when it's an old copy (main.js openedOld).
page_file = os.path.join(html, "index.html")
with open(page_file) as f:
    text = f.read()
with open(page_file, "w") as f:
    f.write(text.replace("__BUILD__", f"{version}-{digest.hexdigest()[:10]}"))

# ---- the User Guide ----
guide_page = os.path.join(WEB, "guide", "index.html")
with open(guide_page) as f:
    page = f.read()
support = os.path.join(SITE, "guide-support.html") if SITE else None
if support and os.path.exists(support):
    with open(support) as f:
        page = re.sub(r"<!-- BEGIN SUPPORT -->.*?<!-- END SUPPORT -->", lambda m: f.read().strip(), page, flags=re.S)
page = (page.replace("__SERVER__", config["serverName"]).replace("__PURPLE__", config["purpleName"])
            .replace("__VERSION__", version))
with open(guide_page, "w") as f:
    f.write(page)

if APP_BUILD:
    print(f"built {WEB} (v{version}, app build: the person picks their server)")
    sys.exit(0)

# ---- nginx ----
with open(os.path.join(APP, "tv-hosts.json")) as f:
    tv_hosts = " ".join("https://" + h for h in json.load(f)["hosts"])
with open(os.path.join(ROOT, "nginx", "default.conf")) as f:
    conf = f.read()

rows = [f'    default "{default_jf}";'] + [f'    "{h}" "{u}";' for h, u in by_host.items()]
helpers = site.get("helpers") or {}
conf = (conf.replace("__JELLYFIN_MAP__", "\n".join(rows))
            .replace("__TV_HOSTS__", tv_hosts)
            .replace("__RESOLVER__", helpers.get("resolver") or "127.0.0.11"))

STUB = {"speakers": "    location /speakers/ { return 404; }",
        "scores": "    location /scores/api/ { return 404; }",
        "dj": "    location /dj/api/ { return 404; }"}
for name, stub in STUB.items():
    block = re.compile(rf"    # BEGIN {name}\n.*?    # END {name}", re.S)
    url = helpers.get(name)
    if url:
        if not re.fullmatch(r"https?://[^\s;\"']+", url):
            fail(f"helpers.{name} must be a plain http(s) address, got {url!r}")
        conf = conf.replace(f"__{name.upper()}_URL__", url)
    else:
        conf = block.sub(stub, conf)
if "__" in re.sub(r"#.*", "", conf):
    fail("an nginx placeholder was left unfilled")
with open(os.path.join(OUT, "default.conf"), "w") as f:
    f.write(conf)

print(f"built {OUT} (v{version}; helpers: {', '.join(k for k in STUB if helpers.get(k)) or 'none'})")
