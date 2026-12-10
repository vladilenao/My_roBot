"""Ресурсы сборки, нужные после старта, — в памяти процесса (fix-onefile-bundle-resources).

Сборка PyInstaller onefile при каждом запуске распаковывает данные во
временный каталог ``_MEI…`` (``$TMPDIR`` на macOS, ``%TEMP%`` на Windows).
Система чистит такие каталоги: macOS удаляет файлы, к которым не обращались
около трёх суток. 20.11.2026 у ПРОМ 9.0.0 так пропали сертификат T-Invest
(каждое новое подключение к брокеру — ``FileNotFoundError``) и набор
корневых сертификатов ``certifi`` (Telegram — ``OSError``). Загруженные
библиотеки и открытые файлы остались.

Поэтому всё, что сетевые подключения читают из сборки, процесс читает один
раз при старте, пока распаковка свежая, и дальше берёт из памяти:

- корневой сертификат T-Invest — SDK ``t_tech`` читает его при создании
  каждого канала (``t_tech.invest.channels.create_channel``);
- корневые сертификаты gRPC (``grpc/_cython/_credentials/roots.pem``) —
  каналы Финама;
- набор ``certifi`` — запросы ``requests`` (Telegram): адаптер передаёт
  сертификаты в urllib3 строкой, а не путём к файлу.

``preload()`` вызывается в ``run.main`` до любых подключений и в ядре, и в
процессе контура. Повторный вызов ничего не перечитывает.
"""

from __future__ import annotations

import os
import pkgutil
import threading
from importlib.resources import files as _resource_files

from requests.adapters import HTTPAdapter

from src.logging_setup import get_logger

log = get_logger(__name__)

TINVEST_CERTS_PACKAGE = "t_tech.invest.certs"
TINVEST_ROOT_CERT = "RussianTrustedRootCA.pem"
GRPC_ROOTS_RESOURCE = ("grpc", "_cython/_credentials/roots.pem")
# gRPC читает файл из этой переменной раньше своего roots.pem — заданную снаружи настройку не подменяем.
GRPC_ROOTS_ENV = "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH"

_lock = threading.Lock()
_loaded = False
_tinvest_certs: dict[str, bytes] = {}
_patched_channels = None
_grpc_roots: bytes | None = None
_ca_bundle: str | None = None


class _MemoryResource:
    """Файл ресурса из памяти: то, что SDK вызывает у ``files(...).joinpath(...)``."""

    def __init__(self, name: str, data: bytes) -> None:
        self.name = name
        self._data = data

    def read_bytes(self) -> bytes:
        return self._data

    def read_text(self, encoding: str = "utf-8", errors: str = "strict") -> str:
        return self._data.decode(encoding, errors)

    def is_file(self) -> bool:
        return True

    def is_dir(self) -> bool:
        return False


class _MemoryPackage:
    """Каталог пакета: известные файлы — из памяти, остальное — с диска как раньше."""

    def __init__(self, package: str, resources: dict[str, bytes], original) -> None:
        self._package = package
        self._resources = resources
        self._original = original

    def joinpath(self, *names: str):
        name = "/".join(names)
        if name in self._resources:
            return _MemoryResource(name, self._resources[name])
        return self._original(self._package).joinpath(*names)

    __truediv__ = joinpath


class _MemoryFiles:
    """Замена ``importlib.resources.files`` в модуле каналов SDK."""

    def __init__(self, original, packages: dict[str, dict[str, bytes]]) -> None:
        self.original = original
        self._packages = packages

    def __call__(self, package):
        resources = self._packages.get(package) if isinstance(package, str) else None
        if resources is None:
            return self.original(package)
        return _MemoryPackage(package, resources, self.original)


def _read_tinvest_certs(files) -> dict[str, bytes]:
    root = files(TINVEST_CERTS_PACKAGE)
    names = {TINVEST_ROOT_CERT}
    try:
        names.update(entry.name for entry in root.iterdir() if entry.name.endswith(".pem"))
    except OSError:
        pass
    certs = {}
    for name in sorted(names):
        try:
            certs[name] = root.joinpath(name).read_bytes()
        except OSError:
            continue
    return certs


