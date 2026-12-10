"""Хранилище кластерных баров ядра: ``cluster-bars.sqlite3`` (add-cluster-bars-feed, design 1–2).

Строка — ревизия бара: ``preliminary`` и ``final`` одного бара хранятся обе, ``final``
строку ``preliminary`` не трогает — решение, принятое по ``preliminary``, остаётся
объяснимым по её ``event_id``. Запись идемпотентна по ``event_id`` и по ключу бара
``(uid, иначе secid) + ТФ + открытие + версия + ревизия`` (контракт AsyncAPI 1.2.0):
ключ хранения ClusterSource (``ticker``: ``Si_CONTINUOUS`` до SPEC-0019, ``SiH7`` после)
в ключ не входит. Чтение отдаёт лучшую ревизию (``final``, иначе ``preliminary``),
записанную не позже ``as_of``.
Внешние факты, не торговое состояние.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Iterator, Mapping

from src.clusters.bars import BAR_FIELDS, BarRejected, ClusterBar, from_stream, is_bar_record
from src.clusters.store import parse_utc, utc_text
from src.logging_setup import get_logger

log = get_logger(__name__)
SCHEMA_VERSION = 1
FILE_NAME = "cluster-bars.sqlite3"
_WARN_EVERY = 60.0
_VERSION_WARN_EVERY = 24 * 3600.0
_TYPES = {"open": "REAL NOT NULL", "high": "REAL NOT NULL", "low": "REAL NOT NULL", "close": "REAL NOT NULL",
          "volume": "INTEGER NOT NULL", "delta": "INTEGER NOT NULL", "level_step": "REAL NOT NULL",
          "poc_price": "REAL", "poc_body_pos": "REAL", "poc_bar_pos": "REAL", "label": "TEXT NOT NULL",
          "kind": "TEXT", "direction": "TEXT", "grade": "INTEGER", "none_reason": "TEXT", "gap_levels": "INTEGER",
          "super": "INTEGER NOT NULL", "delta_effect": "TEXT", "delta_peak_pos": "REAL", "quality": "TEXT NOT NULL"}
if set(_TYPES) != set(BAR_FIELDS):
    raise RuntimeError(f"колонки хранилища баров {sorted(_TYPES)} не совпадают с полями бара {sorted(BAR_FIELDS)}")
_COLUMNS = ("event_id", "bar_key", "secid", "uid", "source_ticker", "timeframe", "open_time", "classifier_version", "revision",
            "published_at", "received_at", "quality_reasons", *BAR_FIELDS)


class _Missing(Exception):
    """Файла ещё нет: процесс контура читает хранилище до первой записи ядром."""


class ClusterBarStore:
    """SQLite с ревизиями баров; соединение на вызов, WAL, общий lock записи; ``read_only`` — для контура."""

    def __init__(self, path: str | Path, *, read_only: bool = False, classifier_version: str | None = None,
                 clock=None) -> None:
        self.path = Path(path)
        self.read_only = read_only
        self._lock = threading.Lock()
        self._expected_version = classifier_version
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._skipped = 0
        self._skip_warned = 0.0
        self._version_warned: dict[str, float] = {}
        if read_only:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        columns = ",\n".join(f"    {name} {_TYPES[name]}" for name in BAR_FIELDS)
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise RuntimeError(f"{self.path.name}: неизвестная версия схемы {version}")
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS cluster_bar_revisions (
                    event_id TEXT PRIMARY KEY,
                    bar_key TEXT NOT NULL,
                    secid TEXT NOT NULL,
                    uid TEXT,
                    source_ticker TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    open_time TEXT NOT NULL,
                    classifier_version TEXT NOT NULL,
                    revision TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    quality_reasons TEXT NOT NULL,
                {columns},
                    UNIQUE (bar_key, timeframe, open_time, classifier_version, revision)
                );
                CREATE INDEX IF NOT EXISTS cluster_bars_uid ON cluster_bar_revisions (uid, timeframe, open_time);
                CREATE INDEX IF NOT EXISTS cluster_bars_secid ON cluster_bar_revisions (secid, timeframe, open_time);
                CREATE INDEX IF NOT EXISTS cluster_bars_open ON cluster_bar_revisions (open_time);
                CREATE TABLE IF NOT EXISTS consumer_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """Короткое соединение: фиксация или откат, затем ``close()`` (fix-sqlite-connection-close)."""
        if self.read_only:
            if not self.path.exists():
                raise _Missing()
            conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=30)
        else:
            conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn
        finally:
            conn.close()

    # ── запись ──
    def write(self, entries: Iterable[tuple[str, Mapping[str, str]]], *, received_at: datetime | None = None) -> int:
        """Пачка ``(stream_id, поля)`` одной транзакцией; возвращает число новых ревизий.

        Записи не о барах пропускаются молча, неразборчивые — с предупреждением о числе
        (без содержимого записи); повтор ``event_id`` строки не добавляет.
        """
        moment = received_at or self._clock()
        received = utc_text(moment)
        rows, last_stream_id, skipped = [], None, 0
        for stream_id, fields_ in entries:
            last_stream_id = stream_id
            if not is_bar_record(fields_):
                continue
            try:
                bar = from_stream(fields_, received_at=moment)
                published = utc_text(parse_utc(fields_.get("published_at") or received))
            except (BarRejected, ValueError):
                skipped += 1
                continue
            self._note_version(bar.classifier_version)
            rows.append((bar.event_id, bar_key(bar), bar.secid, bar.uid, bar.source_ticker, bar.timeframe, utc_text(bar.open_time),
                         bar.classifier_version, bar.revision, published, received,
                         json.dumps(list(bar.quality_reasons), ensure_ascii=False),
                         *(int(getattr(bar, name)) if name == "super" else getattr(bar, name) for name in BAR_FIELDS)))
        marks = ", ".join("?" for _ in _COLUMNS)
        with self._lock, self._connect() as conn:
            before = conn.total_changes
            conn.executemany(
                f"INSERT OR IGNORE INTO cluster_bar_revisions ({', '.join(_COLUMNS)}) VALUES ({marks})", rows)
            inserted = conn.total_changes - before
            if last_stream_id is not None:
                _set(conn, "last_stream_id", last_stream_id)
        self._note_skipped(skipped)
        return inserted

    def _note_skipped(self, count: int) -> None:
        if not count:
            return
        self._skipped += count
        now = time.monotonic()
        if now - self._skip_warned >= _WARN_EVERY:
            log.warning("Кластерные бары: пропущено %d записей не по контракту", self._skipped)
            self._skipped, self._skip_warned = 0, now

    def _note_version(self, version: str) -> None:
        if self._expected_version is None or version == self._expected_version:
            return
        now = time.monotonic()
        if now - self._version_warned.get(version, -_VERSION_WARN_EVERY) >= _VERSION_WARN_EVERY:
            self._version_warned[version] = now
            log.warning("Кластерные бары: ClusterSource публикует %s, робот читает %s",
                        version, self._expected_version)

    def set_state(self, key: str, value: str) -> None:
        with self._lock, self._connect() as conn:
            _set(conn, key, value)

    def state(self, key: str) -> str | None:
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT value FROM consumer_state WHERE key=?", (key,)).fetchone()
        except _Missing:
            return None
        return None if row is None else str(row["value"])

    def prune(self, *, retention_days: int, now: datetime | None = None) -> int:
        """Удалить ревизии баров с ``open_time`` старше ``retention_days`` суток; вернуть их число."""
        bound = utc_text((now or self._clock()) - timedelta(days=retention_days))
        with self._lock, self._connect() as conn:
            deleted = conn.execute("DELETE FROM cluster_bar_revisions WHERE open_time<?", (bound,)).rowcount
            _set(conn, "last_pruned_at", utc_text(now or self._clock()))
        return int(deleted or 0)

    # ── чтение ──
    def select(self, *, uid: str | None, secid: str | None, timeframe: str, classifier_version: str,
               start: datetime, end: datetime, as_of: datetime | None = None
               ) -> dict[datetime, tuple[ClusterBar, str]]:
        """Лучшие ревизии баров инструмента с ``start ≤ open_time ≤ end`` → ``{open_time: (бар, matched_by)}``.

        Поиск по ``uid``, если он известен; бары с ``secid`` и без ``uid`` — запасной путь на те
        ``open_time``, где по ``uid`` ничего нет. Бар того же ``secid`` с другим ``uid`` не берётся.
        """
        found: dict[datetime, tuple[ClusterBar, str]] = {}
        try:
            with self._connect() as conn:
                if uid:
                    for bar in self._rows(conn, "uid=?", uid, timeframe, classifier_version, start, end, as_of):
                        found.setdefault(bar.open_time, (bar, "uid"))
                if secid:
                    condition = "secid=? AND uid IS NULL" if uid else "secid=?"
                    for bar in self._rows(conn, condition, secid, timeframe, classifier_version, start, end, as_of):
                        found.setdefault(bar.open_time, (bar, "secid"))
        except _Missing:
            return {}
        return dict(sorted(found.items()))

    @staticmethod
    def _rows(conn, condition, key, timeframe, classifier_version, start, end, as_of) -> list[ClusterBar]:
        params = [key, timeframe, classifier_version, utc_text(start), utc_text(end)]
        received = ""
        if as_of is not None:
            received = " AND received_at<=?"
            params.append(utc_text(as_of))
        rows = conn.execute(
            f"SELECT * FROM cluster_bar_revisions WHERE {condition} AND timeframe=? AND classifier_version=? "
            f"AND open_time>=? AND open_time<=?{received} "
            "ORDER BY open_time, revision='final' DESC, received_at DESC",
            params,
        ).fetchall()
        best: dict[str, ClusterBar] = {}
        for row in rows:
            if row["open_time"] not in best:
                best[row["open_time"]] = _bar(row)
        return list(best.values())

    def recent_secids(self, *, timeframe: str, classifier_version: str, since: datetime) -> set[str]:
        """Тикеры биржи, по которым есть бары ТФ с ``open_time ≥ since`` (проверка активации привязки, КБ6)."""
        try:
            with self._connect() as conn:
                rows = conn.execute("SELECT DISTINCT secid FROM cluster_bar_revisions WHERE timeframe=? AND "
                                    "classifier_version=? AND open_time>=?",
                                    (timeframe, classifier_version, utc_text(since))).fetchall()
        except _Missing:
            return set()
        return {str(row[0]) for row in rows}

    def count(self) -> int:
        try:
            with self._connect() as conn:
                return int(conn.execute("SELECT COUNT(*) FROM cluster_bar_revisions").fetchone()[0])
        except _Missing:
            return 0


def bar_key(bar: ClusterBar) -> str:
    """Ключ инструмента бара у робота: ``uid``, а без него — ``secid`` (SPEC-0018, SPEC-0019 G-4)."""
    return f"uid:{bar.uid}" if bar.uid else f"secid:{bar.secid}"


def _set(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO consumer_state (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value=excluded.value", (key, value))


def _bar(row: sqlite3.Row) -> ClusterBar:
    values = {name: row[name] for name in BAR_FIELDS}
    values["super"] = bool(values["super"])
    return ClusterBar(
        secid=row["secid"], uid=row["uid"], source_ticker=row["source_ticker"], timeframe=row["timeframe"],
        open_time=parse_utc(row["open_time"]), revision=row["revision"],
        quality_reasons=tuple(json.loads(row["quality_reasons"] or "[]")),
        classifier_version=row["classifier_version"], event_id=row["event_id"],
        received_at=parse_utc(row["received_at"]), **values,
    )
