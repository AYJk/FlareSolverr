"""In-page /fetch endpoint for warm FlareSolverr sessions.

The normal ``request.get`` command performs a full navigation. A caller that
already holds a solved session can instead ask this endpoint to run a
same-origin ``fetch()`` inside the page: the browser reuses its own cookies
(including ``cf_clearance``) and TLS fingerprint, so no navigation, challenge
detection or media blocking is repeated. This module only adds the new route;
the ``/v1`` commands keep their existing behaviour.

Protocol (consumed by the Arena collector):
  POST /fetch
  {"session": "<id>", "url": "<allowlisted arena URL>",
   "variant": "rsc"|"html", "headers": {"RSC": "1", "Accept": "text/x-component"}}
  -> 200 {"status": <upstream int>, "url": <final URL>, "text": <body>,
          "headers": {...}}
  Session missing -> 404 {"error": "session_not_found"}
  Invalid payload  -> 400 {"error": "invalid_fetch_request"}
  Session busy     -> 503 {"error": "session_busy"}
  Timeout/internal -> 500 {"error": "fetch_failed", "message": "..."}
  Any upstream HTTP status is returned as 200 with that status in "status";
  upstream response headers (e.g. cf-mitigated: challenge) pass through.
"""

import json
import logging
import time

# Same three routes the collector accepts; no redirects, filters or origins
# beyond the verified Arena leaderboard pages.
ALLOWED_FETCH_URLS = frozenset((
    "https://arena.ai/leaderboard/text/overall-no-style-control?rankBy=labs",
    "https://arena.ai/leaderboard/chat/text?rankBy=labs&scoring=raw",
    "https://arena.ai/leaderboard/chat/text?scoring=raw&rankBy=labs",
))

# Only headers the caller may set; cookie / authorization headers stay under
# the browser's control so a session's clearance cannot be pulled into a
# caller-supplied request.
ALLOWED_FETCH_HEADERS = {
    "accept": "Accept",
    "rsc": "RSC",
}
FETCH_MAX_HEADER_VALUE = 128
FETCH_MAX_SESSION_LENGTH = 256
FETCH_MAX_REQUEST_BYTES = 1024 * 1024
# The collector closes the connection above 8 MiB; stay below it with room
# for JSON escaping overhead.
FETCH_MAX_RESPONSE_BYTES = 7_500_000
FETCH_MAX_TEXT_CHARS = 4 * 1024 * 1024
FETCH_ABORT_MS = 19_000
FETCH_SCRIPT_TIMEOUT_S = 22
# A request blocked on the session lock must still answer inside the
# collector's 30 s read timeout; 6 s + 22 s keeps the total bounded.
FETCH_LOCK_TIMEOUT_S = 6

IN_PAGE_FETCH_JS = """
const url = arguments[0];
const headers = arguments[1];
const abortMs = arguments[2];
const maxChars = arguments[3];
const done = arguments[arguments.length - 1];
const controller = new AbortController();
const timer = setTimeout(function () { controller.abort(); }, abortMs);
fetch(url, {
    credentials: 'include',
    cache: 'no-store',
    redirect: 'follow',
    headers: headers || {},
    signal: controller.signal
}).then(function (response) {
    return response.text().then(function (text) {
        if (text.length > maxChars) {
            done({error: 'response_too_large', length: text.length});
            return;
        }
        const out = {status: response.status, url: response.url, text: text};
        const responseHeaders = {};
        response.headers.forEach(function (value, name) {
            responseHeaders[name] = value;
        });
        out.headers = responseHeaders;
        done(out);
    });
}).catch(function (error) {
    const message = (error && error.name === 'AbortError')
        ? 'timeout' : String((error && error.message) || error);
    done({error: message});
}).then(function () {
    clearTimeout(timer);
}, function () {
    clearTimeout(timer);
});
"""


