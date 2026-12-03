"""Ресурсы сборки в памяти: файл во временной распаковке пропал — подключения работают (fix-onefile-bundle-resources).

Временную распаковку PyInstaller ``_MEI…`` имитирует каталог ``tmp_path``:
SDK T-Invest читает сертификат через ``files("t_tech.invest.certs")``, тест
подменяет ``files`` в модуле каналов SDK на этот каталог и удаляет файл после
старта — как macOS 20.11.2026 у ПРОМ 9.0.0.
"""

import asyncio
import shutil
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.resources import files as real_files
from urllib import request

import grpc
import pytest
import requests
from requests.adapters import HTTPAdapter

from src import bundle_resources
from src.assembly import process
from src.assembly.process import ContourProcess
from src.bundle_resources import TINVEST_CERTS_PACKAGE, TINVEST_ROOT_CERT, MemoryCAAdapter
from t_tech.invest import channels as sdk_channels
from t_tech.invest import clients as sdk_clients

# Настоящий сертификат SDK с меткой: если SDK прочитает сертификат не через files(), байты не совпадут.
MARKER = b"\n# fix-onefile-bundle-resources: test copy\n"


@pytest.fixture
def meipass(tmp_path, monkeypatch):
    """Каталог сертификатов «распаковки» и ``files`` SDK, который читает из него."""
    certs = tmp_path / "_MEI_test" / "t_tech" / "invest" / "certs"
    certs.mkdir(parents=True)
    data = real_files(TINVEST_CERTS_PACKAGE).joinpath(TINVEST_ROOT_CERT).read_bytes() + MARKER
    (certs / TINVEST_ROOT_CERT).write_bytes(data)

    def frozen_files(package):
        return certs if package == TINVEST_CERTS_PACKAGE else real_files(package)

    monkeypatch.setattr(sdk_channels, "files", frozen_files)
    monkeypatch.delenv("SSL_TBANK_VERIFY", raising=False)
    return certs / TINVEST_ROOT_CERT, data


@pytest.fixture
def captured_roots(monkeypatch):
    """Корни, с которыми создаются учётные данные TLS gRPC."""
    seen = []
    original = grpc.ssl_channel_credentials

    def capture(root_certificates=None, *args, **kwargs):
        seen.append(root_certificates)
        return original(root_certificates, *args, **kwargs)

    monkeypatch.setattr(grpc, "ssl_channel_credentials", capture)
    return seen


class TestTinvestCertificate:
    def test_without_preload_new_channel_fails_after_file_removed(self, meipass):
        """Дефект ПРОМ 20.11: файла нет — каждое новое подключение SDK падает."""
        path, _ = meipass
        path.unlink()

        with pytest.raises(FileNotFoundError):
            sdk_channels.create_channel()

    def test_new_channel_works_after_file_removed(self, meipass, captured_roots):
        path, data = meipass
        bundle_resources.preload()
        path.unlink()

        channel = sdk_channels.create_channel()
        channel.close()

        assert captured_roots == [data]
        assert bundle_resources.tinvest_certificates()[TINVEST_ROOT_CERT] == data

    def test_sdk_client_path_after_file_removed(self, meipass, captured_roots):
        """Как ``Client``/``AsyncClient`` SDK: канал из ``clients.create_channel`` при каждом переподключении.

        Настоящий ``Client`` в тестах запрещён (conftest), поэтому — тот же вызов, что в его ``__init__``.
        """
        path, data = meipass
        bundle_resources.preload()
        path.unlink()

        sdk_clients.create_channel(target=None, options=None).close()

        async def async_client_channel():
            await sdk_clients.create_channel(target=None, force_async=True, options=None).close()

        asyncio.run(async_client_channel())

        assert captured_roots == [data, data]

    def test_whole_certs_directory_removed(self, meipass, captured_roots):
        path, data = meipass
        bundle_resources.preload()
        shutil.rmtree(path.parent)

        sdk_channels.create_channel().close()

        assert captured_roots == [data]

    def test_ssl_verify_off_is_untouched(self, meipass, captured_roots, monkeypatch):
        bundle_resources.preload()
        monkeypatch.setenv("SSL_TBANK_VERIFY", "false")

        sdk_channels.create_channel().close()

        assert captured_roots == [None]

    def test_missing_certificate_at_start_keeps_sdk_as_is(self, meipass):
        path, _ = meipass
        path.unlink()
        frozen_files = sdk_channels.files

        assert bundle_resources.install_tinvest_certificates() is False
        assert sdk_channels.files is frozen_files

    def test_preload_is_idempotent_and_reset_restores_sdk(self, meipass):
        frozen_files = sdk_channels.files
        bundle_resources.preload()
        patched = sdk_channels.files
        bundle_resources.preload()
        assert sdk_channels.files is patched and patched.original is frozen_files

        bundle_resources.reset_for_tests()

        assert sdk_channels.files is frozen_files

    def test_reinstall_reads_from_original_not_from_memory(self, meipass):
        path, data = meipass
        assert bundle_resources.install_tinvest_certificates()
        assert bundle_resources.install_tinvest_certificates()

        assert sdk_channels.files.original.__name__ == "frozen_files"
        assert bundle_resources.tinvest_certificates() == {TINVEST_ROOT_CERT: data}

    def test_other_packages_and_files_read_as_before(self, meipass):
        bundle_resources.preload()

        assert sdk_channels.files("t_tech.invest").joinpath("py.typed").is_file()
        with pytest.raises(FileNotFoundError):
            sdk_channels.files(TINVEST_CERTS_PACKAGE).joinpath("missing.pem").read_bytes()


