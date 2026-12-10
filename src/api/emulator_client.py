"""Клиент локального Historical Broker API Emulator.

Адаптер отдаёт ровно ту поверхность атрибутов, которую читает контур робота
(загрузчик свечей, поиск инструмента, выбор инструментов), поэтому в контуре
нет ветвлений по типу источника данных. Сетевой код остаётся здесь: адрес,
таймауты и разбор ошибок эмулятора; повтор запросов — в ``src/api/retry.py``.
"""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from urllib import error as urlerror
from urllib import parse, request
from urllib.error import HTTPError

from t_tech.invest import schemas
from t_tech.invest.schemas import CandleInterval, InstrumentStatus, Quotation

from src.api.client import ClientProvider
from src.config import HISTORICAL_API_URL
from src.data.timeutil import to_aware_utc, to_naive
from src.logging_setup import get_logger
from src.instruments.futures import FuturesCard

log = get_logger(__name__)

_INTERVALS = {
    CandleInterval.CANDLE_INTERVAL_1_MIN: "1m",
    CandleInterval.CANDLE_INTERVAL_5_MIN: "5m",
    CandleInterval.CANDLE_INTERVAL_15_MIN: "15m",
    CandleInterval.CANDLE_INTERVAL_30_MIN: "30m",
    CandleInterval.CANDLE_INTERVAL_HOUR: "1h",
    CandleInterval.CANDLE_INTERVAL_4_HOUR: "4h",
    CandleInterval.CANDLE_INTERVAL_DAY: "1d",
    CandleInterval.CANDLE_INTERVAL_WEEK: "1w",
    CandleInterval.CANDLE_INTERVAL_MONTH: "1M",
}

# Потолок свечей в одной странице: максимум эмулятора — меньше страниц на 1m.
_CANDLES_PAGE_LIMIT = 200_000
# Кластерные бары: максимум страницы эмулятора (КБ4, docs/openapi.yaml).
_CLUSTER_BARS_PAGE_LIMIT = 200_000
_SYNC_TIMEOUT = 300.0

class EmulatorError(RuntimeError):
    """Ошибка локального эмулятора исторических данных."""

    def __init__(self, code: str, message: str, status: int | None = None) -> None:
        super().__init__(f"{code}: {message}" if code else message)
        self.code = code
        self.message = message
        self.status = status


def _quotation(value) -> Quotation:
    """Разбирает цену эмулятора в `units`/`nano` — как у SDK."""
    if value is None:
        return Quotation(units=0, nano=0)
    amount = Decimal(str(value))
    units = int(amount)
    nano = int(round((amount - units) * 1_000_000_000))
    if nano >= 1_000_000_000:
        units += 1
        nano -= 1_000_000_000
    return Quotation(units=units, nano=nano)


def _candle_time(value) -> datetime:
    """Время бара эмулятора (naive UTC) как tz-aware UTC, как отдаёт SDK."""
    if isinstance(value, str):
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        moment = datetime.fromisoformat(str(value))
    return to_aware_utc(moment).to_pydatetime()


def _bounds(moment) -> str:
    return to_naive(moment).strftime("%Y-%m-%d %H:%M:%S")


def _expiration(value) -> datetime | None:
    """Дата экспирации карточки (ISO 8601 со смещением) как aware-время.

    Пустое или отсутствующее значение — это «экспирации нет», а не текущая
    дата: подстановка даты заблокировала бы вход по любому контракту без
    экспирации как по просроченному. Нераспознанный формат тоже трактуется
    как отсутствие экспирации и попадает в лог.
    """
    if value is None or value == "":
        return None
    try:
        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return datetime.fromisoformat(str(value))
    except ValueError:
        log.warning("Эмулятор: не разобрана дата экспирации %r, считаем её отсутствующей", value)
        return None


