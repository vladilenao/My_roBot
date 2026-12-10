import pytest


def pytest_addoption(parser):
    parser.addoption(
        "--update-snapshots",
        action="store_true",
        default=False,
        help="Перезаписать эталонные файлы expected_signals.csv текущим поведением конвейера вместо сверки.",
    )


class _OfflineRedis:
    """Redis недоступен: тесты не ходят в настоящий поток cluster.events."""

    def __getattr__(self, name):
        def fail(*args, **kwargs):
            raise ConnectionError("Redis отключён в тестах")

        return fail


@pytest.fixture(autouse=True)
def _offline_cluster_redis(monkeypatch):
    """Кластерный фильтр в тестах прогона не читает локальный Redis разработчика."""
    monkeypatch.setattr("src.assembly.core._cluster_redis", lambda: _OfflineRedis())


@pytest.fixture(autouse=True)
def _no_real_local_api_keys(monkeypatch):
    """Ключи локального API из .env разработчика в тестах не используются.

    Тест, которому нужен ключ, подставляет заведомо поддельное значение сам;
    так настоящий ключ не попадёт в сравнение и в вывод упавшего теста.
    """
    for target in ("run.ROBOT_CONTROL_TOKEN", "src.assembly.core.ROBOT_CONTROL_TOKEN",
                   "src.assembly.core.MARKET_DATA_EXPORT_TOKEN"):
        monkeypatch.setattr(target, None)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_broker_sdk: тест сам создаёт настоящий Client SDK брокера (без сети и токена); "
        "запрет sentry_sdk.init при этом остаётся",
    )


def _forbidden(what: str):
    def fail(*args, **kwargs):
        pytest.fail(
            f"{what} в тестах запрещён: подменяйте src.api.client.Client "
            "или передавайте свой ClientProvider",
            pytrace=False,
        )

    return fail


@pytest.fixture(autouse=True)
def _no_real_broker_client(request, monkeypatch):
    """Тесты не открывают клиент брокера и не включают его Sentry.

    Настоящий ``Client`` получил бы токен из ``.env`` и канал к боевому адресу,
    а его ``__enter__`` включил бы Sentry T-Bank на весь процесс pytest.
    ``pytest.fail`` — не ``Exception``, его не погасит ``except Exception`` кода.
    """
    import sentry_sdk
    from t_tech.invest import clients

    monkeypatch.setattr(sentry_sdk, "init", _forbidden("sentry_sdk.init (телеметрия SDK брокера)"))
    if request.node.get_closest_marker("real_broker_sdk") is None:
        monkeypatch.setattr(clients.Client, "__init__", _forbidden("Настоящий Client SDK брокера"))
        monkeypatch.setattr(clients.AsyncClient, "__init__", _forbidden("Настоящий AsyncClient SDK брокера"))


@pytest.fixture(autouse=True)
def _bundle_resources_reset():
    """``run.main`` читает ресурсы сборки в память и подменяет чтение сертификата SDK; после теста — как было."""
    yield
    from src import bundle_resources

    bundle_resources.reset_for_tests()


@pytest.fixture(autouse=True)
def _fresh_process_catalog(monkeypatch):
    """Снимок справочника процесса ``run.py`` (add-binding-catalog-store) не переходит из теста в тест:
    вход робота или контура ставит его глобально, а тесты зовут их в одном процессе."""
    monkeypatch.setattr("run._CATALOG", None)
