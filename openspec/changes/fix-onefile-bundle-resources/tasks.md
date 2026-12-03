## 1. Ресурсы сборки в памяти

- [x] 1.1 `src/bundle_resources.py`: `preload()` — сертификаты T-Invest (подмена `files` в `t_tech.invest.channels` для пакета `t_tech.invest.certs`), корни gRPC, набор `certifi`; `MemoryCAAdapter` и `post()` для `requests`; `reset_for_tests()`.
- [x] 1.2 `run.py::main`: `bundle_resources.preload()` до первых подключений (ядро и `--contour`).
- [x] 1.3 Финам: `src/finam/gateway.py`, `src/broker_contour/finam/transport.py` — `grpc_ssl_credentials()` с корнями из памяти.
- [x] 1.4 Telegram: `src/notifier/telegram_transport.py` — `bundle_resources.post` вместо `requests.post`.
- [x] 1.5 `src/data/export_api.py`: `openapi.yaml` читается при импорте, `/openapi.yaml` — из памяти.

## 2. Процессы контуров и графики

- [x] 2.1 `src/assembly/process.py`: в сборке процесс контура — с `PYINSTALLER_RESET_ENVIRONMENT=1` (своя распаковка); `ContourProcess.stop` после тайм-аута — SIGTERM, через 5 с SIGKILL.
- [x] 2.2 `src/notifier/telegram_chart.py::warm_up`, вызов в потоке `telegram-notifier` в сборке.

## 3. Проверки

- [x] 3.1 `tests/unit/test_bundle_resources.py`: файл сертификата удалён после старта — новый канал SDK (как в `Client`/`AsyncClient`) создаётся с сертификатом из памяти; без `preload` — `FileNotFoundError`; корни Финама; HTTPS-запрос к локальному серверу с удалённым `certifi` проходит, чужой сертификат отклоняется; `/openapi.yaml` после удаления файла; окружение контура в сборке; SIGTERM зависшему контуру; прогрев графиков только в сборке. `tests/conftest.py` возвращает состояние после каждого теста. Полный `pytest` и `ruff check src tests run.py`.
  Сделано 03.12.2026: полный `pytest` — 4511 passed, `ruff` чист, `openspec validate --strict` проходит. На прежнем коде тесты моделируют дефект ПРОМ: без `preload` новый канал SDK — `FileNotFoundError`, `HTTPAdapter` без файла certifi — `OSError`.
- [ ] 3.2 Ручная проверка на собранной копии (не ПРОМ): собрать `scripts.build_distribution` в отдельную папку, запустить с тестовыми настройками на порту, отличном от 8101 и 8102, дождаться контура эмуляции и свечей. Затем у работающих процессов:
  - найти распаковку (`lsof -p <pid> | grep _MEI`), удалить `t_tech/invest/certs/RussianTrustedRootCA.pem` → в течение суток свечи продолжают идти, в журнале нет `RussianTrustedRootCA.pem`, переподключение потока (`stream_fallback`) проходит;
  - удалить все файлы распаковки ядра, кроме открытых процессом (`lsof`), как сделал macOS 20.11 → свечи идут, Telegram отправляет сообщение с графиком, `/openapi.yaml` отвечает 200;
  - запустить из UI прогон истории или перезапустить контур → у процесса контура своя новая распаковка (`lsof`), прогон стартует и получает свечи;
  - остановить робота → распаковки ядра и контура удалены.
- [ ] 3.3 Windows-сборка из CI: запуск, старт контура эмуляции, у процесса контура своя распаковка в `%TEMP%`, удаление `RussianTrustedRootCA.pem` из распаковки ядра не останавливает свечи.

Ход вне сборки: 03.12, тестовый робот 8102 из исходников на 88fa999 (`feature/finam-compare` + эта ветка), запущен в 15:35 МСК. `preload` в ядре и контурах прошёл: подключения к Т-Инвест (ядро, «Счёт», песочница) и Финаму работают, Telegram из каждого контура отправил сообщение (адаптер с сертификатами из памяти), строк `No such file`/SSL в журналах нет. 3.2 и 3.3 (собранная копия) этим не закрываются.
