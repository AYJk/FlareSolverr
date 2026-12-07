"""Unit tests for the /fetch endpoint (no Selenium, no network)."""

import os
import sys
import threading
import time
import unittest
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import fetch_endpoint  # noqa: E402

CANONICAL = "https://arena.ai/leaderboard/chat/text?rankBy=labs&scoring=raw"
OTHER_ALLOWED = "https://arena.ai/leaderboard/text/overall-no-style-control?rankBy=labs"
RSC_HEADERS = {"RSC": "1", "Accept": "text/x-component"}
HTML_HEADERS = {"Accept": "text/html,application/xhtml+xml"}


def collector_session_missing_text(value):
    """Mirror of the collector's SolverrClient._is_session_missing_text."""
    if not isinstance(value, str):
        return False
    lowered = value.lower()
    return "session" in lowered and any(token in lowered for token in (
        "session_not_found", "not_found", "not found",
        "doesn't exist", "does not exist", "not exist"))


class FakeDriver:
    def __init__(self, result=None, exc=None, delay=0.0):
        self.result = result
        self.exc = exc
        self.delay = delay
        self.script_timeouts = []
        self.calls = []
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def set_script_timeout(self, seconds):
        self.script_timeouts.append(seconds)

    def execute_async_script(self, script, *args):
        with self._lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            self.calls.append(args)
            if self.delay:
                time.sleep(self.delay)
            if self.exc is not None:
                raise self.exc
            return self.result
        finally:
            with self._lock:
                self.active -= 1


class FakeStorage:
    def __init__(self, sessions=None):
        self.sessions = sessions or {}

    def get_existing(self, session_id):
        return self.sessions.get(session_id)


def fake_session(driver):
    return SimpleNamespace(driver=driver, lock=threading.Lock())


def payload(**overrides):
    value = {"session": "lane-1", "url": CANONICAL}
    value.update(overrides)
    return value


def ok_result(**overrides):
    value = {"status": 200, "url": CANONICAL, "text": "<html>ok</html>",
             "headers": {"content-type": "text/html"}}
    value.update(overrides)
    return value


class BuildFetchHeadersTests(unittest.TestCase):
    def test_html_defaults(self):
        self.assertEqual(fetch_endpoint.build_fetch_headers(None, None), HTML_HEADERS)

    def test_rsc_variant_defaults(self):
        self.assertEqual(fetch_endpoint.build_fetch_headers("rsc", None), RSC_HEADERS)

    def test_explicit_html_variant(self):
        self.assertEqual(fetch_endpoint.build_fetch_headers("html", None), HTML_HEADERS)

    def test_rsc_header_without_variant_sets_accept(self):
        self.assertEqual(
            fetch_endpoint.build_fetch_headers(None, {"RSC": "1"}),
            RSC_HEADERS)

    def test_explicit_accept_wins(self):
        headers = fetch_endpoint.build_fetch_headers(
            "rsc", {"RSC": "1", "Accept": "text/x-component, */*"})
        self.assertEqual(headers, {"RSC": "1", "Accept": "text/x-component, */*"})

    def test_rejects_invalid_inputs(self):
        cases = [
            (123, None),
            ("json", None),
            ("", None),
            (None, ["Accept"]),
            (None, {"Cookie": "x"}),
            (None, {"Authorization": "x"}),
            (None, {"Accept": 1}),
            (None, {"Accept": ""}),
            (None, {"Accept": "a" * 200}),
            (None, {"Accept": "text/html\r\nX: y"}),
            (None, {"Accept": "text/html\nX: y"}),
            (None, {"RSC": "2"}),
        ]
        for variant, headers in cases:
            with self.subTest(variant=variant, headers=headers):
                self.assertIsNone(
                    fetch_endpoint.build_fetch_headers(variant, headers))