class HistoricalInstruments:
    """Каталог инструментов эмулятора с той же поверхностью, что у SDK."""

    def __init__(self, client: HistoricalClient) -> None:
        self._client = client

    def shares(self, *, instrument_status=InstrumentStatus.INSTRUMENT_STATUS_UNSPECIFIED, **_kw):
        return schemas.SharesResponse(
            instruments=self._client._catalog("share", schemas.Share)
        )

    def futures(self, *, instrument_status=InstrumentStatus.INSTRUMENT_STATUS_UNSPECIFIED, **_kw):
        return schemas.FuturesResponse(
            instruments=self._client._catalog("future", schemas.Future)
        )

    def etfs(self, *, instrument_status=InstrumentStatus.INSTRUMENT_STATUS_UNSPECIFIED, **_kw):
        return schemas.EtfsResponse(
            instruments=self._client._catalog("etf", schemas.Etf)
        )

    def currencies(self, *, instrument_status=InstrumentStatus.INSTRUMENT_STATUS_UNSPECIFIED, **_kw):
        return schemas.CurrenciesResponse(
            instruments=self._client._catalog("currency", schemas.Currency)
        )

    def get_futures_margin(self, *, figi: str = "", instrument_id: str = ""):
        """ГО контракта из карточки инструмента.

        Поля маржи и стоимости шага эмулятор отдаёт в карточке; при их
        отсутствии деградация предсказуема: стоимость шага берётся из шага
        цены, ГО — ноль, что система трактует как «обеспечения нет».
        """
        found = self._client._find_instrument(figi=figi, instrument_id=instrument_id)
        step = _quotation(found.get("min_price_increment"))
        step_amount = found.get("min_price_increment_amount")
        return schemas.GetFuturesMarginResponse(
            min_price_increment=step,
            min_price_increment_amount=_quotation(
                step_amount if step_amount is not None else found.get("min_price_increment")
            ),
            initial_margin_on_buy=_quotation(found.get("initial_margin_on_buy")),
            initial_margin_on_sell=_quotation(found.get("initial_margin_on_sell")),
        )


