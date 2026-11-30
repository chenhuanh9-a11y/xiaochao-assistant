"""Update manifest transport: every hop is checked before a socket would open."""
from email.message import Message
import io
import json
from pathlib import Path
import sys
import unittest
from unittest import mock
from urllib import request, response

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
from update_service import fetch_json, parse_release


ORIGIN = "https://api.xingchenmap.cn/updates/windows.json"
BODY = b'{"ok": true}'


class UpdateFetchTests(unittest.TestCase):
    def fetch(self, routes, url=ORIGIN):
        self.calls = []
        self.responses = []

        def transport(_handler, req):
            self.calls.append(req.full_url)
            target = routes.get(req.full_url)
            headers = Message()
            if target is not None:
                headers["Location"] = target
            result = response.addinfourl(io.BytesIO(b"" if target is not None else BODY), headers,
                                         req.full_url, 302 if target is not None else 200)
            self.responses.append(result)
            result.msg = "Found" if target is not None else "OK"
            return result

        with mock.patch.object(request.HTTPHandler, "http_open", transport), \
                mock.patch.object(request.HTTPSHandler, "https_open", transport), \
                mock.patch("socket.socket", side_effect=AssertionError("unexpected network")):
            return fetch_json(url)

    def test_cross_host_redirect_is_rejected_before_the_next_request(self):
        with self.assertRaisesRegex(ValueError, "重定向"):
            self.fetch({ORIGIN: "https://untrusted.invalid/collect"})
        self.assertEqual(self.calls, [ORIGIN])
        self.assertTrue(self.responses[0].closed)

    def test_every_redirect_hop_is_checked(self):
        second = "https://api.xingchenmap.cn/moved"
        with self.assertRaisesRegex(ValueError, "重定向"):
            self.fetch({ORIGIN: second, second: "http://api.xingchenmap.cn/plain"})
        self.assertEqual(self.calls, [ORIGIN, second])
        self.assertTrue(self.responses[-1].closed)

    def test_same_host_redirect_is_followed_and_read(self):
        second = "https://api.xingchenmap.cn/updates/windows/final.json"
        self.assertEqual(self.fetch({ORIGIN: second}), {"ok": True})
        self.assertEqual(self.calls, [ORIGIN, second])

    def test_userinfo_backslash_and_odd_port_never_open(self):
        for url in ("https://user:secret@api.xingchenmap.cn/updates/windows.json",
                    "https://evil.example\\@api.xingchenmap.cn/updates/windows.json",
                    "https://api.xingchenmap.cn:8443/updates/windows.json",
                    "https://api.xingchenmap.cn.evil.example/updates/windows.json",
                    "http://api.xingchenmap.cn/updates/windows.json"):
            with self.subTest(url=url):
                with self.assertRaisesRegex(ValueError, "不受信任"):
                    self.fetch({}, url=url)
                self.assertEqual(self.calls, [])

    def test_download_pages_drop_userinfo_and_backslash(self):
        hostile = dict(schemaVersion=1, platform="windows", version="1.2.3", versionCode=3,
                       releaseNotes="Fixture", publishedAt="2026-11-01",
                       downloadPageUrl="https://evil.example\\@pan.quark.cn/s/x",
                       ucDownloadPageUrl="https://user@drive.uc.cn/s/x")
        self.assertEqual(parse_release(hostile).pages, {})
        accepted = dict(hostile, downloadPageUrl="https://pan.quark.cn/s/ok",
                        ucDownloadPageUrl="https://drive.uc.cn/s/ok?public=1")
        self.assertEqual(parse_release(accepted).pages,
                         {"quark": "https://pan.quark.cn/s/ok", "uc": "https://drive.uc.cn/s/ok?public=1"})
        self.assertNotIn("evil.example", json.dumps(parse_release(hostile).pages))


if __name__ == "__main__":
    unittest.main()