class TestGrpcRoots:
    def test_finam_channels_use_roots_from_memory(self, captured_roots, monkeypatch):
        from src.broker_contour.finam import transport
        from src.finam import gateway

        monkeypatch.delenv(bundle_resources.GRPC_ROOTS_ENV, raising=False)
        bundle_resources.preload()
        roots = bundle_resources.grpc_root_certificates()

        gateway._secure_channel("localhost:1").close()
        transport._secure_channel("localhost:1").close()

        assert roots and b"BEGIN CERTIFICATE" in roots
        assert captured_roots == [roots, roots]

    def test_roots_file_from_environment_is_respected(self, monkeypatch):
        bundle_resources.preload()
        monkeypatch.setenv(bundle_resources.GRPC_ROOTS_ENV, "/etc/custom-roots.pem")

        assert bundle_resources.grpc_root_certificates() is None

    def test_before_preload_grpc_defaults(self, monkeypatch):
        monkeypatch.delenv(bundle_resources.GRPC_ROOTS_ENV, raising=False)

        assert bundle_resources.grpc_root_certificates() is None


def _openssl_certificate(directory):
    """Самоподписанный сертификат localhost; ``None`` — openssl недоступен."""
    openssl = shutil.which("openssl")
    if openssl is None:
        return None
    key, cert = directory / "key.pem", directory / "cert.pem"
    result = subprocess.run(
        [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
         "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost"],
        capture_output=True, timeout=60)
    return (key, cert) if result.returncode == 0 else None


@pytest.fixture
def https_server(tmp_path):
    pair = _openssl_certificate(tmp_path)
    if pair is None:
        pytest.skip("openssl недоступен для самоподписанного сертификата")
    key, cert = pair

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    try:
        server = HTTPServer(("127.0.0.1", 0), Handler)
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"https://localhost:{server.server_address[1]}", cert
    finally:
        server.shutdown()
        server.server_close()


class TestRequestsCertificates:
    def test_plain_requests_fails_when_certifi_file_removed(self, monkeypatch):
        """Дефект ПРОМ 20.11 (Telegram): ``requests`` проверяет файл certifi на каждом запросе."""
        monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", "/nonexistent/_MEI/certifi/cacert.pem")

        with pytest.raises(OSError, match="CA certificate bundle"):
            HTTPAdapter().cert_verify(object(), "https://telegram.invalid", True, None)

    def test_adapter_verifies_from_memory_without_file(self, https_server, monkeypatch):
        url, cert = https_server
        monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", "/nonexistent/_MEI/certifi/cacert.pem")
        with requests.Session() as session:
            session.mount("https://", MemoryCAAdapter(cert.read_text(encoding="ascii")))
            response = session.post(url + "/sendMessage", data={"text": "x"}, timeout=10)

        assert response.json() == {"ok": True}

    def test_adapter_still_rejects_unknown_server(self, https_server):
        """Проверка сервера не отключена: чужой сертификат не принимается."""
        url, _ = https_server
        ca = real_files("certifi").joinpath("cacert.pem").read_text(encoding="ascii")
        with requests.Session() as session:
            session.mount("https://", MemoryCAAdapter(ca))
            with pytest.raises(requests.exceptions.SSLError):
                session.post(url + "/sendMessage", timeout=10)

    def test_post_after_preload_uses_memory_and_survives_file_removal(self, https_server, monkeypatch):
        url, cert = https_server
        bundle_resources.preload()
        monkeypatch.setattr(bundle_resources, "_ca_bundle", cert.read_text(encoding="ascii"))
        monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", "/nonexistent/_MEI/certifi/cacert.pem")

        response = bundle_resources.post(url + "/sendMessage", data={"text": "x"}, timeout=10)

        assert response.json() == {"ok": True}

    def test_post_before_preload_is_plain_requests(self, monkeypatch):
        calls = []
        monkeypatch.setattr(requests, "post", lambda url, **kwargs: calls.append(url) or "ответ")

        assert bundle_resources.post("https://telegram.invalid/x", timeout=1) == "ответ"
        assert calls == ["https://telegram.invalid/x"]

    def test_explicit_verify_path_is_left_to_requests(self, monkeypatch):
        monkeypatch.setattr("requests.adapters.DEFAULT_CA_BUNDLE_PATH", "/nonexistent/cacert.pem")
        adapter = MemoryCAAdapter("PEM")

        with pytest.raises(OSError, match="invalid path: /nonexistent/custom.pem"):
            adapter.cert_verify(object(), "https://telegram.invalid", "/nonexistent/custom.pem", None)

    def test_preload_reads_certifi(self):
        bundle_resources.preload()

        assert "BEGIN CERTIFICATE" in (bundle_resources._ca_bundle or "")