class HistoricalClient:
    """Источник исторических данных вместо Tinkoff Invest API.

    Отвечает теми же объектами `t_tech.invest.schemas`, поэтому загрузчик
    свечей и поиск инструмента работают без изменений.
    """

    def __init__(
        self, base_url: str | None = None, *, timeout: float = 60.0,
        snapshot_generation: int | None = None,
    ) -> None:
        self._base_url = (base_url or HISTORICAL_API_URL).rstrip("/")
        self._timeout = timeout
        self._snapshot_generation = snapshot_generation
        self.instruments = HistoricalInstruments(self)
        self._closed = False

    @property
    def base_url(self) -> str:
        return self._base_url

    def __enter__(self) -> HistoricalClient:
        self._closed = False
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False

    def close(self) -> None:
        self._closed = True

    def ping(self) -> dict:
        """Проверка живости источника: ``GET /health``."""
        return self._get("/health")

    def futures_catalog(self) -> tuple[FuturesCard, ...]:
        """Полный legacy-каталог: страница ровно limit не доказывает конец."""
        rows = []
        offset = 0
        while True:
            page = self._get("/api/v1/instruments", {
                "instrument_type": "future", "limit": 5000, "offset": offset,
            })
            if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
                raise EmulatorError("INVALID_RESPONSE", "Некорректный каталог фьючерсов")
            rows.extend(page)
            if len(page) < 5000:
                break
            offset += len(page)
        return tuple(FuturesCard.from_row(row) for row in rows)

    def sync_market_data(self) -> dict:
        """Проверить импорт My Robot перед историческим прогоном."""
        url = f"{self._base_url}/api/v1/market-import/sync"
        try:
            post = request.Request(url, data=b"", method="POST")
            with request.urlopen(post, timeout=self._timeout) as response:
                result = json.load(response)
        except HTTPError as exc:
            raise self._error(exc) from exc
        except urlerror.URLError as exc:
            raise EmulatorError("SOURCE_UNAVAILABLE", f"Эмулятор недоступен: {exc.reason}") from exc
        except TimeoutError as exc:
            raise EmulatorError(
                "SOURCE_TIMEOUT", f"Эмулятор не ответил за {self._timeout:g}s"
            ) from exc
        except OSError as exc:
            raise EmulatorError("SOURCE_UNAVAILABLE", f"Сбой связи с эмулятором: {exc}") from exc
        except ValueError as exc:
            raise EmulatorError("INVALID_RESPONSE", "Эмулятор вернул некорректный JSON") from exc
        if not isinstance(result, dict):
            raise EmulatorError("INVALID_RESPONSE", "Эмулятор не вернул объект JSON")
        return result

    def coverage(self, *, instrument_id: str, timeframe: str, from_=None, to=None) -> dict:
        """Границы и число свечей пары «инструмент × интервал» без выгрузки свечей.

        Один счётный запрос ``GET /api/v1/coverage``: эмулятор отвечает, сколько
        свечей реально сохранено в диапазоне и где начинается и заканчивается
        история. Заменяет сплошное чтение диапазона на стороне робота.
        """
        params = {"instrument_id": instrument_id, "interval": timeframe}
        if self._snapshot_generation is not None:
            params["snapshot_generation"] = self._snapshot_generation
        if from_ is not None:
            params["from"] = _bounds(from_)
        if to is not None:
            params["to"] = _bounds(to)
        return self._get("/api/v1/coverage", params)

    def trading_schedules(self, *, instrument_id: str, from_, to) -> dict:
        """Расписание инструмента на том же snapshot_generation, что и свечи."""
        params = {"instrument_id": instrument_id, "from": _bounds(from_), "to": _bounds(to)}
        if self._snapshot_generation is not None:
            params["snapshot_generation"] = self._snapshot_generation
        payload = self._get("/api/v1/trading-schedules", params)
        if not isinstance(payload, dict):
            raise EmulatorError("INVALID_RESPONSE", "Эмулятор вернул некорректное расписание")
        if self._snapshot_generation is not None and (
            type(payload.get("snapshot_generation")) is not int
            or payload["snapshot_generation"] != self._snapshot_generation
        ):
            raise EmulatorError("SNAPSHOT_MISMATCH", "Эмулятор вернул расписание другого снимка")
        return payload

    def cluster_bars(self, *, instrument_id: str, timeframe: str, classifier_version: str,
                     from_=None, to=None) -> list[dict]:
        """Кластерные бары ``GET /api/v1/cluster-bars`` на снимке прогона, все страницы (add-cluster-bars-feed).

        Ответ другого снимка или другой версии классификатора — ``EmulatorError``: прогон не
        смешивает бары разных снимков и версий.
        """
        params = {"instrument_id": instrument_id, "interval": timeframe, "classifier_version": classifier_version,
                  "limit": _CLUSTER_BARS_PAGE_LIMIT}
        if self._snapshot_generation is not None:
            params["snapshot_generation"] = self._snapshot_generation
        if from_ is not None:
            params["from"] = _bounds(from_)
        if to is not None:
            params["to"] = _bounds(to)
        bars: list[dict] = []
        cursor = None
        while True:
            page = dict(params)
            if cursor is not None:
                page["cursor"] = cursor
            payload = self._get("/api/v1/cluster-bars", page)
            if not isinstance(payload, dict) or not isinstance(payload.get("bars", []), list):
                raise EmulatorError("INVALID_RESPONSE", "Эмулятор вернул некорректные кластерные бары")
            self._check_cluster_answer(payload, classifier_version)
            bars.extend(row for row in payload.get("bars") or () if isinstance(row, dict))
            next_cursor = payload.get("next_cursor")
            if not next_cursor:
                return bars
            if next_cursor == cursor:
                raise EmulatorError("CURSOR_LOOP", f"Эмулятор вернул повторяющийся курсор кластерных баров "
                                                   f"({instrument_id} {timeframe})")
            cursor = next_cursor

    def cluster_bars_coverage(self, *, instrument_id: str, timeframe: str, classifier_version: str,
                              from_=None, to=None) -> dict:
        """Покрытие кластерных баров ``GET /api/v1/cluster-bars/coverage`` на снимке прогона."""
        params = {"instrument_id": instrument_id, "interval": timeframe, "classifier_version": classifier_version}
        if self._snapshot_generation is not None:
            params["snapshot_generation"] = self._snapshot_generation
        if from_ is not None:
            params["from"] = _bounds(from_)
        if to is not None:
            params["to"] = _bounds(to)
        payload = self._get("/api/v1/cluster-bars/coverage", params)
        if not isinstance(payload, dict):
            raise EmulatorError("INVALID_RESPONSE", "Эмулятор вернул некорректное покрытие кластерных баров")
        self._check_cluster_answer(payload, classifier_version)
        return payload

    def _check_cluster_answer(self, payload: dict, classifier_version: str) -> None:
        if self._snapshot_generation is not None and payload.get("snapshot_generation") not in (
                None, self._snapshot_generation):
            raise EmulatorError("SNAPSHOT_MISMATCH", "Эмулятор вернул кластерные бары другого снимка")
        if payload.get("classifier_version") not in (None, classifier_version):
            raise EmulatorError("CLASSIFIER_MISMATCH", "Эмулятор вернул кластерные бары другой версии классификатора")

    def get_all_candles(
        self,
        *,
        from_,
        to=None,
        interval=CandleInterval.CANDLE_INTERVAL_UNSPECIFIED,
        figi: str = "",
        instrument_id: str = "",
        candle_source_type=None,
    ):
        """Свечи эмулятора как генератор `HistoricCandle`.

        Эмулятор отдаёт данные постранично, поэтому страницы обходятся по
        `next_cursor` до пустого курсора. `limit` задан явно — максимумом
        эмулятора, чтобы на 1m не делать тысячи запросов. Граничная свеча не
        дублируется: курсор передаётся как исключительная нижняя граница.
        """
        params = {
            "instrument_id": instrument_id or self._uid_for(figi),
            "interval": self._interval(interval),
            "limit": _CANDLES_PAGE_LIMIT,
        }
        if self._snapshot_generation is not None:
            params["snapshot_generation"] = self._snapshot_generation
        if from_ is not None:
            params["from"] = _bounds(from_)
        if to is not None:
            params["to"] = _bounds(to)
        cursor = None
        read = 0
        expected = None
        while True:
            page = dict(params)
            if cursor is not None:
                page["cursor"] = cursor
            payload = self._get("/api/v1/candles", page)
            rows = payload.get("candles") or []
            for row in rows:
                yield self._candle(row)
            read += len(rows)
            if expected is None:
                expected = payload.get("total")
            next_cursor = payload.get("next_cursor")
            if not next_cursor:
                break
            if next_cursor == cursor:
                raise EmulatorError(
                    "CURSOR_LOOP",
                    f"Эмулятор вернул повторяющийся курсор {next_cursor!r} для "
                    f"инструмента {params['instrument_id']} ({params['interval']})",
                )
            cursor = next_cursor
        if expected:
            if read < expected:
                log.warning(
                    "Эмулятор: прочитано %d свечей из %d заявленных "
                    "(%s %s, с %s по %s) — диапазон обрезан",
                    read, expected, params["instrument_id"], params["interval"],
                    params.get("from"), params.get("to"),
                )
            else:
                log.debug(
                    "Эмулятор: прочитано %d свечей из %d (%s %s)",
                    read, expected, params["instrument_id"], params["interval"],
                )

    # ── internals ──
    def _interval(self, interval) -> str:
        name = _INTERVALS.get(interval)
        if name is None:
            raise ValueError(f"Эмулятор не поддерживает интервал {interval!r}")
        return name

    def _candle(self, row: dict) -> schemas.HistoricCandle:
        return schemas.HistoricCandle(
            time=_candle_time(row["datetime"]),
            open=_quotation(row.get("open")),
            high=_quotation(row.get("high")),
            low=_quotation(row.get("low")),
            close=_quotation(row.get("close")),
            volume=int(row.get("volume") or 0),
            # Эмулятор хранит только завершённые свечи (импорт отвергает
            # незавершённые), а загрузчик не считает отсутствие флага закрытием.
            is_complete=True,
        )

    def _catalog(self, instrument_type: str, schema) -> tuple:
        return tuple(
            self._instrument(row, schema)
            for row in self._instruments(instrument_type)
        )

    def _instruments(self, instrument_type: str) -> list[dict]:
        return self._get("/api/v1/instruments", {"instrument_type": instrument_type})

    def _find_instrument(self, *, figi: str = "", instrument_id: str = "") -> dict:
        if instrument_id:
            return self._get(f"/api/v1/instruments/{parse.quote(instrument_id)}")
        for row in self._get("/api/v1/instruments", {}):
            if row.get("figi") == figi:
                return row
        raise EmulatorError("INSTRUMENT_NOT_FOUND", f"Инструмент figi={figi} не найден", 404)

    def _uid_for(self, figi: str) -> str:
        if not figi:
            raise ValueError("Нужен instrument_id или figi")
        return self._find_instrument(figi=figi)["instrument_id"]

    def _instrument(self, row: dict, schema):
        fields = {
            "figi": row.get("figi", ""),
            "ticker": row.get("ticker", ""),
            "class_code": row.get("class_code", ""),
            "name": row.get("name", ""),
            "currency": row.get("currency", ""),
            "lot": int(row.get("lot") or 0),
            "uid": row.get("instrument_id", ""),
            "min_price_increment": _quotation(row.get("min_price_increment")),
        }
        if schema is schemas.Future:
            # Поверхность SDK требует заполнения целиком, поэтому поля маржи и
            # экспирации задаются всегда — но значениями карточки, а не
            # константами: пустое значение означает «источник не отдал», а не
            # «нулевое обеспечение».
            fields["expiration_date"] = _expiration(row.get("expiration_date"))
            fields["first_trade_date"] = _expiration(row.get("first_trade_date"))
            fields["last_trade_date"] = _expiration(row.get("last_trade_date"))
            fields["basic_asset"] = row.get("basic_asset") or ""
            fields["basic_asset_size"] = _quotation(row.get("basic_asset_size"))
            fields["min_price_increment_amount"] = _quotation(
                row.get("min_price_increment_amount", row.get("min_price_increment"))
            )
            fields["initial_margin_on_buy"] = _quotation(row.get("initial_margin_on_buy"))
            fields["initial_margin_on_sell"] = _quotation(row.get("initial_margin_on_sell"))
        return schema(**fields)

    def _get(self, path: str, params: dict | None = None) -> object:
        url = f"{self._base_url}{path}"
        if params:
            query = {k: v for k, v in params.items() if v is not None}
            if query:
                url = f"{url}?{parse.urlencode(query)}"
        log.debug("Эмулятор: GET %s", url)
        try:
            with request.urlopen(url, timeout=self._timeout) as response:
                body = response.read().decode("utf-8")
        except HTTPError as exc:
            raise self._error(exc) from exc
        except urlerror.URLError as exc:
            raise EmulatorError("SOURCE_UNAVAILABLE", f"Эмулятор недоступен: {exc.reason}") from exc
        except TimeoutError as exc:
            raise EmulatorError(
                "SOURCE_TIMEOUT", f"Эмулятор не ответил за {self._timeout:g}s"
            ) from exc
        return json.loads(body) if body else {}

    def _error(self, exc: HTTPError) -> EmulatorError:
        try:
            body = json.loads(exc.read().decode("utf-8"))
            detail = body.get("error") or body.get("detail") or {}
        except Exception:  # noqa: BLE001 — тело ошибки может быть любым
            detail = {}
        if isinstance(detail, str):
            return EmulatorError("MARKET_IMPORT_FAILED", detail, exc.code)
        if not isinstance(detail, dict):
            detail = {}
        return EmulatorError(
            detail.get("code", "INTERNAL_ERROR"),
            detail.get("message", exc.reason or "запрос отклонён"),
            exc.code,
        )


