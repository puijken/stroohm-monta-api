"""Tests for stroohm_monta_api.py against an in-process fake of Monta's Public API. No key needed:

    python3 -m unittest -v
"""
import http.server
import io
import json
import os
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from unittest import mock

import stroohm_monta_api


def charge(i, **over):
    c = {"id": 900000000000000000 + i, "humanReadableId": f"TEST-{i}", "chargePointId": 4242,
         "createdAt": "2026-11-07T14:14:58Z", "updatedAt": "2026-11-07T15:27:15Z",
         "cablePluggedInAt": "2026-11-07T14:15:10Z", "startedAt": "2026-11-07T14:15:03Z",
         "stoppedAt": "2026-11-07T15:22:30.99Z", "state": "completed", "consumedKwh": 11.85,
         "price": 6.17, "cost": 3.53, "currency": {"identifier": "eur", "name": "Euros", "decimals": 2}}
    c.update(over)
    return c


class FakeMonta:
    """Token endpoint + two pages of charges; the first request for page 1 gets a 429."""

    def __init__(self):
        self.auth, self.paths, self.throttled = [], [], False
        self.pages = [[charge(1), charge(2)], [charge(3, price=None, consumedKwh=0)]]
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if body != {"clientId": "id", "clientSecret": "secret"}:
                    return self._send(401, {"errorCode": "APPLICATION_NOT_FOUND",
                                            "message": "Application not found"})
                self._send(200, {"accessToken": "tok", "refreshToken": "r"})

            def do_GET(self):
                fake.auth.append(self.headers.get("Authorization"))
                fake.paths.append(self.path)
                if "page=1" in self.path and not fake.throttled:
                    fake.throttled = True
                    return self._send(429, {"errorCode": "TOO_MANY_REQUESTS"})
                page = 1 if "page=1" in self.path else 0
                self._send(200, {"data": fake.pages[page],
                                 "meta": {"currentPage": page, "perPage": 2,
                                          "totalPageCount": 2, "totalItemCount": 3}})

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


class StroohmMontaTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeMonta()
        self.slept = []
        self.client = stroohm_monta_api.Monta("id", "secret", base_url=self.fake.url,
                                          sleep=self.slept.append)

    def tearDown(self):
        self.fake.close()

    def test_pages_429_and_filters(self):
        got = list(self.client.sessions(from_date="2026-11-01"))
        self.assertEqual([s["id"] for s in got], [900000000000000001, 900000000000000002,
                                                  900000000000000003])
        self.assertTrue(self.slept, "a 429 should make the client wait before retrying")
        self.assertEqual(set(self.fake.auth), {"Bearer tok"})
        for path in self.fake.paths:
            self.assertIn("fromDate=2026-11-01T00%3A00%3A00Z", path)
            self.assertIn("state=completed", path)

    def test_session_fields(self):
        s = next(self.client.sessions())
        self.assertEqual(s["price_incl_vat"], 6.17)
        self.assertEqual(s["price_excl_vat"], 5.10)        # the receipt's excl.-VAT total
        self.assertEqual(s["currency"], "EUR")
        self.assertEqual(s["charge_point_id"], 4242)
        self.assertEqual(s["started_at"], datetime(2026, 11, 7, 14, 15, 3, tzinfo=timezone.utc))
        self.assertEqual(s["stopped_at"].second, 30)
        self.assertIsNotNone(s["stopped_at"].tzinfo)
        self.assertEqual(s["raw"]["cost"], 3.53)

    def test_missing_price_and_zero_kwh(self):
        s = stroohm_monta_api.session(charge(9, price=None, consumedKwh=0))
        self.assertIsNone(s["price_excl_vat"])
        self.assertIsNone(s["price_per_kwh_incl_vat"])

    def test_vat_rate(self):
        s = stroohm_monta_api.session(charge(9, price=6.25), vat_rate=0.25)
        self.assertEqual(s["price_excl_vat"], 5.0)

    def test_all_states_drops_the_filter(self):
        list(self.client.charges(state=None))
        self.assertTrue(all("state=" not in p for p in self.fake.paths))

    def test_bad_credentials(self):
        client = stroohm_monta_api.Monta("id", "wrong", base_url=self.fake.url, sleep=self.slept.append)
        with self.assertRaises(stroohm_monta_api.MontaError) as cm:
            list(client.charges())
        self.assertEqual(cm.exception.status, 401)

    def test_throttle_spaces_requests(self):
        clock = [1000.0]

        def sleep(seconds):
            self.slept.append(seconds)
            clock[0] += seconds

        client = stroohm_monta_api.Monta("id", "secret", base_url=self.fake.url,
                                     rate_limit=2, rate_window=60, sleep=sleep)
        with mock.patch.object(stroohm_monta_api.time, "monotonic", lambda: clock[0]):
            client._throttle()
            client._throttle()
            self.assertEqual(self.slept, [])
            client._throttle()                     # third within the window has to wait
        self.assertEqual(self.slept, [60.5])

    def test_cli_csv(self):
        self.fake.throttled = True                 # no 429 here: the CLI would really sleep
        out, err = io.StringIO(), io.StringIO()
        env = {"MONTA_CLIENT_ID": "id", "MONTA_CLIENT_SECRET": "secret", "MONTA_API_URL": self.fake.url}
        with mock.patch.dict(os.environ, env), redirect_stdout(out), redirect_stderr(err):
            stroohm_monta_api.main(["--format", "csv"])
        lines = out.getvalue().splitlines()
        self.assertEqual(lines[0].split(","), stroohm_monta_api.FIELDS)
        self.assertEqual(len(lines), 4)
        self.assertIn("3 session(s)", err.getvalue())

if __name__ == "__main__":
    unittest.main()