class PayloadValidationTests(unittest.TestCase):
    def setUp(self):
        self.driver = FakeDriver(ok_result())
        self.storage = FakeStorage({"lane-1": fake_session(self.driver)})

    def call(self, value, content_length=None):
        return fetch_endpoint.controller_fetch_endpoint(
            value, self.storage, content_length)

    def test_invalid_payloads_become_400_fetch_request(self):
        cases = [
            None,
            [],
            {},
            payload(session=""),
            payload(session=1),
            payload(session="x" * 300),
            payload(url="https://example.com/"),
            payload(url=CANONICAL + "&x=1"),
            payload(variant="json"),
            payload(headers={"X-Test": "1"}),
            payload(headers={"RSC": "0"}),
        ]
        for value in cases:
            with self.subTest(value=value):
                status, body = self.call(value)
                self.assertEqual(status, 400)
                self.assertEqual(body, {"error": "invalid_fetch_request"})
        self.assertEqual(self.driver.calls, [])

    def test_oversized_request_rejected(self):
        status, body = self.call(payload(), content_length=2 * 1024 * 1024)
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "invalid_fetch_request")

    def test_second_allowed_url_is_accepted(self):
        status, _ = self.call(payload(url=OTHER_ALLOWED))
        self.assertEqual(status, 200)
        self.assertEqual(self.driver.calls[0][0], OTHER_ALLOWED)


class SessionTests(unittest.TestCase):
    def test_missing_session_is_recognised_by_collector(self):
        storage = FakeStorage()
        status, body = fetch_endpoint.controller_fetch_endpoint(
            payload(), storage, None)
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "session_not_found")
        self.assertTrue(collector_session_missing_text(body["error"]))

    def test_session_busy_is_not_a_missing_session(self):
        driver = FakeDriver(ok_result())
        session = fake_session(driver)
        storage = FakeStorage({"lane-1": session})
        original = fetch_endpoint.FETCH_LOCK_TIMEOUT_S
        fetch_endpoint.FETCH_LOCK_TIMEOUT_S = 0.05
        try:
            session.lock.acquire()
            try:
                status, body = fetch_endpoint.controller_fetch_endpoint(
                    payload(), storage, None)
            finally:
                session.lock.release()
        finally:
            fetch_endpoint.FETCH_LOCK_TIMEOUT_S = original
        self.assertEqual(status, 503)
        self.assertEqual(body["error"], "session_busy")
        self.assertFalse(collector_session_missing_text(body["error"]))
        self.assertEqual(driver.calls, [])


