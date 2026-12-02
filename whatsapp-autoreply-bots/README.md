# WhatsApp auto-reply bots

Two ways to answer WhatsApp messages automatically. Pick one.

| | `whatsapp_cloud_bot.py` (Python) | `whatsapp_web_bot.js` (Node) |
|---|---|---|
| Account | A number registered with Meta's WhatsApp Business Cloud API | Your existing WhatsApp account, linked like WhatsApp Web |
| Allowed by WhatsApp? | Yes, it is the official API | No. Unofficial; the number can be restricted or banned |
| Needs | Meta developer app + public HTTPS URL | Node 18+ and a machine that stays on |
| Cost | Meta bills replies per message (see "Costs and rules") | Free |
| Use it for | Businesses, support, anything you depend on | Experiments on a spare number |

Both bots: keyword rules, an away/fallback message, loop and flood guards.
The Cloud API bot also has opening hours, signature verification, de-duplication,
a daily reply cap, and optional AI replies from Claude.

---

## A. Cloud API bot (recommended)

### 1. Meta setup (once)
1. Create an app at <https://developers.facebook.com> and add the **WhatsApp** product.
2. WhatsApp > **API Setup**: copy the **Phone number ID**, generate an access token, and add
   your own number as a recipient of the test number. (The 24-hour temporary token is fine for
   testing. For production create a **System User** token in Business Settings with the
   `whatsapp_business_messaging` permission, so it doesn't expire.)
3. App settings > **Basic**: copy the **App secret**.

### 2. Configure
Create a `.env` file next to the script:

```
WHATSAPP_ACCESS_TOKEN=...
WHATSAPP_PHONE_NUMBER_ID=...
WHATSAPP_APP_SECRET=...
WHATSAPP_VERIFY_TOKEN=any-random-string-you-invent
BUSINESS_TZ=Europe/Berlin          # optional, IANA name; default UTC
# ANTHROPIC_API_KEY=...            # optional: AI replies, see below
```

Then edit section 2 of `whatsapp_cloud_bot.py`: business name, opening hours, `RULES`, and
`KNOWLEDGE_BASE`.

### 3. Run and connect
```bash
pip install -r requirements.txt
python whatsapp_cloud_bot.py          # listens on :8000
ngrok http 8000                       # or: cloudflared tunnel --url http://localhost:8000
```
In the Meta dashboard open WhatsApp > **Configuration**, set the callback URL to
`https://<your-tunnel-host>/webhook` and the verify token to your `WHATSAPP_VERIFY_TOKEN`,
click **Verify and save**, then subscribe to the **messages** webhook field.

Send a message from the number you added as a recipient. (The dashboard's "Test" button sends
sample IDs, which the bot deliberately ignores.)

### 4. Production
```bash
gunicorn -w 1 --threads 4 -b 0.0.0.0:8000 whatsapp_cloud_bot:app   # behind nginx/Caddy with HTTPS
```
Keep `-w 1`: de-duplication, rate limits and AI chat history live in memory. If you need several
workers, move that state to Redis. Keep secrets out of git.

### Optional: AI replies
Set `ANTHROPIC_API_KEY` (and `pip install anthropic`). Messages that no keyword rule matches go
to Claude, which answers only from `KNOWLEDGE_BASE` and points people to `CONTACT_INFO` when it
doesn't know. The model defaults to `claude-haiku-5-5` (cheap and fast); override it with
`ANTHROPIC_MODEL`. API docs: <https://docs.claude.com/en/api/overview>.
If a call fails, the bot falls back to the generic message. Customers' messages are sent to
Anthropic's API when this is on, so mention it in your privacy notice.

### Costs and rules (as of December 2026, check for changes)
- **Replies are billed.** Meta resumed charging per message for free-form "service" replies sent
  inside the 24-hour window on 1 October 2026
  ([Meta](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing/ai-providers)).
  Rollout coverage mentions a monthly free allowance (1,000 service messages per number in India)
  and per-country rates ([Business Standard](https://www.business-standard.com/world-news/whatsapp-business-pricing-changes-from-today-what-indian-firms-should-know-126100100165_1.html)).
  Check [Meta's pricing page](https://developers.facebook.com/documentation/business-messaging/whatsapp/pricing)
  for your country, and add a payment method to your WhatsApp Business account. `MAX_REPLIES_PER_DAY`
  (default 500) is a cost guardrail.
- **No general-purpose AI assistants.** Since 15 January 2026 the
  [Business Solution Terms](https://www.whatsapp.com/legal/business-solution-terms/) bar AI providers
  from offering general-purpose assistants over the Business API, except in markets where Meta is
  legally required to allow it. AI used inside your own customer support is fine; the system prompt
  keeps the bot on-topic for your business, so keep it that way.
- **24-hour window.** Free-form replies are only allowed within 24 hours of the customer's last
  message. The bot answers immediately, so this never bites. Messaging someone first needs an
  approved template, which this bot doesn't do.

---

## B. WhatsApp Web bot (personal account, unofficial)

WhatsApp's terms don't allow bots or unofficial clients, and the library's own README says it
can't be considered safe from blocks. Use a spare number, leave `allowList` filled in, and keep
volumes small.

```bash
npm install whatsapp-web.js qrcode-terminal
node whatsapp_web_bot.js
```
Scan the QR code (WhatsApp > Settings > Linked devices). The session is saved in `.wwebjs_auth/`.
Edit `CONFIG` and `RULES` at the top of the file. Digits only in `allowList`/`blockList`, with
country code.

Troubleshooting: this library works by driving WhatsApp Web's internals, so a WhatsApp Web update
can break it. If the bot never prints "ready" or sending errors out, run
`npm install whatsapp-web.js@latest` and check the project's GitHub issues
(<https://github.com/wwebjs/whatsapp-web.js>). On Linux servers you may also need Chrome's system
libraries (libnss3 and friends).