class TestOpenApi:
    def test_served_from_memory_after_file_removed(self, tmp_path, monkeypatch):
        from src.data import export_api

        assert export_api._OPENAPI_TEXT and "openapi:" in export_api._OPENAPI_TEXT
        monkeypatch.setattr(export_api, "_OPENAPI", tmp_path / "missing" / "openapi.yaml")
        server = export_api.MarketDataExportServer(None, "fake-export-key", port=0)
        try:
            server.start()
        except PermissionError:
            pytest.skip("Песочница не разрешает открыть loopback-сокет")
        try:
            address, port = server.address
            with request.urlopen(f"http://{address}:{port}/openapi.yaml", timeout=5) as response:
                assert response.read().decode("utf-8") == export_api._OPENAPI_TEXT
        finally:
            server.close()

    def test_unreadable_at_start(self, tmp_path):
        from src.data import export_api

        assert export_api._read_openapi(tmp_path / "missing.yaml") is None


class TestContourOwnExtraction:
    def test_frozen_contour_starts_as_new_instance(self, monkeypatch):
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        seen = {}

        class Popen:
            pid = 4242

            def __init__(self, command, **kwargs):
                seen.update(kwargs)

            def wait(self, timeout=None):
                return 0

        child = ContourProcess("emulation", command=["robot", "--contour", "emulation"], popen=Popen)
        child.start()

        assert seen["env"][process.PYINSTALLER_RESET_ENV] == "1"
        assert seen["env"]["PATH"] == process.os.environ["PATH"]

    def test_source_run_inherits_environment(self, monkeypatch):
        monkeypatch.delattr(sys, "frozen", raising=False)
        seen = {}

        class Popen:
            pid = 4243

            def __init__(self, command, **kwargs):
                seen.update(kwargs)

            def wait(self, timeout=None):
                return 0

        ContourProcess("emulation", command=["python", "run.py"], popen=Popen).start()

        assert process.contour_environment() is None and "env" not in seen

    def test_stuck_contour_gets_sigterm_before_kill(self):
        """Загрузчик onefile передаёт SIGTERM процессу контура; SIGKILL — только если не помогло."""
        code = "import sys, time\nsys.stdin.close()\ntime.sleep(60)"
        child = ContourProcess("emulation", stop_timeout=0.5, command=[sys.executable, "-c", code])
        child.start()

        exit_code = child.stop()

        assert exit_code not in (0, None)
        if sys.platform != "win32":
            assert exit_code == -15


class TestTelegramChartWarmUp:
    def test_warm_up_renders(self):
        from src.notifier import telegram_chart

        assert telegram_chart.warm_up() is True

    def test_warm_up_failure_is_not_fatal(self, monkeypatch):
        from src.notifier import telegram_chart

        def broken(scene):
            raise FileNotFoundError("matplotlibrc")

        monkeypatch.setattr(telegram_chart, "render_png", broken)

        assert telegram_chart.warm_up() is False

    @pytest.mark.parametrize("frozen, expected", [(True, ["telegram-notifier"]), (False, [])])
    def test_worker_warms_up_only_in_frozen_build(self, tmp_path, monkeypatch, frozen, expected):
        from src.notifier import telegram

        if frozen:
            monkeypatch.setattr(sys, "frozen", True, raising=False)
        else:
            monkeypatch.delattr(sys, "frozen", raising=False)
        threads = []
        warmed = threading.Event()

        def warm_up():
            threads.append(threading.current_thread().name)
            warmed.set()
            return True

        monkeypatch.setattr(telegram, "warm_up", warm_up)
        channel = telegram.TelegramChannel(bot_token="fake-bot-token", channel_id="chat",
                                           cloudflare_url="https://example.test",
                                           delivery_path=tmp_path / "telegram_delivery.sqlite3")
        try:
            warmed.wait(2.0 if frozen else 0.3)
        finally:
            channel.close(timeout=2.0)

        assert threads == expected
