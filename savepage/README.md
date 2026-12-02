# savepage: save complete web pages, reliably

| Script | Use it for | Needs |
|---|---|---|
| `savepage.py` | Any page: JavaScript-built sites, lazy-loaded images, pages behind a login | Python 3.9+, Playwright (Chromium) |
| `mirror_static.sh` | Quick, lightweight copies of static / server-rendered pages | bash, `wget` |

## Install

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium                           # Linux servers: playwright install --with-deps chromium
```

## Use

```bash
python savepage.py https://example.com/article
python savepage.py -f urls.txt -o archive -j 3 --resume      # batch: 3 at a time, skip finished URLs
python savepage.py --formats mhtml,png https://example.com   # only some outputs
./mirror_static.sh https://example.com/page my_copy          # no-browser fallback
```

Pages behind a login (once, on a machine with a screen):

```bash
python savepage.py --login-save session.json https://example.com/login
python savepage.py --storage-state session.json https://example.com/account
```

`--cookies FILE` also works (JSON export from a browser extension, or Netscape `cookies.txt`).
Treat `session.json` like a password. `python savepage.py --help` lists every option.

## What you get

One folder per URL, `saved_pages/<host>_<path>__<hash>/`:

| File | What it is |
|---|---|
| `page.mhtml` | Single-file archive made by Chromium itself. The most faithful copy: includes iframes and shadow DOM. Opens in Chrome/Edge. |
| `mirror/index.html` | Offline copy that opens in **any** browser: rendered page plus every CSS/image/font in `mirror/assets/`. A static snapshot (scripts removed). |
| `rendered.html` | The DOM after JavaScript ran. Links stay online. |
| `raw.html` | The HTML exactly as the server sent it. |
| `screenshot.png`, `page.pdf` | Full-page screenshot (very tall pages are tiled and stitched) and a PDF. |
| `report.json` | Status, attempts, warnings, failed requests, file sizes and SHA-256 checksums. |

A URL that is not a web page (PDF, image, JSON...) is saved as-is as `download.*`.

## How it copes with failure

| Problem | What happens |
|---|---|
| Timeouts, resets, DNS blips | Up to 4 attempts, each in a fresh browser context, exponential backoff with jitter, patience growing 50% per retry |
| HTTP 429 / 5xx | Retried, honouring `Retry-After` |
| `ERR_HTTP2_*` / QUIC errors | Next attempt uses a browser with HTTP/2 and QUIC disabled |
| Page never finishes loading (polling, trackers) | Every wait is capped; whatever has loaded is saved |
| Content built by JavaScript | Rendered in real Chromium; waits for network idle and for the DOM to stop changing |
| Lazy-loaded images and sections | Scrolls the whole page (including inner scroll containers) and forces `loading="lazy"` images to load |
| Blank render from a flaky load | Detected and retried |
| "Just a moment..." interstitials | Waited out (they usually clear by themselves) |
| Browser crash or hang | Browser relaunched; each attempt has a hard time limit |
| One output failing (say, the PDF) | The others are still saved; later attempts redo only what is missing |
| Half-written or corrupt files | Written atomically, then validated (PDF ends with `%%EOF`, PNG is a valid image of the full page height, MHTML has valid MIME headers...) |
| Re-running after a failure | A good earlier copy is never replaced by a worse one |

## What no script can guarantee

"Any page, without fault" is not achievable for every site, so `savepage.py` aims to be *honest* instead:
whatever it could not do ends up in the terminal summary and in `report.json`.

- **Bot protection and CAPTCHAs** are detected and reported, not bypassed. Try `--headful`, a logged-in
  `--storage-state`, or a different network.
- **Endless feeds** are cut off after `--scroll-seconds` (default 30) and flagged in the report.
- **Video and audio streams** are not downloaded (they stay linked). Canvas/WebGL content appears only in the
  screenshot and PDF.
- In `mirror/` and `rendered.html`, **iframes** remain links to the live page (`page.mhtml`, the screenshot and the PDF do
  include them). Closed shadow roots can't be read from outside the page (the screenshot and PDF still show them).
- Please respect each site's terms, robots.txt and copyright. `--delay SECONDS` keeps batch runs polite.

## Exit status

`0` everything saved, `1` at least one URL failed, `2` some outputs are missing (a `*.partial` folder holds what was
saved, and `report.json` says why). `mirror_static.sh`: `0` complete, `1` failed, `2` usage error, `3` saved but some
referenced files could not be fetched. It also warns when the page looks JavaScript-built, which `wget` cannot render.
