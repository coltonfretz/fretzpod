#!/usr/bin/env bash
# Kubernetes deploy: builds the site (build.py), pushes the app, nginx config
# and helper code into ConfigMaps, applies the site's manifests, restarts only
# the pods whose files changed. Usage: ./deploy.sh [site_dir]  (default: site/)
#
# site_dir holds site.json plus the manifests to apply: fretzpod.yaml, and
# speakers.yaml / scores.yaml / dj.yaml for the optional helpers (start from
# examples/kubernetes/). A helper without its manifest is simply not deployed.
#
# Safe to run any time for phones: they stream from Jellyfin, not from here.
# A Sonos playing through Speakers downloads each song through the
# fretzpod-speakers pod, which only restarts when speakers.py changes.
set -euo pipefail
cd "$(dirname "$0")"
SITE=${1:-site}
NS=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1])).get('namespace') or 'fretzpod')" "$SITE/site.json")

BUILD=$(mktemp -d)
trap 'rm -rf "$BUILD"' EXIT
python3 build.py "$SITE" "$BUILD"

# Everything is built and checked before anything goes live (2026-12-05,
# after a review: the APK size check used to run after the app's ConfigMaps
# were already applied, so a failure left a half-deployed site). Each
# ConfigMap is written to $BUILD/cm/ first, checked, dry-run on the server,
# and only then applied.
#
# Server-side apply: a plain `kubectl apply` copies the whole ConfigMap into an
# annotation capped at 256 KB, which app files will outgrow long before the
# ConfigMap's own 1 MiB limit.
mkdir -p "$BUILD/cm"
cm() {
  local name=$1; shift
  kubectl -n "$NS" create configmap "$name" "$@" --dry-run=client -o yaml > "$BUILD/cm/$name.yaml"
}
fail() { echo "deploy: $*" >&2; exit 1; }
cm fretzpod-app --from-file="$BUILD/html/"
# --from-file=dir/ skips subfolders; vendor (hls.js) is its own ConfigMap.
cm fretzpod-vendor --from-file="$BUILD/vendor/"
cm fretzpod-guide --from-file="$BUILD/guide/"
cm fretzpod-nginx --from-file=default.conf="$BUILD/default.conf"
# The sideloaded Android app's self-update (android/build.sh writes dist/):
# served at /app/, in its own ConfigMap like hls.js. Optional; the pod
# runs without it.
APK_INPUTS=()
if [ -f dist/fretzpod.apk ] && [ -f dist/version.json ] \
   && python3 -c 'import json,sys; sys.exit(0 if (json.load(open(sys.argv[1])).get("android") or {}).get("url") else 1)' "$SITE/site.json"; then
  # The APK bundles the web app: one built before the last VERSION bump would
  # hand players an older app than the page.
  want=$(sed -n "s/^export const VERSION = '\(.*\)';/\1/p" app/api.js)
  have=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' dist/version.json)
  [ "$want" = "$have" ] || fail "dist/ holds the $have APK but app/api.js says $want: run android/build.sh first"
  cm fretzpod-apk --from-file=fretzpod.apk=dist/fretzpod.apk --from-file=version.json=dist/version.json
  APK_INPUTS=(dist/version.json)
fi
DEPLOYS=(fretzpod)
manifests=(-f "$SITE/fretzpod.yaml")
for helper in speakers scores dj; do
  if [ -f "$SITE/$helper.yaml" ]; then
    python3 -m py_compile "$helper/$helper.py" || fail "$helper/$helper.py doesn't compile"
    cm "fretzpod-$helper-code" --from-file="$helper/$helper.py"
    manifests+=(-f "$SITE/$helper.yaml")
    DEPLOYS+=("fretzpod-$helper")
  fi
done
# A ConfigMap holds at most 1 MiB (1,048,576 bytes of data; the YAML's base64
# for the APK is 4/3 of it). Warn from 90%, refuse past 98%.
for f in "$BUILD"/cm/*.yaml; do
  n=$(stat -c %s "$f")
  [ "$n" -lt 1027000 ] || fail "$(basename "$f" .yaml) is $n bytes, over a ConfigMap's 1 MiB"
  [ "$n" -lt 943000 ] || echo "deploy: warning: $(basename "$f" .yaml) is $n bytes, $((n * 100 / 1048576))% of a ConfigMap's limit" >&2
done
kubectl apply --server-side --force-conflicts --dry-run=server -f "$BUILD/cm/" >/dev/null || fail "the server refused a ConfigMap (dry run); nothing changed"
kubectl apply --dry-run=server "${manifests[@]}" >/dev/null || fail "the server refused a manifest (dry run); nothing changed"

# All checked: now for real.
kubectl apply --server-side --force-conflicts -f "$BUILD/cm/"
kubectl apply "${manifests[@]}"

# Restart only what changed: each pod template carries a hash of the files
# it serves. Patching in the same hash is a no-op, so an unchanged pod keeps
# running (a playing speaker isn't cut off by a page-only deploy); a new hash
# rolls the pod right away instead of waiting up to a minute for the
# ConfigMap volume to catch up.
stamp() {
  kubectl -n "$NS" patch deploy "$1" --type merge \
    -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"fretzpod/inputs\":\"$2\"}}}}}"
}
stamp fretzpod "$(cat "$BUILD"/html/* "$BUILD"/vendor/* "$BUILD"/guide/* "$BUILD/default.conf" "$SITE/fretzpod.yaml" "${APK_INPUTS[@]}" | sha256sum | cut -c1-16)"
for helper in speakers scores dj; do
  if [ -f "$SITE/$helper.yaml" ]; then
    stamp "fretzpod-$helper" "$(cat "$helper/$helper.py" "$SITE/$helper.yaml" | sha256sum | cut -c1-16)"
  fi
done
for d in "${DEPLOYS[@]}"; do
  kubectl -n "$NS" rollout status "deploy/$d" --timeout=120s
done

# Optional: a hook the site can use to record the live state somewhere
# (mine commits the cluster's manifests to a private repo).
if [ -x "$SITE/after-deploy.sh" ]; then
  "$SITE/after-deploy.sh"
fi
