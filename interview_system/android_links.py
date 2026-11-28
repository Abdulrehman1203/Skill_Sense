"""Public website association; authentication remains in Clerk and the API."""
import base64
import hashlib
import json
import re
import time

import redis
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST


_STATE = re.compile(r"[A-Za-z0-9_-]{43}=")
_TTL = 600

# Isolate the handoff from general cache eviction and keep each transition
# atomic. The rate counter limits the number of live registrations.
_HANDOFF = """
local action, proof, value, ttl = ARGV[1], ARGV[2], ARGV[3], tonumber(ARGV[4])
local registered = redis.call('GET', KEYS[1])
if action == 'register' then
    if registered then return registered == proof and 1 or 0 end
    local count = redis.call('INCR', KEYS[3])
    if count == 1 then redis.call('EXPIRE', KEYS[3], 60) end
    if count > 120 then return 0 end
    redis.call('SET', KEYS[1], proof, 'EX', ttl)
    return 1
end
if not registered then return 0 end
if action == 'return' then
    local remaining = redis.call('PTTL', KEYS[1])
    if remaining > 0 then
        redis.call('SET', KEYS[2], value, 'PX', remaining, 'NX')
    end
    return 1
end
if registered ~= proof then return 0 end
if action == 'claim' then return redis.call('GET', KEYS[2]) or 0 end
if action == 'clear' then
    redis.call('DEL', KEYS[1], KEYS[2])
    return 1
end
return 0
"""


def _handoff(action, state, proof="", value=""):
    prefix = f"skillsense:android-oauth:{state}"
    with redis.Redis.from_url(
        settings.REDIS_URL, socket_timeout=1, socket_connect_timeout=1,
        decode_responses=True,
    ) as client:
        return client.eval(
            _HANDOFF, 3, prefix + ":attempt", prefix + ":return",
            f"skillsense:android-oauth:rate:{int(time.time()) // 60}",
            action, proof, value, _TTL,
        )


def _private_json(data, status=200):
    response = JsonResponse(data, status=status)
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    return response


@csrf_exempt  # Proof in the JSON body, never cookies, authorizes recovery.
@require_POST
def android_oauth_handoff(request):
    length = request.META.get("CONTENT_LENGTH", "")
    if request.content_type != "application/json" or not length.isdecimal() or int(length) > 1024:
        return _private_json({}, 400)
    try:
        data = json.loads(request.body)
        action, state, proof = (data[key] for key in ("action", "state", "proof"))
    except (ValueError, KeyError, TypeError):
        return _private_json({}, 400)
    if (action not in ("register", "claim", "clear") or
            not isinstance(state, str) or not _STATE.fullmatch(state) or
            not isinstance(proof, str) or not _STATE.fullmatch(proof)):
        return _private_json({}, 400)
    try:
        result = _handoff(action, state, hashlib.sha256(proof.encode()).hexdigest())
    except redis.RedisError:
        return _private_json({}, 503)
    if action == "claim":
        # Repeatable only by the same app until it commits consumption.
        return _private_json({"nonce": result} if isinstance(result, str) else {})
    return _private_json({"accepted": result == 1})


_RETURN_SCRIPT = """
const link = document.getElementById('open-app');
const notice = document.getElementById('return-notice');
const callback = new URL(window.location.href);
const states = callback.searchParams.getAll('state');
const nonces = callback.searchParams.getAll('rotating_token_nonce');
// Remove the credentials from browser history before offering the handoff.
history.replaceState(null, '', callback.pathname);
if (callback.protocol === 'https:' &&
    callback.pathname === '/oauth/android/callback' &&
    states.length === 1 && /^[A-Za-z0-9_-]{43}=$/.test(states[0]) &&
    nonces.length === 1 && nonces[0].trim() && nonces[0].length <= 4096) {
    const query = new URLSearchParams({
        state: states[0], rotating_token_nonce: nonces[0]
    });
    // Explicit package targeting also works when the browser kept the App Link.
    link.href = 'intent://' + callback.host + callback.pathname + '?' + query +
        '#Intent;scheme=https;package=com.skillsense.skillsense_ai;end';
    link.hidden = false;
    notice.textContent = 'Tap below to finish signing in. If your browser stays here, switch back to the SkillSense app.';
}
"""
_RETURN_SCRIPT_HASH = base64.b64encode(
    hashlib.sha256(_RETURN_SCRIPT.encode()).digest(),
).decode("ascii")


@require_GET
def asset_links(request):
    fingerprints = settings.ANDROID_APP_LINKS_SHA256_FINGERPRINTS
    # A malformed deployment must never publish a broader association.
    valid = fingerprints and all(
        re.fullmatch(r"(?:[0-9A-F]{2}:){31}[0-9A-F]{2}", value)
        for value in fingerprints
    )
    result = [{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {
            "namespace": "android_app",
            "package_name": "com.skillsense.skillsense_ai",
            "sha256_cert_fingerprints": list(fingerprints),
        },
    }] if valid else []
    response = JsonResponse(result, safe=False)
    response["Cache-Control"] = "public, max-age=300"
    return response


@require_GET
def android_oauth_fallback(request):
    states = request.GET.getlist("state")
    nonces = request.GET.getlist("rotating_token_nonce")
    if (len(states) == 1 and _STATE.fullmatch(states[0]) and
            len(nonces) == 1 and nonces[0].strip() and len(nonces[0]) <= 4096):
        try:
            _handoff("return", states[0], value=nonces[0])
        except redis.RedisError:
            pass  # Verified App Links and the manual browser button still work.
    # The response never reflects query values.
    response = HttpResponse(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Return to SkillSense</title><main>'
        '<h1>Return to SkillSense</h1>'
        '<p id="return-notice">Open SkillSense and start Google sign-in again.</p>'
        '<p><a id="open-app" hidden>Open SkillSense</a></p>'
        '</main><script>' + _RETURN_SCRIPT + '</script></html>',
        content_type="text/html; charset=utf-8",
    )
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'sha256-{_RETURN_SCRIPT_HASH}'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    )
    return response
