from flask import Flask, request, jsonify, session, redirect, make_response
from flask_cors import CORS
import requests
import os
import json
import re
import time
import traceback
import secrets
import hmac
import hashlib
import base64
import html as html_lib
from urllib.parse import quote

app = Flask(__name__)
CORS(app)
app.secret_key = os.environ.get("SECRET_KEY", "")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    # Secure by default in production; set COOKIE_SECURE=0 only for local http tests.
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
)

# Reuse the TCP/TLS connection across calls. A fresh handshake on every
# request is slow enough to time out on a cold serverless start.
http_session = requests.Session()

# Transient Gemini conditions that are worth retrying
RETRYABLE_CODES = {429, 500, 502, 503, 504}

def friendly_error(status_code, detail):
    """Turn a Gemini API error into a short message a user can act on."""
    lowered = (detail or "").lower()
    if status_code in (503, 502, 504) or 'high demand' in lowered or 'unavailable' in lowered:
        return "The AI model is busy right now. Please try again in a moment."
    if status_code == 429 or 'quota' in lowered or 'rate' in lowered:
        return "Too many requests right now. Please wait a few seconds and retry."
    if status_code in (401, 403):
        return "The server's AI key was rejected. Check the GEMINI_API_KEY configuration."
    if status_code == 400:
        return "The AI model rejected the request payload."
    return "The AI model could not complete the request. Please try again."

@app.route('/', methods=['GET'])
def health():
    return jsonify({"status": "alive", "message": "Tab Wrapper Backend is running"}), 200

@app.route('/api/organize', methods=['POST', 'GET'])
def organize_tabs():
    if request.method == 'GET':
        return jsonify({"message": "Use POST to send tabs"}), 200

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return jsonify({"error": "No API key set on server"}), 500

    try:
        data = request.json
        if not data:
            return jsonify({"error": "No JSON payload provided"}), 400
            
        tabs = data.get('tabs', [])

        if not tabs:
            return jsonify({"error": "No tabs provided in request"}), 400

        # Let the model choose the number of groups, their names, and their
        # colours. Nothing about the output shape is prescribed.
        tabs_data = "\n".join([f"{i+1}. \"{t.get('title', 'Untitled')}\" - {t.get('url', '')}" for i, t in enumerate(tabs)])

        prompt = f"""You are organizing a user's browser tabs.

Decide the grouping entirely from the tab content below: how many groups exist,
which tabs belong to each, what each group is called, and what colour suits it.
There is no target group count and no target size per group. Let the material
decide.

Rules:
- Every tab ID from 1 to {len(tabs)} must appear in exactly one group.
- Group names should describe the shared subject, not the tab count.
- Colours must be valid Chrome tab group colours.

Respond with ONLY a JSON array, no prose and no code fences:
[{{"groupName":"...","color":"...","tabIds":[1,2,3]}}]

Tabs:
{tabs_data}"""

        # Use model ID from environment variable or fallback to requested model
        model_id = os.environ.get("GEMINI_MODEL_ID")
        if not model_id:
            return jsonify({"error": "AI model is not configured on the server"}), 500
        gemini_url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}"
        
        # Logging for Vercel monitoring to confirm which model is being used
        print(f"Backend: Attempting to use model: {model_id}")
        
        headers = {
            'Content-Type': 'application/json'
        }
        payload = {
            "contents": [{"parts": [{"text": prompt}]}]
        }

        # Gemini returns 503/429 under load. Retry briefly before giving up.
        gemini_res = None
        for attempt in range(3):
            try:
                gemini_res = http_session.post(gemini_url, json=payload, headers=headers, timeout=25)
            except requests.exceptions.RequestException as req_err:
                print(f"Backend: request attempt {attempt + 1} failed: {req_err}")
                if attempt == 2:
                    return jsonify({"error": "Could not reach the AI service. Check your connection and try again."}), 503
                time.sleep(1.5 * (attempt + 1))
                continue

            if gemini_res.status_code not in RETRYABLE_CODES:
                break

            print(f"Backend: Gemini returned {gemini_res.status_code} on attempt {attempt + 1}")
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))

        if gemini_res is None or gemini_res.status_code != 200:
            status = gemini_res.status_code if gemini_res is not None else None
            detail = gemini_res.text if gemini_res is not None else "no response"
            print(f"Gemini API Error: Status {status}, Response: {detail}")
            # Return a human-readable message; the raw API JSON stays in logs.
            return jsonify({"error": friendly_error(status, detail)}), 503
            
        result = gemini_res.json()

        # A blocked or empty generation has no candidates; fail clearly instead
        # of raising a KeyError further down.
        candidates = result.get('candidates') or []
        if not candidates or 'content' not in candidates[0]:
            reason = (result.get('promptFeedback') or {}).get('blockReason', 'no candidates returned')
            print(f"Backend: Gemini returned no usable content: {reason}")
            return jsonify({"error": "The AI did not return any grouping. Please try again."}), 503

        text = candidates[0]['content']['parts'][0]['text']

        # Extract JSON
        clean_text = text.replace('```json', '').replace('```', '').strip()
        match = re.search(r'\[[\s\S]*\]', clean_text)
        if match:
            clean_text = match.group(0)

        parsed_groups = json.loads(clean_text)
        return jsonify({"success": True, "groups": parsed_groups})

    except Exception as e:
        # Log the full trace for Vercel; return something readable to the client.
        print(f"Backend: unhandled error: {traceback.format_exc()}")
        return jsonify({"success": False, "error": "Something went wrong organizing your tabs. Please try again."}), 500

# ---------------------------------------------------------------------------
# Tip campaigns (owner-triggered support page)
#
# Flow: owner opens /admin, logs in with ADMIN_PASSWORD + Google
# Authenticator (TOTP), presses Activate. The campaign is written to
# Vercel KV (Upstash). Extensions poll GET /api/tip-campaign every
# 5 minutes; a new campaignId opens /tip once per install. Extensions
# that were offline at trigger time wait out a 5-minute cooldown
# locally before opening - that logic lives in background.js, not here.
# ---------------------------------------------------------------------------

# BMC cup logo is embedded directly in TIP_HTML below (data URI), so the
# page has no sibling-file dependency on serverless bundles.

CAMPAIGN_KEY = "tw:tip-campaign"
_memory_campaign = {}  # Local-dev fallback only; production must set KV env vars.
BMC_PAGE_URL = "https://buymeacoffee.com/kathari_hima_kishore"
PORTFOLIO_URL = "https://www.kathari-hima-kishore.tech/"


def _kv_configured():
    return bool(os.environ.get("KV_REST_API_URL") and os.environ.get("KV_REST_API_TOKEN"))


def _kv_get():
    if not _kv_configured():
        return dict(_memory_campaign)
    base = os.environ["KV_REST_API_URL"].rstrip("/")
    res = http_session.get(
        f"{base}/get/{CAMPAIGN_KEY}",
        headers={"Authorization": f"Bearer {os.environ['KV_REST_API_TOKEN']}"},
        timeout=10,
    )
    res.raise_for_status()
    raw = (res.json() or {}).get("result")
    return json.loads(raw) if raw else {}