def build_fetch_headers(raw_variant, raw_headers):
    """Validate optional variant/headers and return the in-page header map.

    Mirrors the Go fork's rules: allow only Accept and RSC, require
    ``RSC: 1``, reject CR/LF and oversized values, and default Accept to
    ``text/x-component`` for RSC when the caller omits it.
    """
    variant = None
    has_variant = False
    if raw_variant is not None:
        if not isinstance(raw_variant, str) or raw_variant not in ("html", "rsc"):
            return None
        variant = raw_variant
        has_variant = True

    if variant == "rsc":
        headers = {"RSC": "1", "Accept": "text/x-component"}
    else:
        headers = {"Accept": "text/html,application/xhtml+xml"}

    if raw_headers is None:
        return headers
    if not isinstance(raw_headers, dict):
        return None

    has_accept = False
    for name, raw_value in raw_headers.items():
        if not isinstance(raw_value, str):
            return None
        canonical = ALLOWED_FETCH_HEADERS.get(str(name).strip().lower())
        if canonical is None:
            return None
        value = raw_value.strip()
        if not value or len(value) > FETCH_MAX_HEADER_VALUE:
            return None
        if "\r" in value or "\n" in value:
            return None
        if canonical == "RSC" and value != "1":
            return None
        if canonical == "Accept":
            has_accept = True
        headers[canonical] = value

    if headers.get("RSC") == "1" and not has_accept and not has_variant:
        headers["Accept"] = "text/x-component"
    return headers


def _error(status_code, code, message=None):
    body = {"error": code}
    if message:
        body["message"] = message
    return status_code, body


def _fetch_in_page(driver, url, headers):
    started = time.monotonic()
    try:
        driver.set_script_timeout(FETCH_SCRIPT_TIMEOUT_S)
        result = driver.execute_async_script(IN_PAGE_FETCH_JS, url, headers,
                                             FETCH_ABORT_MS, FETCH_MAX_TEXT_CHARS)
    except Exception as exc:
        # Exception text can carry URLs or page details; log only its type.
        logging.warning('POST /fetch page script failed: %s', type(exc).__name__)
        return _error(500, 'fetch_failed', 'page_evaluate_failed')

    if not isinstance(result, dict):
        return _error(500, 'fetch_failed', 'empty_fetch_result')
    if 'error' in result:
        message = str(result.get('error'))[:200]
        logging.warning('POST /fetch in-page fetch failed: %s', message)
        return _error(500, 'fetch_failed', message)

    status = result.get('status')
    text = result.get('text')
    response_url = result.get('url')
    response_headers = result.get('headers')
    if type(status) is not int or not isinstance(text, str) or not isinstance(response_url, str):
        return _error(500, 'fetch_failed', 'invalid_fetch_result')
    if not isinstance(response_headers, dict):
        response_headers = {}

    body = {'status': status, 'url': response_url, 'text': text,
            'headers': response_headers}
    if len(json.dumps(body).encode('utf-8')) > FETCH_MAX_RESPONSE_BYTES:
        logging.warning('POST /fetch response exceeds %s bytes', FETCH_MAX_RESPONSE_BYTES)
        return _error(500, 'fetch_failed', 'response_too_large')

    elapsed_ms = round((time.monotonic() - started) * 1000, 3)
    logging.info('POST /fetch status=%s chars=%s duration_ms=%s',
                 status, len(text), elapsed_ms)
    return 200, body


def controller_fetch_endpoint(payload, sessions_storage, content_length=None):
    """Handle one POST /fetch request; returns (http_status, body_dict)."""
    if content_length is not None and content_length > FETCH_MAX_REQUEST_BYTES:
        return _error(400, 'invalid_fetch_request')
    if not isinstance(payload, dict):
        return _error(400, 'invalid_fetch_request')

    session_id = payload.get('session')
    url = payload.get('url')
    if (not isinstance(session_id, str) or not session_id
            or len(session_id) > FETCH_MAX_SESSION_LENGTH):
        return _error(400, 'invalid_fetch_request')
    if not isinstance(url, str) or url not in ALLOWED_FETCH_URLS:
        return _error(400, 'invalid_fetch_request')
    headers = build_fetch_headers(payload.get('variant'), payload.get('headers'))
    if headers is None:
        return _error(400, 'invalid_fetch_request')

    session = sessions_storage.get_existing(session_id)
    if session is None:
        return _error(404, 'session_not_found')

    lock = getattr(session, 'lock', None)
    if lock is None:
        return _error(500, 'fetch_failed', 'session_lock_missing')
    if not lock.acquire(timeout=FETCH_LOCK_TIMEOUT_S):
        logging.warning('POST /fetch timed out waiting for the session lock')
        return _error(503, 'session_busy')
    try:
        return _fetch_in_page(session.driver, url, headers)
    finally:
        lock.release()
