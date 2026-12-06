import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import tkinter as tk
import unittest
from tk_cleanup import release_tk_fixture
from unittest.mock import patch

from quota_guard.gateway import ASSETS, DEPLOY_FOLDER, GatewayConfig, check_health, export_deployment, web_address
from quota_guard.gateway_ui import GatewayPanel


@contextmanager
def fixture_server():
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_GET(self):
            requests.append((self.path, self.headers.get('Authorization'), self.headers.get('Cookie')))
            if self.path == '/redirect/health':
                self.send_response(302)
                self.send_header('Location', '/another-host')
                self.end_headers()
                return
            payload = b'{"status":"ok","version":"fixture"}' if self.path == '/team/health' else b'<html>login</html>'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)
    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield 'http://127.0.0.1:' + str(server.server_port), requests
        finally:
            server.shutdown()
            thread.join(2)


class GatewayTests(unittest.TestCase):
    def test_config_roundtrip_with_separate_admin_and_proxy_prefix(self):
        with TemporaryDirectory() as folder:
            home = Path(folder)
            self.assertEqual(GatewayConfig.load(home).proxy, 'http://127.0.0.1:5000')
            self.assertEqual(list(home.iterdir()), [])
            saved = GatewayConfig('https://proxy.example/team/', 'https://admin.example/panel')
            saved.save(home)
            self.assertEqual(saved, GatewayConfig.load(home))
            self.assertEqual(saved.proxy, 'https://proxy.example/team')

    def test_url_rejects_secrets_scripts_and_invalid_ports(self):
        for value in ['https://user:password@example.com', 'file:///tmp/private',
                      'javascript:alert(1)', 'https://example/?password=value', 'https://example#code',
                      'http://example:99999','http://example:bad', 'https://bad\\host.example']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                web_address(value)
        self.assertEqual(web_address('http://[::1]:5000/'), 'http://[::1]:5000')

    def test_probe_gets_only_checked_health_route_without_login_or_redirects(self):
        with fixture_server() as (address, requests):
            self.assertTrue(check_health(address + '/team')[0])
            self.assertFalse(check_health(address + '/other')[0])
            self.assertFalse(check_health(address + '/redirect')[0])
        self.assertEqual(requests, [(p, None, None) for p in ('/team/health', '/other/health', '/redirect/health')])

    def test_export_preserves_license_and_existing_instance(self):
        with TemporaryDirectory() as directory:
            parent = Path(directory)
            folder = export_deployment(parent)
            self.assertEqual(folder.name, DEPLOY_FOLDER)
            self.assertEqual((folder/'LICENSE').read_bytes(), (ASSETS/'LICENSE').read_bytes())
            self.assertTrue((folder/'启动本机网关.cmd').is_file())
            config = json.loads((folder/'config.json').read_text())
            self.assertEqual((config['admin_host'], config['proxy_host']), ('127.0.0.1', '127.0.0.1'))
            self.assertFalse(config['background']['enabled'])
            self.assertNotIn('fonts.googleapis.com', (folder/'app/templates/login.html').read_text(encoding='utf-8'))
            (folder/'keys.db').write_bytes(b'fixture existing data')
            with self.assertRaises(FileExistsError):
                export_deployment(parent)
            self.assertEqual((folder/'keys.db').read_bytes(), b'fixture existing data')
            with TemporaryDirectory() as other:
                fake = Path(other)
                (fake/'upstream.zip').write_bytes(b'bad test archive')
                with patch('quota_guard.gateway.ASSETS', fake), self.assertRaises(ValueError):
                    export_deployment(fake)
                self.assertFalse((fake/DEPLOY_FOLDER).exists())

    def test_tab_is_idle_until_requested_and_opens_chosen_admin(self):
        self.addCleanup(release_tk_fixture, self)
        with TemporaryDirectory() as folder, fixture_server() as (address, requests):
            root = tk.Tk()
            root.withdraw()
            try:
                panel = GatewayPanel(root, home_folder=Path(folder))
                root.update()
                self.assertEqual(requests, [])
                self.assertEqual([panel.views.tab(tab, 'text') for tab in panel.views.tabs()],
                                 ['连接已有网关', '本机部署'])
                panel.views.select(1)
                root.update()
                self.assertEqual(requests, [])
                panel.views.select(0)
                panel.proxy.set(address + '/team')
                panel.admin.set(address + '/control')
                panel.save.invoke()
                panel.health.invoke()
                deadline = time.monotonic() + 3
                while '在线' not in panel.status.get() and time.monotonic() < deadline:
                    root.update()
                    time.sleep(.02)
                self.assertIn('在线', panel.status.get())
                self.assertEqual(requests, [('/team/health', None, None)])
                with patch('quota_guard.gateway_ui.webbrowser.open_new_tab', return_value=True) as browse:
                    panel.open.invoke()
                    browse.assert_called_once_with(address + '/control')
                self.assertEqual(GatewayConfig.load(Path(folder)).proxy, address + '/team')
                panel.destroy()
            finally:
                root.destroy()


if __name__ == '__main__':
    unittest.main()