def _kv_set(value):
    global _memory_campaign
    payload = json.dumps(value)
    if not _kv_configured():
        _memory_campaign = dict(value)
        return
    base = os.environ["KV_REST_API_URL"].rstrip("/")
    res = http_session.get(
        f"{base}/set/{CAMPAIGN_KEY}/{quote(payload, safe='')}",
        headers={"Authorization": f"Bearer {os.environ['KV_REST_API_TOKEN']}"},
        timeout=10,
    )
    res.raise_for_status()


def _current_campaign():
    try:
        data = _kv_get()
    except Exception:
        print(f"Backend: campaign store read failed: {traceback.format_exc()}")
        data = {}
    return {
        "active": bool(data.get("active")),
        "campaignId": data.get("campaignId"),
        "message": data.get("message", "") or "",
        "createdAt": data.get("createdAt"),
        "updatedAt": data.get("updatedAt"),
    }


def _admin_idle_seconds():
    try:
        return max(1, int(os.environ.get("ADMIN_SESSION_IDLE_SECONDS", "1800")))
    except ValueError:
        return 1800


def _is_admin():
    if not session.get("admin"):
        return False
    now = int(time.time())
    last_seen = int(session.get("admin_last_seen") or session.get("admin_login_at") or 0)
    if not last_seen or now - last_seen > _admin_idle_seconds():
        session.clear()
        return False
    session["admin_last_seen"] = now
    return True


def _check_totp(code):
    secret = os.environ.get("TOTP_SECRET", "").strip()
    if not secret or not code:
        return False
    try:
        import pyotp
        return pyotp.TOTP(secret).verify(code.strip(), valid_window=1)
    except Exception:
        return False


@app.route('/api/tip-campaign', methods=['GET'])
def tip_campaign_status():
    # Extension heartbeat: a poll with an install id counts as daily-active
    # (deduped per install per day server-side; location from geo headers).
    _iid = request.headers.get("X-Install-Id", "")
    if _valid_install_id(_iid):
        try:
            _record_active(_iid, _geo()[0], _ext_version())
        except Exception:
            pass
    campaign = _current_campaign()
    campaign["muted"] = False
    tip_token = None
    if _valid_install_id(_iid):
        rec = _mute_lookup(_iid)
        if rec:
            campaign["muted"] = True
            campaign["mutedUntil"] = int(rec["until"])
        tip_token = _mint_tip_token(_iid)
    campaign["tipUrl"] = ("/tip?t=" + tip_token) if tip_token else "/tip"
    resp = jsonify(campaign)
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


