import base64
import hashlib
import time
import unittest
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import auth

VERIFIER = "v" * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
START = f"/api/auth/app?challenge={CHALLENGE}"


class AppLoginTests(unittest.TestCase):
    def setUp(self):
        for name, value in {"CLIENT_ID": "client", "CLIENT_SECRET": "secret",
                            "SESSION_SECRET": "s" * 32, "ALLOWED_EMAIL": "reader@example.com"}.items():
            patcher = patch.object(auth, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        auth._app_codes.clear()
        app = FastAPI()
        app.middleware("http")(auth.auth_middleware)
        app.include_router(auth.router, prefix="/api/auth")
        app.get("/api/ripraven/series")(lambda: [])
        self.app = app
        self.browser = self.client()
        self.phone = self.client()

    def client(self):
        return TestClient(self.app, base_url="https://testserver", follow_redirects=False)

    def sign_in(self):
        self.browser.cookies.set(auth.SESSION_COOKIE, auth._new_session("reader@example.com"))

    def get_code(self):
        self.sign_in()
        location = urlparse(self.browser.get(START).headers["location"])
        self.assertEqual((location.scheme, location.netloc), ("newyears", "signed-in"))
        return parse_qs(location.query)["code"][0]

    def exchange(self, code, verifier=VERIFIER):
        return self.phone.post("/api/auth/app/token", json={"code": code, "verifier": verifier})

    def test_through_google_to_a_working_token(self):
        to_login = self.browser.get(START)
        to_google = self.browser.get(to_login.headers["location"])
        state = parse_qs(urlparse(to_google.headers["location"]).query)["state"][0]
        id_token = jwt.encode({"aud": "client", "iss": "https://accounts.google.com",
                               "email": "reader@example.com", "email_verified": True}, "g" * 32)
        answer = httpx.Response(200, json={"id_token": id_token})
        with patch.object(httpx.AsyncClient, "post", AsyncMock(return_value=answer)):
            back = self.browser.get("/api/auth/callback", params={"code": "g", "state": state})
        self.assertEqual(back.headers["location"], START)
        code = parse_qs(urlparse(self.browser.get(START).headers["location"]).query)["code"][0]

        self.assertEqual(self.phone.get("/api/ripraven/series").status_code, 401)
        token = self.exchange(code).json()["token"]
        got = self.phone.get("/api/ripraven/series", headers={"Cookie": f"{auth.SESSION_COOKIE}={token}"})
        self.assertEqual(got.status_code, 200)

    def test_no_code_without_a_valid_session(self):
        for cookie in (None, "junk", auth._new_session("other@example.com")):
            if cookie:
                self.browser.cookies.set(auth.SESSION_COOKIE, cookie)
            location = self.browser.get(START).headers["location"]
            self.assertTrue(location.startswith("/api/auth/login?next="))
        self.assertFalse(auth._app_codes)

    def test_code_needs_its_verifier_and_a_wrong_guess_burns_it(self):
        code = self.get_code()
        self.assertEqual(self.exchange(code, "w" * 43).status_code, 400)
        self.assertEqual(self.exchange(code).status_code, 400)

    def test_code_works_once(self):
        code = self.get_code()
        self.assertEqual(self.exchange(code).status_code, 200)
        self.assertEqual(self.exchange(code).status_code, 400)

    def test_expired_and_unknown_codes(self):
        code = self.get_code()
        with patch.object(auth.time, "time", return_value=time.time() + auth.APP_CODE_SECONDS + 1):
            self.assertEqual(self.exchange(code).status_code, 400)
        self.assertEqual(self.exchange("unknown").status_code, 400)

    def test_challenge_is_required_and_well_formed(self):
        self.sign_in()
        for url in ("/api/auth/app", "/api/auth/app?challenge=", "/api/auth/app?challenge=" + "a" * 42 + "|"):
            self.assertEqual(self.browser.get(url).status_code, 422)


if __name__ == "__main__":
    unittest.main()
