#!/usr/bin/env bash
#
# mirror_static.sh - fault-tolerant "Save page as -> Complete" using wget. No browser needed.
#
# Best for static or server-rendered pages. For JavaScript-rendered pages (SPAs, content that
# appears while scrolling) use savepage.py, which drives a real browser.
#
# Usage:   ./mirror_static.sh URL [OUTPUT_DIR]
#
# Environment (all optional):
#   RETRIES=4         extra attempts after the first one
#   TIMEOUT=30        network timeout in seconds
#   COOKIES=FILE      Netscape-format cookies.txt to send (for pages behind a login)
#   USER_AGENT=...    override the User-Agent header
#   INSECURE=1        ignore TLS certificate errors
#   WGET_ARGS="..."   extra arguments passed straight to wget (split on spaces)
#
# Exit status: 0 complete | 1 failed | 2 usage error | 3 saved, but some files could not be fetched
#
# Works with the bash 3.2 that ships with macOS and with GNU/Linux bash. Requires wget.

set -u

URL="${1:-}"
OUT="${2:-saved_static}"
RETRIES="${RETRIES:-4}"
TIMEOUT="${TIMEOUT:-30}"
UA="${USER_AGENT:-Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36}"

log() { printf '%s\n' "$*" >&2; }
die() { log "error: $*"; exit 1; }

if [ -z "$URL" ] || [ "$URL" = "-h" ] || [ "$URL" = "--help" ]; then
  sed -n '2,21p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
fi
case "$URL" in http://* | https://*) ;; *) URL="https://$URL" ;; esac
command -v wget >/dev/null 2>&1 || die "wget not found (macOS: brew install wget | Debian/Ubuntu: apt install wget)"
case "$RETRIES" in '' | *[!0-9]*) die "RETRIES must be a whole number" ;; esac

# Only pass options this wget build understands (older versions lack some).
WGET_HELP="$(wget --help 2>&1)"
supports() { printf '%s' "$WGET_HELP" | grep -q -- "$1"; }

ARGS=(
  --page-requisites              # CSS, images, fonts and scripts the page needs
  --convert-links                # rewrite links so the copy works offline
  --adjust-extension             # save pages/styles with .html/.css extensions
  --span-hosts                   # allow requisites hosted on CDNs / other domains
  --restrict-file-names=windows  # file names that are valid on every OS
  --trust-server-names           # name files after the final URL after redirects
  --no-verbose
  --tries=3                      # per-file retries (wget's own, on top of our attempts)
  --waitretry=3
  --retry-connrefused
  --timeout="$TIMEOUT"
  --user-agent="$UA"
  --header="Accept-Language: en-US,en;q=0.9"
)
supports "--retry-on-http-error" && ARGS+=(--retry-on-http-error=429,500,502,503,504)
supports "--compression" && ARGS+=(--compression=auto)
[ -n "${COOKIES:-}" ] && { [ -r "$COOKIES" ] || die "cannot read COOKIES file: $COOKIES"; ARGS+=(--load-cookies "$COOKIES"); }
[ "${INSECURE:-0}" = "1" ] && ARGS+=(--no-check-certificate)

mkdir -p "$OUT" || die "cannot create $OUT"
OUT="${OUT%/}"

TMPS=()
cleanup() {
  local d
  for d in ${TMPS[@]+"${TMPS[@]}"}; do rm -rf "$d" "$d.log"; done
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Rough count of visible text characters in an HTML file (ignores tags, <script> and <style>).
visible_chars() {
  awk 'BEGIN { RS = "<"; skip = 0; n = 0 }
       { i = index($0, ">"); tag = tolower(substr($0, 1, i)); txt = substr($0, i + 1)
         if (tag ~ /^script/ || tag ~ /^style/) skip = 1
         else if (tag ~ /^\/script/ || tag ~ /^\/style/) skip = 0
         if (!skip) { gsub(/[ \t\r\n]+/, " ", txt); n += length(txt) } }
       END { print n }' "$1"
}

total=$((RETRIES + 1))
best="" best_main="" best_files=-1 best_rc=1 success=0
attempt=1
while [ "$attempt" -le "$total" ]; do
  # Every attempt gets a fresh folder: wget would otherwise save duplicates as file.1, file.2 ...
  TMP="$(mktemp -d "$OUT/.attempt.XXXXXX")" || die "cannot create a temporary folder in $OUT"
  TMPS+=("$TMP")
  log "[attempt $attempt/$total] $URL"
  wget "${ARGS[@]}" ${WGET_ARGS:-} --directory-prefix="$TMP" --output-file="$TMP.log" "$URL"
  rc=$?

  # The first "-> path" line of the log is the page itself (later lines are its requisites).
  main="$(sed -n 's/.* -> "\(.*\)" \[[0-9]*\]$/\1/p' "$TMP.log" | head -n 1)"
  if [ -n "$main" ] && [ -s "$main" ]; then
    files="$(find "$TMP" -type f | wc -l | tr -d ' ')"
    if [ "$files" -gt "$best_files" ]; then          # keep the most complete attempt
      [ -n "$best" ] && rm -rf "$best" "$best.log"
      best="$TMP" best_main="$main" best_files="$files" best_rc="$rc"
    fi
    # 0 = perfect; 8 = the page saved but some other file returned an HTTP error (e.g. a broken image)
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 8 ]; then success=1; break; fi
  fi
  [ "$TMP" != "$best" ] && { tail -n 3 "$TMP.log" >&2; rm -rf "$TMP" "$TMP.log"; }

  case "$rc" in
    5) log "TLS certificate could not be verified. If you trust this site, re-run with INSECURE=1"; break ;;
    6) log "The server asked for authentication. Provide cookies with COOKIES=cookies.txt"; break ;;
    2) log "wget rejected its arguments (check WGET_ARGS)"; break ;;
  esac
  if [ "$attempt" -lt "$total" ]; then
    delay=$((2 ** attempt)); [ "$delay" -gt 30 ] && delay=30
    log "  attempt $attempt failed (wget exit $rc); retrying in ${delay}s"
    sleep "$delay"
  fi
  attempt=$((attempt + 1))
done

if [ -z "$best" ]; then
  log "FAILED: nothing usable was downloaded from $URL"
  exit 1
fi

# Publish the best attempt into OUT and keep wget's log next to it.
cp -R "$best"/. "$OUT"/ && cp "$best.log" "$OUT/wget.log" || die "could not copy results into $OUT"
rel="${best_main#"$best"/}"
page="$OUT/$rel"
size="$(du -sk "$OUT/${rel%%/*}" 2>/dev/null | cut -f1)"

echo "Saved:  $page"
echo "        $best_files files, about ${size:-?} KB (log: $OUT/wget.log)"

chars="$(visible_chars "$page")"
if [ "${chars:-0}" -lt 100 ]; then
  log "WARNING: the saved page has almost no visible text ($chars characters). It is probably built by"
  log "         JavaScript after loading, which wget cannot run. Use savepage.py for this page."
fi

if [ "$success" -eq 1 ] && [ "$best_rc" -eq 0 ]; then
  exit 0
elif [ "$success" -eq 1 ]; then
  log "NOTE: saved, but some referenced files returned HTTP errors (see $OUT/wget.log)"
  exit 3
else
  log "NOTE: only a partial copy could be saved after $total attempt(s) (wget exit $best_rc)"
  exit 3
fi