def install_tinvest_certificates(channels=None) -> bool:
    """Сертификаты SDK T-Invest — в память, каналы SDK берут их оттуда.

    ``channels`` — модуль ``t_tech.invest.channels`` (в тестах — подмена).
    ``False`` — сертификат не прочитан: SDK остаётся как был и читает файл сам.
    """
    global _tinvest_certs, _patched_channels
    if channels is None:
        from t_tech.invest import channels
    current = getattr(channels, "files", None)
    if current is None:
        log.warning("SDK T-Invest не читает сертификат через files(): закрепление в памяти пропущено")
        return False
    original = current.original if isinstance(current, _MemoryFiles) else current
    certs = _read_tinvest_certs(original)
    if TINVEST_ROOT_CERT not in certs:
        log.error("Сертификат T-Invest %s не прочитан из сборки: подключения к брокеру будут читать файл",
                  TINVEST_ROOT_CERT)
        return False
    channels.files = _MemoryFiles(original, {TINVEST_CERTS_PACKAGE: certs})
    _tinvest_certs = certs
    _patched_channels = channels
    return True


def _read_grpc_roots() -> bytes | None:
    try:
        return pkgutil.get_data(*GRPC_ROOTS_RESOURCE)
    except OSError:
        return None


def _read_ca_bundle() -> str | None:
    try:
        return _resource_files("certifi").joinpath("cacert.pem").read_text(encoding="ascii")
    except (ModuleNotFoundError, OSError, UnicodeDecodeError):
        return None


def preload(*, channels=None) -> None:
    """Прочитать ресурсы сборки в память; вызывается при старте процесса."""
    global _loaded, _grpc_roots, _ca_bundle
    with _lock:
        if _loaded:
            return
        install_tinvest_certificates(channels)
        _grpc_roots = _read_grpc_roots()
        if _grpc_roots is None:
            log.warning("Корневые сертификаты gRPC не прочитаны из сборки: Финам возьмёт их из файла")
        _ca_bundle = _read_ca_bundle()
        if _ca_bundle is None:
            log.warning("Набор сертификатов certifi не прочитан из сборки: HTTPS-запросы возьмут его из файла")
        _loaded = True


def reset_for_tests() -> None:
    """Сбросить прочитанное и вернуть SDK его ``files`` (только тесты)."""
    global _loaded, _tinvest_certs, _patched_channels, _grpc_roots, _ca_bundle
    with _lock:
        current = getattr(_patched_channels, "files", None)
        if isinstance(current, _MemoryFiles):
            _patched_channels.files = current.original
        _patched_channels = None
        _loaded = False
        _tinvest_certs = {}
        _grpc_roots = None
        _ca_bundle = None


def grpc_root_certificates() -> bytes | None:
    """Корни для ``grpc.ssl_channel_credentials``; ``None`` — поведение gRPC по умолчанию."""
    if os.environ.get(GRPC_ROOTS_ENV):
        return None
    return _grpc_roots


def grpc_ssl_credentials():
    """Учётные данные TLS gRPC с корнями из памяти (каналы Финама)."""
    import grpc

    return grpc.ssl_channel_credentials(root_certificates=grpc_root_certificates())


class MemoryCAAdapter(HTTPAdapter):
    """Адаптер ``requests``: проверка сервера по сертификатам из памяти, без файла на диске.

    ``requests`` при каждом запросе проверяет, что файл ``certifi`` существует,
    и передаёт urllib3 путь к нему. Адаптер передаёт тот же набор строкой
    (``ca_cert_data``). Явный ``verify`` (путь, ``False``) и клиентский
    сертификат обрабатываются как в ``HTTPAdapter``.
    """

    def __init__(self, ca_pem: str, **kwargs) -> None:
        self._ca_pem = ca_pem
        super().__init__(**kwargs)

    def build_connection_pool_key_attributes(self, request, verify, cert=None):
        host_params, pool_kwargs = super().build_connection_pool_key_attributes(request, verify, cert)
        if verify is True and cert is None:
            pool_kwargs["ca_cert_data"] = self._ca_pem
        return host_params, pool_kwargs

    def cert_verify(self, conn, url, verify, cert) -> None:
        if verify is not True or cert is not None or not url.lower().startswith("https"):
            super().cert_verify(conn, url, verify, cert)
            return
        conn.cert_reqs = "CERT_REQUIRED"
        conn.ca_certs = None
        conn.ca_cert_dir = None
        conn.ca_cert_data = self._ca_pem


def tinvest_certificates() -> dict[str, bytes]:
    """Прочитанные при старте сертификаты SDK T-Invest (имя файла → байты)."""
    return dict(_tinvest_certs)


def https_session():
    """Сессия ``requests``: сертификаты из памяти, если прочитаны при старте, иначе — как обычно."""
    import requests

    session = requests.Session()
    if _ca_bundle is not None:
        session.mount("https://", MemoryCAAdapter(_ca_bundle))
    return session


def post(url, **kwargs):
    """``requests.post`` с сертификатами из памяти; до ``preload()`` — сам ``requests.post``."""
    import requests

    if _ca_bundle is None:
        return requests.post(url, **kwargs)
    with https_session() as session:
        return session.post(url, **kwargs)