class FetchExecutionTests(unittest.TestCase):
    def run_fetch(self, result=None, exc=None, **overrides):
        driver = FakeDriver(result, exc=exc)
        storage = FakeStorage({"lane-1": fake_session(driver)})
        status, body = fetch_endpoint.controller_fetch_endpoint(
            payload(**overrides), storage, None)
        return driver, status, body

    def test_html_request_and_success_body(self):
        driver, status, body = self.run_fetch(ok_result())
        self.assertEqual(status, 200)
        self.assertEqual(body, ok_result())
        url_arg, headers_arg, abort_ms, max_chars = driver.calls[0]
        self.assertEqual(url_arg, CANONICAL)
        self.assertEqual(headers_arg, HTML_HEADERS)
        self.assertEqual(abort_ms, fetch_endpoint.FETCH_ABORT_MS)
        self.assertEqual(max_chars, fetch_endpoint.FETCH_MAX_TEXT_CHARS)
        self.assertEqual(driver.script_timeouts, [fetch_endpoint.FETCH_SCRIPT_TIMEOUT_S])

    def test_rsc_request_headers(self):
        result = ok_result(headers={"content-type": "text/x-component",
                                    "age": "3"})
        driver, status, body = self.run_fetch(
            result, variant="rsc",
            headers={"RSC": "1", "Accept": "text/x-component"})
        self.assertEqual(status, 200)
        self.assertEqual(driver.calls[0][1], RSC_HEADERS)
        self.assertEqual(body["headers"]["content-type"], "text/x-component")

    def test_upstream_status_and_challenge_header_pass_through(self):
        challenge = ok_result(status=403, text="challenge page",
                              headers={"cf-mitigated": "challenge",
                                       "content-type": "text/html"})
        _, status, body = self.run_fetch(challenge)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], 403)
        self.assertEqual(body["headers"]["cf-mitigated"], "challenge")

    def test_upstream_non_200_without_challenge_still_200(self):
        failure = ok_result(status=503, text="busy",
                            headers={"retry-after": "5"})
        _, status, body = self.run_fetch(failure)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], 503)
        self.assertEqual(body["headers"]["retry-after"], "5")

    def test_page_script_exception_is_fetch_failed_not_404(self):
        _, status, body = self.run_fetch(exc=RuntimeError("boom"))
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "fetch_failed")
        self.assertNotIn("boom", body.get("message", ""))
        self.assertNotEqual(status, 404)

    def test_in_page_timeout_is_fetch_failed(self):
        _, status, body = self.run_fetch({"error": "timeout"})
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "fetch_failed")
        self.assertEqual(body["message"], "timeout")

    def test_in_page_oversize_is_fetch_failed(self):
        _, status, body = self.run_fetch(
            {"error": "response_too_large", "length": 10})
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "fetch_failed")

    def test_oversize_json_response_is_fetch_failed(self):
        huge = ok_result(text="a" * 7_600_000)
        _, status, body = self.run_fetch(huge)
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "fetch_failed")
        self.assertEqual(body["message"], "response_too_large")

    def test_malformed_result_is_fetch_failed(self):
        for result in (None, [], {"status": "200", "url": CANONICAL, "text": ""},
                       {"status": 200, "url": None, "text": ""},
                       {"status": 200, "url": CANONICAL, "text": None}):
            with self.subTest(result=result):
                _, status, body = self.run_fetch(result)
                self.assertEqual(status, 500)
                self.assertEqual(body["error"], "fetch_failed")

    def test_non_dict_headers_are_normalised(self):
        _, status, body = self.run_fetch(ok_result(headers=None))
        self.assertEqual(status, 200)
        self.assertEqual(body["headers"], {})


class ConcurrencyTests(unittest.TestCase):
    def make_storage(self, driver):
        return FakeStorage({"lane-1": fake_session(driver)})

    def test_same_session_serializes(self):
        driver = FakeDriver(ok_result(), delay=0.15)
        storage = self.make_storage(driver)
        results = []

        def worker():
            results.append(fetch_endpoint.controller_fetch_endpoint(
                payload(), storage, None))

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([item[0] for item in results], [200, 200, 200, 200])
        self.assertEqual(driver.max_active, 1)
        self.assertEqual(len(driver.calls), 4)

    def test_different_sessions_run_in_parallel(self):
        driver_a = FakeDriver(ok_result(), delay=0.2)
        driver_b = FakeDriver(ok_result(), delay=0.2)
        storage = FakeStorage({"lane-a": fake_session(driver_a),
                               "lane-b": fake_session(driver_b)})
        storage.driver_a = driver_a
        storage.driver_b = driver_b
        executed = []

        def worker(session_id):
            status, _ = fetch_endpoint.controller_fetch_endpoint(
                {"session": session_id, "url": CANONICAL}, storage, None)
            executed.append(status)

        started = time.monotonic()
        threads = [threading.Thread(target=worker, args=("lane-a",)),
                   threading.Thread(target=worker, args=("lane-b",))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        elapsed = time.monotonic() - started
        self.assertEqual(executed, [200, 200])
        self.assertEqual(driver_a.max_active, 1)
        self.assertEqual(driver_b.max_active, 1)
        # Serialized execution would take >= 0.4 s; parallel stays near 0.2 s.
        self.assertLess(elapsed, 0.38)


if __name__ == "__main__":
    unittest.main()