class EmulatorClientProvider(ClientProvider):
    """Провайдер исторического режима: локальный эмулятор без токена T-API."""

    def __init__(
        self, base_url: str | None = None, *, timeout: float = 60.0,
        sync_timeout: float = _SYNC_TIMEOUT,
    ) -> None:
        self._base_url = base_url or HISTORICAL_API_URL
        self._timeout = timeout
        self._sync_timeout = sync_timeout
        self._snapshot_generation: int | None = None

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def snapshot_generation(self) -> int | None:
        return self._snapshot_generation

    def client_context(self, token=None) -> HistoricalClient:
        return HistoricalClient(
            self._base_url, timeout=self._timeout,
            snapshot_generation=self._snapshot_generation,
        )

    def calendar_source(self, store, *, token=None, request_budget=None, horizon_days=7, refresh_seconds=3600):
        from src.market_calendar.service import EmulatorScheduleSource

        return EmulatorScheduleSource(store, self, horizon_days=horizon_days)

    def use_snapshot(self, generation: int | None) -> None:
        """Снимок, сверенный роботом до старта прогона (add-history-contour): ``sync`` не вызывается."""
        self._snapshot_generation = generation

    def prepare_snapshot(self) -> dict:
        """Один раз догнать журнал и закрепить свечной снимок за провайдером."""
        self._snapshot_generation = None
        with HistoricalClient(self._base_url, timeout=self._sync_timeout) as client:
            result = client.sync_market_data()
        producer = result.get("producer_id")
        target = result.get("target_change_id")
        after = result.get("after_id")
        synchronized = result.get("synchronized")
        if (
            not isinstance(producer, str) or not producer
            or type(target) is not int or target < 0
            or type(after) is not int or after < 0
            or type(synchronized) is not bool
        ):
            raise EmulatorError("INVALID_RESPONSE", "Эмулятор вернул некорректный статус импорта")
        if synchronized:
            generation = result.get("snapshot_generation")
            if type(generation) is not int or generation < 0 or after < target:
                raise EmulatorError(
                    "INVALID_RESPONSE", "Эмулятор не подтвердил границу или номер снимка"
                )
            self._snapshot_generation = generation
        return result
