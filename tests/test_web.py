"""Web tools: HTML extraction, SSRF guard, and a local fetch."""

from __future__ import annotations

import gzip
import os
import socket
import tempfile
import threading
import unittest
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from heads.config import Config
from heads.permissions import PermissionPolicy
from heads.session import Session
from heads.tools import ToolContext, default_registry
from heads.tools import web as web_module
from heads.tools.web import html_to_text, parse_ddg_results, validate_url, web_tools

PAGE = """<!doctype html>
<html><head><title>Heads Test Page</title>
<style>.hidden { display: none; }</style>
<script>window.evil = "ignore me";</script>
</head>
<body>
<h1>Welcome</h1>
<p>Readable body text.</p>
<script>alert('nope')</script>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002
        pass

    def do_GET(self):
        body = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class WebToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cwd = self.root / "repo"
        self.home = self.root / "home"
        self.cwd.mkdir()
        self.home.mkdir()
        self.env = patch.dict(os.environ, {"HEADS_HOME": str(self.home)}, clear=False)
        self.env.start()
        self.config = Config.load(self.cwd)
        self.config.raw.setdefault("web", {})["allow_local"] = True
        self.session = Session.create(self.cwd, "fake", "model")
        self.policy = PermissionPolicy(self.cwd, "auto")
        self.ctx = ToolContext(self.cwd, self.config, self.session, self.policy)
        self.registry = default_registry(self.config)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_html_to_text_drops_scripts_and_styles(self):
        title, text = html_to_text(PAGE)
        self.assertEqual(title, "Heads Test Page")
        self.assertIn("Welcome", text)
        self.assertIn("Readable body text.", text)
        self.assertNotIn("window.evil", text)
        self.assertNotIn("display: none", text)

    def test_parse_ddg_results(self):
        markup = """
        <a class="result__a" href="https://example.test/docs">Example <b>Docs</b></a>
        <a class="result__snippet">A useful snippet.</a>
        <a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fother.test%2F">Other</a>
        <a class="result__snippet">Second snippet.</a>
        """
        rows = parse_ddg_results(markup, 5)
        self.assertEqual(rows[0], ("Example Docs", "https://example.test/docs", "A useful snippet."))
        self.assertEqual(rows[1][1], "https://other.test/")

    def test_ssrf_guard(self):
        with self.assertRaises(ValueError):
            validate_url("http://127.0.0.1/secret")
        with self.assertRaises(ValueError):
            validate_url("file:///etc/passwd")
        self.assertEqual(validate_url("http://127.0.0.1/ok", allow_local=True), "http://127.0.0.1/ok")

    def test_fetch_local_page(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = httpd.server_address[:2]
            result = self.registry.run("web_fetch", {"url": f"http://{host}:{port}/page"}, self.ctx)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=2)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("Heads Test Page", result.text)
        self.assertIn("Readable body text.", result.text)
        self.assertNotIn("window.evil", result.text)

    def test_connect_time_check_blocks_rebinding(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        with patch.object(web_module.socket, "getaddrinfo", return_value=infos):
            with self.assertRaises(ValueError):
                web_module._connect_checked("rebind.test", 80, 5, False)

    def test_decompression_is_capped(self):
        compressed = gzip.compress(b"x" * 100_000)
        output, capped = web_module._inflate_limited(compressed, 16 + zlib.MAX_WBITS, 1000)
        self.assertTrue(capped)
        self.assertEqual(len(output), 1000)

    def test_allow_domains_blocks_other_hosts(self):
        self.config.raw["web"]["allow_local"] = True
        self.config.raw["web"]["allow_domains"] = ["example.org"]
        result = self.registry.run("web_fetch", {"url": "https://python.org/"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("not in web.allow_domains", result.text)

    def test_web_can_be_disabled(self):
        self.config.raw["web"]["enabled"] = False
        self.assertEqual(web_tools(self.config), [])
        result = self.registry.run("web_fetch", {"url": "https://example.test"}, self.ctx)
        self.assertTrue(result.is_error)
        self.assertIn("disabled", result.text)


class AllowDomainTests(unittest.TestCase):
    def test_exact_host_and_subdomain_match(self):
        allowed = ["python.org"]
        self.assertEqual(validate_url("https://python.org/3/", False, allowed), "https://python.org/3/")
        self.assertEqual(
            validate_url("https://docs.python.org/3/", False, allowed),
            "https://docs.python.org/3/",
        )

    def test_lookalike_and_other_hosts_are_refused(self):
        allowed = ["python.org"]
        for url in ("https://evil.com/", "https://python.org.evil.com/", "https://notpython.org/"):
            with self.assertRaises(ValueError):
                validate_url(url, False, allowed)

    def test_empty_allowlist_allows_any_host(self):
        self.assertEqual(validate_url("https://example.com/", False, []), "https://example.com/")


if __name__ == "__main__":
    unittest.main()