TIP_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Keep the tabs tidy — Tab Wrapper</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;700&family=Space+Grotesk:wght@700&display=swap" rel="stylesheet" />
<style>
  * { box-sizing:border-box; } html,body { margin:0; min-height:100%; }
  body { background:#f3ead9; color:#3b2314; font-family:'DM Sans',-apple-system,sans-serif;
    display:grid; place-items:center; min-height:100vh; padding:44px 20px 96px; position:relative; overflow:hidden; }
  .beans { position:fixed; inset:0; pointer-events:none; overflow:hidden; }
  .beans i { position:absolute; bottom:-30px; width:14px; height:14px; border-radius:50% 50% 50% 0; transform:rotate(45deg);
    background:#c98950; opacity:.22; animation:rise linear infinite; }
  .beans i:nth-child(1){ left:8%; animation-duration:16s; }
  .beans i:nth-child(2){ left:28%; animation-duration:20s; animation-delay:3s; width:10px; height:10px; }
  .beans i:nth-child(3){ left:55%; animation-duration:18s; animation-delay:6s; }
  .beans i:nth-child(4){ left:78%; animation-duration:22s; animation-delay:2s; width:11px; height:11px; }
  .beans i:nth-child(5){ left:92%; animation-duration:15s; animation-delay:5s; }
  @keyframes rise { to { transform: rotate(45deg) translateY(-110vh); opacity:0; } }
  .book { width:min(620px,100%); display:grid; grid-template-columns:64px 1fr; border:3px solid #3b2314; background:#fffdf7;
    border-radius:14px; box-shadow:12px 12px 0 #3b2314; overflow:hidden; position:relative; z-index:1; }
  .spine { writing-mode:vertical-rl; transform:rotate(180deg); background:#3b2314; color:#ffe9d2;
    display:flex; align-items:center; justify-content:center; font-family:'Space Grotesk','DM Sans',sans-serif;
    font-weight:700; letter-spacing:5px; font-size:14px; padding:14px 0; }
  .page { padding:38px 32px 30px; text-align:center; }
  .cup-wrap { position:relative; display:inline-block; margin-bottom:22px; }
  .cup { display:grid; place-items:center; width:104px; height:104px; background:#ffdd00; border:3px solid #3b2314; border-radius:50%;
    box-shadow:6px 6px 0 #3b2314; animation:float 4s ease-in-out infinite; }
  .cup img { width:58px; height:58px; }
  @keyframes float { 0%,100% { transform:translateY(0); } 50% { transform:translateY(-5px); } }
  .steam { position:absolute; top:-26px; width:12px; height:40px; border-right:3px solid rgba(180,113,59,.5);
    border-radius:50%; animation:steam 2.6s ease-in-out infinite; }
  .steam.s1{ left:30px; } .steam.s2{ left:48px; animation-delay:.9s; } .steam.s3{ left:66px; animation-delay:1.7s; }
  @keyframes steam { 0%,100%{ transform:translateY(0) rotate(-4deg); opacity:.3; } 50%{ transform:translateY(-9px) rotate(5deg); opacity:.9; } }
  h1 { font-family:'Space Grotesk','DM Sans',sans-serif; font-size:clamp(32px,6vw,48px); line-height:1.04; margin:0 0 16px; position:relative; display:inline-block; }
  h1::after { content:''; position:absolute; left:0; right:0; bottom:-6px; height:3px; background:#b4713b;
    transform:scaleX(0); transform-origin:left; animation:draw .8s cubic-bezier(.23,1,.32,1) .4s forwards; }
  @keyframes draw { to { transform:scaleX(1); } }
  .one { margin:6px 0 24px; font-size:17px; color:#7a5a3d; font-weight:600; min-height:1.5em; }
  #lens { display:inline-block; will-change:filter,transform,opacity; }
  #lens.run { animation:lensin .95s cubic-bezier(.23,1,.32,1) both; }
  @keyframes lensin { 0%{ filter:blur(18px); transform:scale(1.12); opacity:0; letter-spacing:.08em; }
    55%{ filter:blur(4px); opacity:1; } 100%{ filter:blur(0); transform:scale(1); opacity:1; letter-spacing:0; } }
  .campaign { margin:0 auto 14px; max-width:38ch; color:#b4713b; font-weight:700; font-size:15px; }
  .campaign:empty { display:none; }
  .bmc img { display:block; margin:0 auto; height:60px !important; width:217px !important; max-width:100%;
    filter:drop-shadow(4px 4px 0 rgba(59,35,20,.9)); transition:transform .15s ease; }
  .bmc:hover img { transform:translateY(-2px); }
  .mute-fix { position:fixed; left:18px; bottom:18px; z-index:5; max-width:300px;
    display:flex; align-items:center; gap:10px; padding:9px 14px; background:rgba(255,255,255,.8);
    border:2.5px solid #3b2314; border-radius:999px; box-shadow:4px 4px 0 #3b2314; font-size:12.5px; color:#5a4028; backdrop-filter:blur(6px); }
  .mute-fix input { width:18px; height:18px; accent-color:#4169e1; cursor:pointer; flex:none; }
  .mute-fix label { cursor:pointer; line-height:1.35; }
  .mute-fix .note { display:block; font-size:11px; color:#8a5a24; margin-top:2px; }
  .creator-fix { position:fixed; left:50%; bottom:20px; transform:translateX(-50%); z-index:5;
    display:inline-flex; align-items:center; gap:6px; padding:9px 18px; background:rgba(255,255,255,.85);
    border:2.5px solid #3b2314; border-radius:999px; box-shadow:4px 4px 0 #3b2314; font-size:13px; font-weight:700; color:#3b2314;
    text-decoration:none; backdrop-filter:blur(6px); transition:transform .15s ease; }
  .creator-fix:hover { transform:translateX(-50%) translateY(-2px); }
  .creator-fix span { color:#7a5a3d; font-weight:400; }
  .creator-fix:focus-visible { outline:3px solid #b4713b; outline-offset:3px; }
  @media (max-width:520px){ .book { grid-template-columns:1fr; } .spine { writing-mode:horizontal-tb; transform:none; padding:10px; letter-spacing:6px; } }
  @media (max-width:560px){ .mute-fix { left:50%; transform:translateX(-50%); bottom:74px; max-width:calc(100% - 40px); } .creator-fix { bottom:20px; } }
  @media (prefers-reduced-motion: reduce){ .beans i, .steam, .cup, #lens { animation:none !important; } h1::after { transform:scaleX(1); } }
</style></head><body>
  <div class="beans" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div>
  <main class="book">
    <aside class="spine">TAB WRAPPER SUPPORT</aside>
    <section class="page">
      <div class="cup-wrap">
        <span class="steam s1"></span><span class="steam s2"></span><span class="steam s3"></span>
        <div class="cup"><img src="data:image/png;base64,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" alt="" /></div>
      </div>
      <h1>Keep the tabs tidy.</h1>
      <p class="one"><span id="lens" class="run">A tip keeps Tab Wrapper free.</span></p>
      <p class="campaign" id="campaignMessage">__CAMPAIGN_MESSAGE__</p>
      <div class="bmc">
        <script type="text/javascript" src="https://cdnjs.buymeacoffee.com/1.0.0/button.prod.min.js" data-name="bmc-button" data-slug="Kathari_Hima_Kishore" data-color="#FFDD00" data-emoji="☕" data-font="Cookie" data-text="Buy me a coffee" data-outline-color="#000000" data-font-color="#000000" data-coffee-color="#ffffff"></script>
        <noscript><a href="https://www.buymeacoffee.com/Kathari_Hima_Kishore" target="_blank" rel="noopener"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me a Coffee" /></a></noscript>
      </div>
    </section>
  </main>

  <div class="mute-fix" id="muteFix">
    <input type="checkbox" id="muteCheck" />
    <label for="muteCheck">Mute for 30 days<span class="note" id="muteNote"></span></label>
  </div>
  <a class="creator-fix" href="https://www.kathari-hima-kishore.tech/" target="_blank" rel="noopener"><span>by</span> Kathari Hima Kishore</a>
  <script defer src="/_vercel/insights/script.js"></script>
  <script>
    (function () {
      var lines = ["A tip keeps Tab Wrapper free.", "Your support fuels more builds.", "Small tips, more projects.", "Tips keep the updates coming.", "Support helps me build more."];
      var el = document.getElementById('lens');
      if (el && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        var i = 0;
        setInterval(function () {
          i = (i + 1) % lines.length;
          el.textContent = lines[i];
          el.classList.remove('run'); void el.offsetWidth; el.classList.add('run');
        }, 3400);
      }
    })();
    (function () {
      var TOKEN = __TOKEN__;
      var STATE = __MUTE_STATE__;
      var fix = document.getElementById('muteFix');
      var check = document.getElementById('muteCheck');
      var note = document.getElementById('muteNote');
      if (!STATE || !STATE.hasUid || STATE.muted) {
        fix.style.display = 'none';
        if (STATE && STATE.muted) note.textContent = 'Muted until ' + new Date(STATE.until * 1000).toLocaleDateString() + '.';
        return;
      }
      check.addEventListener('change', function () {
        if (!check.checked) return;
        fetch('/api/mute', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ t: TOKEN }) })
          .then(function (r) { return r.json(); })
          .then(function (j) {
            if (j.muted) { fix.style.display = 'none'; note.textContent = 'Muted until ' + new Date(j.until * 1000).toLocaleDateString() + '.'; }
            else note.textContent = 'Could not mute — try again.';
          })
          .catch(function () { note.textContent = 'Could not mute — try again.'; });
      });
    })();
  </script>
</body></html>"""




_bm = re.search(r'data:image/png;base64,([A-Za-z0-9+/=]+)"', TIP_HTML)
BMC_LOGO_B64 = _bm.group(1) if _bm else ""


@app.route('/tip', methods=['GET'])
def tip_page():
    campaign = _current_campaign()
    message = campaign["message"] if campaign["active"] else ""
    token = request.args.get("t", "")
    uid = _verify_tip_token(token) if token else None
    # The raw ?uid= param is deliberately ignored: it can be forged.
    mute = None
    if uid:
        mute = _mute_lookup(uid)
    state = {"muted": False, "hasUid": bool(uid)}
    if mute:
        state = {"muted": True, "until": int(mute["until"]), "hasUid": True}
    page = TIP_HTML
    page = page.replace("__CAMPAIGN_MESSAGE__", html_lib.escape(message))
    page = page.replace("__UID__", json.dumps(uid or ""))
    page = page.replace("__TOKEN__", json.dumps(token or ""))
    page = page.replace("__MUTE_STATE__", json.dumps(state))
    resp = make_response(page, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Owner sign in — Tab Wrapper</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px;
    background:linear-gradient(180deg,#fff1de,#ffe9d2); color:#3b2314;
    font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }
  form { width:min(360px,100%); background:#fff; border:4px solid #3b2314; border-radius:18px;
    box-shadow:8px 8px 0 #3b2314; padding:28px 24px; }
  h1 { margin:0 0 18px; font-size:22px; }
  label { display:block; font-size:12px; font-weight:700; letter-spacing:.6px; text-transform:uppercase; margin:14px 0 6px; }
  input { width:100%; padding:11px 12px; border:3px solid #3b2314; border-radius:10px; font:inherit; font-size:16px; }
  button { width:100%; margin-top:20px; padding:12px; background:#ffdd00; color:#000; border:3px solid #3b2314;
    border-radius:10px; font:inherit; font-weight:700; cursor:pointer; box-shadow:4px 4px 0 #3b2314; }
  button:active { transform:translate(4px,4px); box-shadow:none; }
  .err { color:#b3261e; font-weight:700; font-size:13px; margin:0 0 6px; }
</style></head><body>
<form method="post" action="/admin/login">
  <h1>Owner sign in</h1>
  __ERROR__
  <label for="pw">Password</label>
  <input id="pw" name="password" type="password" autocomplete="current-password" required />
  <label for="otp">Authenticator code</label>
  <input id="otp" name="otp" type="text" inputmode="numeric" maxlength="6" autocomplete="one-time-code" required />
  <button type="submit">Unlock</button>
</form>
</body></html>"""

ADMIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Tab Wrapper — Owner</title>
<style>
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:grid; place-items:center; padding:24px;
    background:linear-gradient(180deg,#fff1de,#ffe9d2); color:#3b2314;
    font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }
  .card { width:min(420px,100%); background:#fff; border:4px solid #3b2314; border-radius:18px;
    box-shadow:8px 8px 0 #3b2314; padding:30px 26px; text-align:center; }
  h1 { margin:0 0 22px; font-size:24px; }
  .btn { display:block; width:100%; padding:14px 18px; margin-bottom:12px; border:3px solid #3b2314; border-radius:12px;
    font:inherit; font-size:16px; font-weight:700; cursor:pointer; box-shadow:4px 4px 0 #3b2314;
    text-decoration:none; color:#3b2314; background:#fff; }
  .btn:active { transform:translate(4px,4px); box-shadow:none; }
  #activate { background:#ffdd00; color:#000; }
  #result { min-height:18px; margin:6px 0 0; font-size:13px; color:#7a5a3d; }
</style></head><body>
<main class="card">
  <h1>Tab Wrapper</h1>
  <button class="btn" id="activate" type="button">Activate</button>
  <a class="btn" href="/admin/analytics">Open Analytics</a>
  <p id="result"></p>
</main>
<script>
  document.getElementById('activate').onclick = function () {
    var result = document.getElementById('result');
    fetch('/api/admin/campaign', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'activate', message: '' }) })
      .then(function (r) {
        if (r.status === 401) { location.href = '/admin'; return null; }
        return r.json();
      })
      .then(function (j) {
        if (j) result.textContent = j.active ? 'Activated — extensions opening the tip page on their next check.' : (j.error || 'Failed');
      })
      .catch(function () { result.textContent = 'Request failed — check connection.'; });
  };
</script>
</body></html>"""


def _login_page(error=""):
    err = f'<p class="err">{html_lib.escape(error)}</p>' if error else ""
    resp = make_response(LOGIN_HTML.replace("__ERROR__", err), 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route('/admin', methods=['GET'])
def admin_page():
    if not _is_admin():
        return _login_page()
    resp = make_response(ADMIN_HTML, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.route('/admin/login', methods=['POST'])
def admin_login():
    if not app.secret_key or not os.environ.get("ADMIN_PASSWORD") or not os.environ.get("TOTP_SECRET"):
        return _login_page("Admin login is not configured on the server."), 503
    password = request.form.get("password", "")
    otp = request.form.get("otp", "")
    ok_pw = secrets.compare_digest(password, os.environ.get("ADMIN_PASSWORD", ""))
    if ok_pw and _check_totp(otp):
        session.clear()
        session["admin"] = True
        session["admin_login_at"] = int(time.time())
        session["admin_last_seen"] = int(time.time())
        return redirect("/admin")
    return _login_page("Incorrect password or code."), 401


@app.route('/admin/logout', methods=['POST'])
def admin_logout():
    session.clear()
    return jsonify({"success": True}), 200


@app.route('/api/admin/campaign', methods=['GET', 'POST'])
def admin_campaign():
    if not _is_admin():
        return jsonify({"error": "Not signed in"}), 401
    if request.method == 'GET':
        return jsonify(_current_campaign()), 200

    data = request.get_json(silent=True) or {}
    action = str(data.get("action", "")).lower()
    now = int(time.time())
    current = _current_campaign()
    if action == "activate":
        message = str(data.get("message", "") or "")[:220]
        campaign = {
            "active": True,
            "campaignId": f"{now}-{secrets.token_hex(3)}",
            "message": message,
            "createdAt": now,
            "updatedAt": now,
        }
    elif action == "deactivate":
        campaign = dict(current)
        campaign["active"] = False
        campaign["updatedAt"] = now
    else:
        return jsonify({"error": "action must be activate or deactivate"}), 400

    try:
        _kv_set(campaign)
    except Exception:
        print(f"Backend: campaign store write failed: {traceback.format_exc()}")
        return jsonify({"error": "Could not save campaign. Check KV configuration."}), 503
    return jsonify(campaign), 200


# ---------------------------------------------------------------------------
# First-party analytics
#
# Vercel Web Analytics (script on /tip) covers web pageviews only. Extension
# installs/users cannot be measured that way from a chrome-extension://
# origin, so the extension reports events here and we aggregate them in KV:
# unique installs (deduped by a random install id stored only on the
# user's device), daily actives (deduped per day), and event counts.
# Location comes from Vercel's geo headers; no IP addresses are stored.
# ---------------------------------------------------------------------------

_mem_kv = {}
_mem_hashes = {}


_mem_flat = {}


def _kv_cmd(*parts):
    if not _kv_configured():
        op = parts[0]
        key = parts[1]
        if op == "get":
            return _mem_flat.get(key)
        if op == "set":
            value = parts[2]
            flags = parts[3:]
            if "NX" in flags and key in _mem_flat:
                return None
            _mem_flat[key] = value
            return "OK"
        if op == "hincrby":
            field = parts[2]
            amount = int(parts[3]) if len(parts) > 3 else 1
            h = _mem_hashes.setdefault(key, {})
            h[field] = int(h.get(field, 0)) + amount
            return h[field]
        if op == "hgetall":
            return dict(_mem_hashes.get(key, {}))
        return None
    base = os.environ["KV_REST_API_URL"].rstrip("/")
    path = "/".join(quote(str(p), safe="") for p in parts)
    res = http_session.get(
        f"{base}/{path}",
        headers={"Authorization": f"Bearer {os.environ['KV_REST_API_TOKEN']}"},
        timeout=10,
    )
    res.raise_for_status()
    return (res.json() or {}).get("result")


def _kv_set_nx(key, value, ttl=None):
    if not _kv_configured():
        if key in _mem_kv:
            return False
        _mem_kv[key] = value
        return True
    parts = ["set", key, value, "NX"]
    if ttl:
        parts += ["EX", ttl]
    return _kv_cmd(*parts) == "OK"


def _kv_hincr(key, field, amount=1):
    if not _kv_configured():
        h = _mem_hashes.setdefault(key, {})
        h[field] = int(h.get(field, 0)) + amount
        return h[field]
    return int(_kv_cmd("hincrby", key, field, amount))


def _kv_hgetall(key):
    if not _kv_configured():
        return dict(_mem_hashes.get(key, {}))
    result = _kv_cmd("hgetall", key) or {}
    if isinstance(result, list):
        return {result[i]: result[i + 1] for i in range(0, len(result) - 1, 2)}
    return result


def _client_ip():
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or ""


def _is_private_ip(ip):
    return (
        ip.startswith("10.")
        or ip.startswith("192.168.")
        or ip.startswith("127.")
        or (ip.startswith("172.") and ip.split(".")[1:2] and 16 <= int(ip.split(".")[1]) <= 31)
        or ip in ("", "::1")
    )


_mem_geo_cache = {}


def _geo():
    """Country/region/city for this request.

    Primary: ip-api.com lookup of the client IP (server-side only; the IP
    itself is never stored — KV cache keys are a hash of it, values hold
    only country/region/city). Fallback: Vercel geo headers.
    """
    ip = _client_ip()
    if ip and not _is_private_ip(ip):
        import hashlib
        cache_key = "geo:" + hashlib.sha256(ip.encode()).hexdigest()[:16]
        cached = _mem_geo_cache.get(cache_key)
        if cached is None and _kv_configured():
            try:
                raw = _kv_cmd("get", cache_key)
                cached = json.loads(raw) if raw else None
            except Exception:
                cached = None
        if cached:
            return cached[0], cached[1], cached[2]
        try:
            res = http_session.get(
                f"http://ip-api.com/json/{ip}?fields=status,countryCode,regionName,city",
                timeout=2,
            )
            data = res.json() or {}
            if data.get("status") == "success" and data.get("countryCode"):
                geo = (
                    str(data["countryCode"]).upper()[:2],
                    str(data.get("regionName") or "")[:64],
                    str(data.get("city") or "")[:64],
                )
                _mem_geo_cache[cache_key] = geo
                if _kv_configured():
                    try:
                        _kv_cmd("set", cache_key, json.dumps(geo), "EX", 86400)
                    except Exception:
                        pass
                return geo
        except Exception:
            pass
    country = (request.headers.get("x-vercel-ip-country") or "XX").upper()[:2]
    region = (request.headers.get("x-vercel-ip-country-region") or "")[:64]
    city = (request.headers.get("x-vercel-ip-city") or "")[:64]
    return country, region, city


def _today_utc():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _browser_family():
    b = (request.headers.get("X-Browser-Family") or "").lower()
    return b if b in ("chrome", "edge", "firefox", "safari", "unknown") else "unknown"


def _ext_version():
    v = (request.headers.get("X-Extension-Version") or "")[:24]
    return v if v and all(c.isalnum() or c in ".-" for c in v) else "unknown"


def _valid_install_id(value):
    return bool(value) and 8 <= len(value) <= 64 and all(c.isalnum() or c == "-" for c in value)


def _record_install(install_id, country, version):
    first = _kv_set_nx(
        f"analytics:install:{install_id}",
        f"{country}|{version}|{int(time.time())}",
    )
    if first:
        day = _today_utc()
        _kv_hincr("analytics:installs:total", "count")
        _kv_hincr(f"analytics:installs:{day}", "total")
        _kv_hincr(f"analytics:installs:{day}", f"country:{country}")
        _kv_hincr(f"analytics:installs:{day}", f"version:{version}")
        _kv_hincr(f"analytics:installs:{day}", f"version:{version}")
        _kv_hincr(f"analytics:installs:{day}", f"browser:{_browser_family()}")
    return first


def _record_active(install_id, country, version):
    day = _today_utc()
    first = _kv_set_nx(f"analytics:active:{day}:{install_id}", "1", ttl=172800)
    if first:
        _kv_hincr(f"analytics:active:{day}", "total")
        _kv_hincr(f"analytics:active:{day}", f"country:{country}")
        _kv_hincr(f"analytics:active:{day}", f"version:{version}")
        _kv_hincr(f"analytics:active:{day}", f"browser:{_browser_family()}")
    return first


def _record_event(event, country):
    day = _today_utc()
    _kv_hincr(f"analytics:events:{day}", event)
    _kv_hincr(f"analytics:events:{day}:{event}", country)


ANALYTICS_EVENTS = {"install", "update", "daily_active", "organize_success", "organize_error", "popup_open", "tip_opened", "notes_created", "notes_deleted", "uninstall"}


@app.route('/api/analytics', methods=['POST'])
def analytics_event():
    data = request.get_json(silent=True) or {}
    event = str(data.get("event", "") or "")
    install_id = str(data.get("installId", "") or request.headers.get("X-Install-Id", "") or "")
    if event not in ANALYTICS_EVENTS or not _valid_install_id(install_id):
        return jsonify({"error": "invalid event"}), 400
    country, _region, _city = _geo()
    version = _ext_version()
    try:
        first_install = False
        if event in ("install", "update"):
            first_install = _record_install(install_id, country, version)
            _record_event(event, country)
        elif event == "daily_active":
            _record_active(install_id, country, version)
            _record_event(event, country)
        else:
            _record_event(event, country)
            if event == "organize_success":
                _record_active(install_id, country, version)
                meta = data.get("meta") or {}
                try:
                    tabs_n = int(meta.get("tabs", 0))
                    groups_n = int(meta.get("groups", 0))
                except Exception:
                    tabs_n, groups_n = 0, 0
                if tabs_n > 0:
                    bucket = "<5" if tabs_n < 5 else "5-9" if tabs_n < 10 else "10-19" if tabs_n < 20 else "20+"
                    _kv_hincr(f"analytics:organize:tabs:{_today_utc()}", bucket)
                if groups_n > 0:
                    _kv_hincr(f"analytics:organize:groups:{_today_utc()}", str(min(groups_n, 20)))
    except Exception:
        print(f"Backend: analytics write failed: {traceback.format_exc()}")
        return jsonify({"error": "analytics unavailable"}), 503
    return jsonify({"success": True, "firstInstall": first_install}), 200


@app.route('/api/analytics/uninstall', methods=['GET'])
def analytics_uninstall():
    # Fired by Chrome via runtime.setUninstallURL when the user removes the
    # extension. Counts net installs; install ids are anonymous.
    install_id = str(request.args.get("installId", "") or "")
    if not _valid_install_id(install_id):
        return jsonify({"error": "invalid installId"}), 400
    country, _region, _city = _geo()
    try:
        first = _kv_set_nx(f"analytics:uninstalled:{install_id}", _today_utc())
        if first:
            _kv_hincr("analytics:uninstalls:total", "count")
            _kv_hincr(f"analytics:uninstalls:{_today_utc()}", f"country:{country}")
    except Exception:
        return jsonify({"error": "analytics unavailable"}), 503
    return jsonify({"success": True}), 200


@app.route('/api/admin/analytics', methods=['GET'])
def admin_analytics():
    if not _is_admin():
        return jsonify({"error": "Not signed in"}), 401
    day = _today_utc()
    installs_total = _kv_hgetall("analytics:installs:total")
    active_today = _kv_hgetall(f"analytics:active:{day}")
    events_today = _kv_hgetall(f"analytics:events:{day}")
    events_by_country = {}
    for event in list(events_today.keys()):
        events_by_country[event] = _kv_hgetall(f"analytics:events:{day}:{event}")
    last7 = {}
    active_last7 = {}
    for offset in range(7):
        d = time.strftime("%Y-%m-%d", time.gmtime(time.time() - offset * 86400))
        last7[d] = _kv_hgetall(f"analytics:installs:{d}").get("total", 0)
        active_last7[d] = _kv_hgetall(f"analytics:active:{d}").get("total", 0)
    uninstalls_total = _kv_hgetall("analytics:uninstalls:total")
    uninstalls_count = int(uninstalls_total.get("count", 0) or 0)
    installs_today_h = _kv_hgetall(f"analytics:installs:{day}")
    uninstalls_today_h = _kv_hgetall(f"analytics:uninstalls:{day}")
    return jsonify({
        "installsTotal": int(installs_total.get("count", 0) or 0),
        "uninstallsTotal": uninstalls_count,
        "netInstalls": max(0, int(installs_total.get("count", 0) or 0) - uninstalls_count),
        "installsToday": {
            "total": int(installs_today_h.get("total", 0) or 0),
            "byCountry": {k.split(":", 1)[1]: int(v) for k, v in installs_today_h.items() if k.startswith("country:")},
            "byVersion": {k.split(":", 1)[1]: int(v) for k, v in installs_today_h.items() if k.startswith("version:")},
            "byBrowser": {k.split(":", 1)[1]: int(v) for k, v in installs_today_h.items() if k.startswith("browser:")},
        },
        "uninstallsToday": int(sum(int(v) for v in uninstalls_today_h.values()) or 0),
        "organizeTabsToday": _kv_hgetall(f"analytics:organize:tabs:{day}"),
        "organizeGroupsToday": _kv_hgetall(f"analytics:organize:groups:{day}"),
        "activeToday": {
            "total": int(active_today.get("total", 0) or 0),
            "byCountry": {k.split(":", 1)[1]: int(v) for k, v in active_today.items() if k.startswith("country:")},
            "byVersion": {k.split(":", 1)[1]: int(v) for k, v in active_today.items() if k.startswith("version:")},
        },
        "activeTodayByCountry": {k.split(":", 1)[1]: int(v) for k, v in active_today.items() if k.startswith("country:")},
        "eventsToday": {k: int(v) for k, v in events_today.items()},
        "eventsTodayByCountry": events_by_country,
        "installsLast7Days": last7,
        "activeLast7Days": active_last7,
        "date": day,
    }), 200


ANALYTICS_PAGE_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Analytics — Tab Wrapper</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;700&family=Space+Grotesk:wght@500;700&display=swap" rel="stylesheet" />
<style>
  :root { --ink:#14204f; --chalk:#f7f7f2; --sun:#ffdd00; --muted:#4a5680; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; color:var(--ink);
    background:
      radial-gradient(700px 380px at 12% 0%, rgba(65,105,225,.45), transparent 70%),
      radial-gradient(560px 340px at 95% 100%, rgba(255,221,0,.14), transparent 70%),
      linear-gradient(180deg,#0e2a66,#081a44);
    font-family:'DM Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }
  .wrap { max-width:1060px; margin:0 auto; padding:30px 22px 56px; }
  header { display:flex; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:16px; }
  h1 { margin:0; font-family:'Space Grotesk','DM Sans',sans-serif; font-size:30px; color:var(--chalk); text-shadow:3px 3px 0 var(--ink); }
  .sub { color:#c9d4ea; font-size:13px; }
  .spacer { flex:1; }
  .btn { display:inline-flex; align-items:center; padding:9px 16px; border:3px solid #000; border-radius:10px;
    font:inherit; font-size:13px; font-weight:700; cursor:pointer; text-decoration:none;
    background:var(--chalk); color:var(--ink); box-shadow:4px 4px 0 #000; transition:transform .06s ease, box-shadow .06s ease; }
  .btn:hover { transform:translate(2px,2px); box-shadow:2px 2px 0 #000; }
  .btn:active { transform:translate(4px,4px); box-shadow:0 0 0 #000; }
  .btn-sun { background:var(--sun); color:#000; }
  .btn:focus-visible, .tab:focus-visible { outline:3px solid var(--sun); outline-offset:2px; }
  .tabs { display:flex; gap:8px; flex-wrap:wrap; background:var(--chalk); border:4px solid #000; border-radius:16px;
    box-shadow:6px 6px 0 #000; padding:8px; margin-bottom:20px; }
  .tab { border:3px solid transparent; background:transparent; color:var(--muted); font:inherit; font-size:14px; font-weight:700;
    padding:8px 16px; border-radius:10px; cursor:pointer; }
  .tab:hover { color:var(--ink); }
  .tab.on { background:var(--sun); color:#000; border-color:#000; box-shadow:3px 3px 0 #000; }
  .hidden { display:none !important; }
  body[data-view="installs"] .bar.warm { display:none !important; }
  body[data-view="active"] .bar:not(.warm) { display:none !important; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:16px; margin-bottom:18px; }
  .kpi, .panel { background:var(--chalk); border:4px solid #000; border-radius:18px; box-shadow:7px 7px 0 #000; }
  .kpi { padding:18px 20px; }
  .kpi .n { font-family:'Space Grotesk','DM Sans',sans-serif; font-size:34px; font-weight:700; line-height:1; }
  .kpi .l { margin-top:6px; font-size:12px; font-weight:700; letter-spacing:.6px; text-transform:uppercase; color:var(--muted); }
  .kpi .d { margin-top:3px; font-size:12px; color:#8a93ad; }
  .panel { padding:20px; margin-bottom:18px; }
  .panel h2 { margin:0 0 4px; font-family:'Space Grotesk','DM Sans',sans-serif; font-size:19px; }
  .panel .note { margin:0 0 16px; font-size:13px; color:var(--muted); }
  .chart { display:flex; align-items:flex-end; gap:10px; height:190px; padding-top:8px; }
  .col { flex:1; display:flex; flex-direction:column; align-items:center; justify-content:flex-end; height:100%; }
  .col .v { font-size:12px; color:var(--muted); margin-bottom:5px; font-weight:700; }
  .col .bar { width:100%; max-width:54px; background:var(--ink); border:2.5px solid #000; border-radius:7px 7px 0 0; min-height:2px; }
  .col .bar.warm { background:var(--sun); }
  .col .lab { margin-top:7px; font-size:11px; color:#8a93ad; }
  .panels { display:grid; grid-template-columns:repeat(auto-fit,minmax(290px,1fr)); gap:18px; }
  .panels .panel { margin-bottom:0; }
  .row { display:grid; grid-template-columns:1fr auto; gap:12px; padding:7px 0; border-bottom:1px solid #e4e0cf; font-size:14px; }
  .row:last-child { border-bottom:0; }
  .pct { color:#8a93ad; font-size:12px; margin-left:8px; }
  .val { font-weight:700; }
  .track { height:8px; background:#e9e4d2; border:2px solid #000; border-radius:999px; margin:3px 0 9px; overflow:hidden; }
  .track i { display:block; height:100%; background:var(--ink); }
  .track i.sun { background:var(--sun); }
  .empty { color:#8a93ad; font-size:14px; padding:8px 0; }
  .foot { color:#c9d4ea; font-size:12px; margin-top:18px; }
  h3 { margin:16px 0 6px; font-size:14px; font-family:'Space Grotesk','DM Sans',sans-serif; }
</style></head><body data-view="overview">
<main class="wrap">
  <header>
    <h1>Analytics</h1>
    <span class="sub">Tab Wrapper · <span id="dateLine">—</span></span>
    <span class="spacer"></span>
    <button class="btn btn-sun" id="refresh" type="button">Refresh</button>
    <a class="btn" href="/admin">← Campaign console</a>
  </header>

  <nav class="tabs" role="tablist" aria-label="Analytics views">
    <button class="tab on" role="tab" aria-selected="true" data-view="overview" type="button">Overview</button>
    <button class="tab" role="tab" aria-selected="false" data-view="installs" type="button">Installs</button>
    <button class="tab" role="tab" aria-selected="false" data-view="active" type="button">Active users</button>
    <button class="tab" role="tab" aria-selected="false" data-view="geography" type="button">Geography</button>
  </nav>

  <section class="kpis">
    <div class="kpi" data-views="overview installs"><div class="n" id="k-installs">—</div><div class="l">Total installs</div><div class="d" id="k-installs-d"></div></div>
    <div class="kpi" data-views="overview installs"><div class="n" id="k-net">—</div><div class="l">Net installs</div><div class="d" id="k-net-d"></div></div>
    <div class="kpi" data-views="overview installs"><div class="n" id="k-rate">—</div><div class="l">Uninstall rate</div><div class="d">uninstalls ÷ installs, all-time</div></div>
    <div class="kpi" data-views="overview active"><div class="n" id="k-active">—</div><div class="l">Active today</div><div class="d">unique installs, deduped daily</div></div>
  </section>

  <section class="panel" data-views="overview installs active">
    <h2 id="chartTitle">Installs and active installs — last 7 days</h2>
    <p class="note" id="chartNote">New unique installs (dark) vs. installs active that day (yellow).</p>
    <div class="chart" id="chart"><p class="empty">Loading…</p></div>
  </section>

  <section class="panel" data-views="overview installs">
    <h2>Installs today</h2>
    <div id="installsToday"><p class="empty">Loading…</p></div>
    <h3>By country</h3>
    <div id="installsCountry"><p class="empty">—</p></div>
    <h3>By browser</h3>
    <div id="installsBrowser"><p class="empty">—</p></div>
  </section>

  <div class="panels">
    <section class="panel" data-views="overview active geography">
      <h2>Geography</h2>
      <p class="note">Active today by country.</p>
      <div id="geo"><p class="empty">Loading…</p></div>
    </section>
    <section class="panel" data-views="overview active installs">
      <h2>Version adoption</h2>
      <p class="note">Active today by extension version.</p>
      <div id="ver"><p class="empty">Loading…</p></div>
    </section>
    <section class="panel" data-views="overview active">
      <h2>Core action</h2>
      <p class="note">Organize runs today — the reason the extension exists.</p>
      <div id="core"><p class="empty">Loading…</p></div>
    </section>
    <section class="panel" data-views="overview installs">
      <h2>Today</h2>
      <p class="note">Installs vs. uninstalls today.</p>
      <div id="today"><p class="empty">Loading…</p></div>
    </section>
  </div>
  <p class="foot">First-party counts by anonymous install ID · location via IP-API lookup (IP never stored) · counts start when v1.0.8 ships</p>
</main>
<script>
  function esc(v) { return String(v).replace(/[&<>"']/g, function (c) {
    return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  function pctRows(obj, sun) {
    var keys = Object.keys(obj || {});
    var total = keys.reduce(function (s, k) { return s + (obj[k] || 0); }, 0);
    if (!keys.length) return '<p class="empty">No data yet</p>';
    keys.sort(function (a, b) { return obj[b] - obj[a]; });
    return keys.map(function (k) {
      var v = obj[k] || 0, p = total ? Math.round((v / total) * 100) : 0;
      return '<div class="row"><span>' + esc(k) + '<span class="pct">' + p + '%</span></span>' +
        '<span class="val">' + v + '</span></div>' +
        '<div class="track"><i class="' + (sun ? 'sun' : '') + '" style="width:' + p + '%"></i></div>';
    }).join('');
  }
  function simpleRows(rows) {
    if (!rows.length) return '<p class="empty">No data yet</p>';
    return rows.map(function (r) {
      return '<div class="row"><span>' + esc(r[0]) + '</span><span class="val">' + esc(r[1]) + '</span></div>';
    }).join('');
  }
  var TITLES = {
    overview: ['Installs and active installs — last 7 days', 'New unique installs (dark) vs. installs active that day (yellow).'],
    installs: ['Installs — last 7 days', 'New unique installs per day (dark bars).'],
    active: ['Active installs — last 7 days', 'Installs active that day (yellow bars).'],
    geography: ['Geography', 'Where active installs are, today.']
  };
  function setView(view) {
    document.body.dataset.view = view;
    document.querySelectorAll('.tab').forEach(function (t) {
      var on = t.dataset.view === view;
      t.classList.toggle('on', on);
      t.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('[data-views]').forEach(function (el) {
      el.classList.toggle('hidden', el.dataset.views.split(' ').indexOf(view) === -1);
    });
    var title = TITLES[view] || TITLES.overview;
    document.getElementById('chartTitle').textContent = title[0];
    document.getElementById('chartNote').textContent = title[1];
  }
  document.querySelectorAll('.tab').forEach(function (t) {
    t.addEventListener('click', function () { setView(t.dataset.view); });
  });
  function load() {
    fetch('/api/admin/analytics').then(function (r) { if (r.status === 401) { location.href = '/admin'; throw new Error('signed out'); } return r.json(); }).then(function (a) {
      document.getElementById('dateLine').textContent = a.date || '';
      document.getElementById('k-installs').textContent = a.installsTotal || 0;
      document.getElementById('k-net').textContent = a.netInstalls || 0;
      document.getElementById('k-active').textContent = (a.activeToday || {}).total || 0;
      document.getElementById('k-installs-d').textContent = '+' + ((a.installsToday || {}).total || 0) + ' today';
      document.getElementById('k-net-d').textContent = (a.uninstallsTotal || 0) + ' uninstalled, ever';
      var rate = a.installsTotal ? Math.round(((a.uninstallsTotal || 0) / a.installsTotal) * 1000) / 10 : 0;
      document.getElementById('k-rate').textContent = rate + '%';

      var days = Object.keys(a.installsLast7Days || {}).sort();
      var act = a.activeLast7Days || {};
      var max = 1;
      days.forEach(function (d) { max = Math.max(max, a.installsLast7Days[d] || 0, act[d] || 0); });
      document.getElementById('chart').innerHTML = days.map(function (d) {
        var iv = a.installsLast7Days[d] || 0, av = act[d] || 0;
        return '<div class="col"><span class="v">' + iv + ' / ' + av + '</span>' +
          '<span class="bar" style="height:' + Math.round((iv / max) * 128) + 'px"></span>' +
          '<span class="bar warm" style="height:' + Math.round((av / max) * 128) + 'px; margin-top:3px;"></span>' +
          '<span class="lab">' + esc(d.slice(5)) + '</span></div>';
      }).join('') || '<p class="empty">No data yet</p>';

      var ti = a.installsToday || {};
      document.getElementById('installsToday').innerHTML = simpleRows([
        ['Installs today', ti.total || 0],
        ['Uninstalls today', a.uninstallsToday || 0]
      ]);
      document.getElementById('installsCountry').innerHTML = pctRows(ti.byCountry || {}, true);
      document.getElementById('installsBrowser').innerHTML = pctRows(ti.byBrowser || {});
      document.getElementById('geo').innerHTML = pctRows(a.activeTodayByCountry || {}, true);
      document.getElementById('ver').innerHTML = pctRows((a.activeToday || {}).byVersion || {});
      var ev = a.eventsToday || {};
      document.getElementById('core').innerHTML = simpleRows([
        ['Successful organizes', ev.organize_success || 0],
        ['Failed organizes', ev.organize_error || 0],
        ['Popup opens', ev.popup_open || 0],
        ['Tip page opened', ev.tip_opened || 0]
      ]) + '<p class="empty">By tab count today: ' + esc(JSON.stringify(a.organizeTabsToday || {})) + '</p>';
      document.getElementById('today').innerHTML = simpleRows([
        ['Installs today', ti.total || 0],
        ['Uninstalls today', a.uninstallsToday || 0],
        ['Active today', (a.activeToday || {}).total || 0]
      ]);
    }).catch(function () {
      document.getElementById('chart').innerHTML = '<p class="empty">Unavailable — press Refresh.</p>';
    });
  }
  document.getElementById('refresh').onclick = load;
  load();
</script>
</body></html>"""


@app.route('/admin/analytics', methods=['GET'])
def admin_analytics_page():
    if not _is_admin():
        return redirect("/admin")
    resp = make_response(ANALYTICS_PAGE_HTML, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


ENDPOINT_DESCRIPTIONS = {
    "/": "Health check",
    "/api/organize": "Organize tabs with Gemini (POST JSON {tabs:[{id,title,url}]})",
    "/api/tip-campaign": "Public tip-campaign status for extension polling",
    "/tip": "Support tip page (warm design, BMC button)",
    "/admin": "Owner login + campaign console (password + Authenticator)",
    "/admin/login": "Admin login (form: password + OTP)",
    "/admin/logout": "Admin logout",
    "/admin/analytics": "Analytics dashboard page (owner only)",
    "/api/admin/campaign": "Campaign status / activate / deactivate (owner only)",
    "/api/admin/analytics": "Analytics JSON for the dashboard (owner only)",
    "/api/analytics": "Extension telemetry events (install, active, organize, popup, ...)",
    "/api/analytics/uninstall": "Uninstall ping from chrome.runtime.setUninstallURL",
    "/api/docs": "This endpoint list as JSON",
    "/docs": "This endpoint list as a page",
}


def _endpoint_list():
    items = []
    for rule in sorted(app.url_map.iter_rules(), key=lambda r: str(r)):
        if rule.endpoint == "static":
            continue
        path = str(rule)
        items.append({
            "path": path,
            "methods": sorted(m for m in rule.methods if m not in ("HEAD", "OPTIONS")),
            "description": ENDPOINT_DESCRIPTIONS.get(path, ""),
        })
    return items


@app.route('/api/docs', methods=['GET'])
def api_docs():
    resp = jsonify({"endpoints": _endpoint_list()})
    resp.headers["Cache-Control"] = "no-store"
    return resp, 200


@app.route('/docs', methods=['GET'])
def docs_page():
    rows = "".join(
        f"<tr><td><code>{html_lib.escape(', '.join(e['methods']))}</code></td>"
        f"<td><code>{html_lib.escape(e['path'])}</code></td>"
        f"<td>{html_lib.escape(e['description'])}</td></tr>"
        for e in _endpoint_list()
    )
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>API endpoints — Tab Wrapper</title>
<style>
  body {{ margin:0; min-height:100vh; padding:32px 20px 56px; color:#3b2314;
    background:linear-gradient(180deg,#fff1de,#ffe9d2);
    font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif; }}
  .wrap {{ width:min(820px,100%); margin:0 auto; }}
  h1 {{ margin:0 0 6px; font-size:26px; }}
  .sub {{ margin:0 0 18px; color:#7a5a3d; font-size:14px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border:4px solid #3b2314;
    border-radius:16px; box-shadow:6px 6px 0 #3b2314; overflow:hidden; }}
  th, td {{ text-align:left; padding:10px 14px; border-bottom:1px solid #f0dcc0; font-size:14px; vertical-align:top; }}
  th {{ font-size:11px; text-transform:uppercase; letter-spacing:.6px; color:#7a5a3d; background:#fff8ec; }}
  code {{ font-family:ui-monospace,Consolas,monospace; font-size:13px; }}
  a {{ color:#b4713b; }}
</style></head><body>
<main class="wrap">
  <h1>Backend endpoints</h1>
  <p class="sub">Base: <code>https://tab-wrapper-khks-projects-0ec29871.vercel.app</code> · JSON version: <a href="/api/docs">/api/docs</a></p>
  <table><tr><th>Methods</th><th>Path</th><th>Description</th></tr>{rows}</table>
</main>
</body></html>"""
    resp = make_response(page, 200)
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


MUTE_SECONDS = 30 * 24 * 3600
TIP_TOKEN_TTL = 3600


def _mint_tip_token(uid):
    """Signed, short-lived token binding a uid. Never trust a uid from the
    URL query; the extension gets this token from the poll response."""
    if not app.secret_key or not _valid_install_id(uid):
        return None
    payload = base64.urlsafe_b64encode(
        json.dumps({"u": uid, "e": int(time.time()) + TIP_TOKEN_TTL}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(app.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def _verify_tip_token(token):
    try:
        payload, sig = token.split(".", 1)
        expect = hmac.new(app.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
        if not secrets.compare_digest(sig, expect):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if int(data.get("e", 0)) < int(time.time()):
            return None
        uid = data.get("u", "")
        return uid if _valid_install_id(uid) else None
    except Exception:
        return None


def _ip_hash():
    import hashlib
    return hashlib.sha256(_client_ip().encode()).hexdigest()[:16]


def _mute_lookup(uid):
    """Return the mute record for a uid, or None. Recovery by ip+browser
    signature only when uid is absent/invalid (shouldn't normally happen)."""
    if _valid_install_id(uid):
        raw = None
        try:
            raw = _kv_cmd("get", f"mute:{uid}")
        except Exception:
            raw = None
        if raw:
            rec = json.loads(raw)
            if int(rec.get("until", 0)) > int(time.time()):
                return rec
        # A valid uid with no mute record is NOT muted. Only rescue
        # uid-less requests via the ip+browser signature (legacy clients).
        return None
    ip = _ip_hash()
    browser = _browser_family()
    try:
        sig_uid = _kv_cmd("get", f"mute:sig:{ip}:{browser}")
    except Exception:
        sig_uid = None
    if sig_uid and _valid_install_id(sig_uid):
        return _mute_lookup(sig_uid)
    return None


def _mute_apply(uid, browser, version):
    until = int(time.time()) + MUTE_SECONDS
    ip = _ip_hash()
    rec = {"until": until, "ip": ip, "browser": browser, "version": version, "created": int(time.time())}
    payload = json.dumps(rec)
    _kv_cmd("set", f"mute:{uid}", payload, "EX", MUTE_SECONDS)
    _kv_cmd("set", f"mute:sig:{ip}:{browser}", uid, "EX", MUTE_SECONDS)
    return rec


@app.route('/api/mute', methods=['POST'])
def api_mute():
    data = request.get_json(silent=True) or {}
    token = str(data.get("t", "") or "")
    uid = _verify_tip_token(token) if token else None
    if not uid:
        return jsonify({"error": "invalid or missing token"}), 400
    try:
        rec = _mute_apply(uid, _browser_family(), _ext_version())
    except Exception:
        print(f"Backend: mute write failed: {traceback.format_exc()}")
        return jsonify({"error": "mute unavailable"}), 503
    return jsonify({"muted": True, "until": int(rec["until"])}), 200


@app.route('/api/mute-status', methods=['GET'])
def api_mute_status():
    token = str(request.args.get("t", "") or "")
    uid = _verify_tip_token(token) if token else None
    if not uid:
        return jsonify({"muted": False, "hasUid": False}), 200
    rec = _mute_lookup(uid)
    if rec:
        return jsonify({"muted": True, "until": int(rec["until"]), "hasUid": True}), 200
    return jsonify({"muted": False, "hasUid": True}), 200


try:
    print(
        "Tab Wrapper endpoints: "
        + "; ".join(f"{','.join(e['methods'])} {e['path']}" for e in _endpoint_list()),
        flush=True,
    )
except Exception:
    pass


if __name__ == '__main__':
    app.run()