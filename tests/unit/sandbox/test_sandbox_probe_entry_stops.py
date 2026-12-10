"""Разведка стоп-входа П27–П31 на фейковой песочнице (add-broker-stop-entry-and-exits, задача 7.1)."""

from __future__ import annotations

from decimal import Decimal

from t_tech.invest import schemas as s

from src.sandbox import __main__ as command
from src.sandbox.gateway import SandboxGateway
from src.sandbox.probe import SKIPPED, YES, ProbeSettings
from src.sandbox.probe_entry_stops import EntryStopProbe
from tests.unit.sandbox.fakes import TOKEN, FakeBroker, FakeClient, robot_account
from tests.unit.sandbox.test_sandbox_probe_stops import FakeTime
from src.sandbox.probe import ProbeTiming


def _setup(**kwargs) -> tuple[FakeBroker, ProbeTiming]:
    clock = FakeTime()
    broker = FakeBroker(rub=Decimal(2_000_000), clock=clock.clock, **kwargs)
    robot_account(broker)
    timing = ProbeTiming(clock=clock.clock, sleep=clock.sleep, poll_secs=10, event_wait_secs=0.5,
                         operations_wait_secs=60, stream_ready_secs=2)
    return broker, timing


def _run(broker, timing, **settings):
    with SandboxGateway(TOKEN, client_factory=lambda token: FakeClient(broker, token),
                        sleep=lambda seconds: None) as gateway:
        probe = EntryStopProbe(gateway, ProbeSettings(**settings), timing=timing)
        code = probe.run()
    return probe, code


def _left(broker) -> tuple:
    active = s.StopOrderStatusOption.STOP_ORDER_STATUS_ACTIVE
    return broker.positions, sum(1 for stop in broker.stops.values() if stop.status == active)


def test_entry_stops_work_end_to_end():
    # П27 и П28 видят 3.000, П30 ставит покупку по 3.001, следующая цена её исполняет.
    broker, timing = _setup(prices=["3.000", "3.000", "3.000", "3.001"])
    probe, code = _run(broker, timing)
    outcomes = {code_: result.outcome for code_, result in probe.results.items()}
    assert code == 0
    assert set(outcomes.values()) == {YES}, probe.report_lines()
    assert "покупка 3.002 при последней 3" in probe.results["П27"].detail
    assert "срок в ответе" in probe.results["П27"].detail
    assert "принята и ждёт (снята)" in probe.results["П28"].detail
    assert "стрим принёс отчёт порождённой заявки" in probe.results["П30"].detail
    assert "позиция 1 лот(а)" in probe.results["П30"].detail
    assert "истекла" in probe.results["П29"].detail
    assert "активна" in probe.results["П31"].detail and "активен" in probe.results["П31"].detail
    assert _left(broker) == ({}, 0)


def test_price_did_not_reach_entry_level():
    broker, timing = _setup(prices=["3.000"])
    probe, code = _run(broker, timing, stop_wait_min=1)
    assert code == 0
    assert probe.results["П30"].outcome == SKIPPED and "не дошла" in probe.results["П30"].detail
    assert probe.results["П31"].outcome == SKIPPED
    assert probe.results["П29"].outcome == YES                   # срок П27 вышел и без срабатывания
    assert _left(broker) == ({}, 0)


def test_trading_closed_places_nothing():
    broker, timing = _setup(trading=s.SecurityTradingStatus.SECURITY_TRADING_STATUS_NOT_AVAILABLE_FOR_TRADING)
    probe, code = _run(broker, timing)
    assert code == 1
    assert broker.stops == {} and broker.orders == {}
    for code_ in ("П27", "П28", "П29", "П30", "П31"):
        assert probe.results[code_].outcome == SKIPPED and probe.results[code_].detail == "торги не идут"


def test_command_writes_report_without_secrets(tmp_path):
    broker, timing = _setup(prices=["3.000", "3.000", "3.000", "3.001"])
    lines: list[str] = []

    def factory(token, recorder=None):
        return SandboxGateway(token, client_factory=lambda value: FakeClient(broker, value), recorder=recorder)

    code = command.main(["probe-entry-stops", "--stop-wait", "1"], token=TOKEN, gateway_factory=factory,
                        out=lines.append, base_dir=tmp_path, timing=timing)
    assert code == 0
    runs = list((tmp_path / "sandbox").glob("probe-entry-stops-*"))
    assert len(runs) == 1
    report = (runs[0] / "report.md").read_text(encoding="utf-8")
    assert report.startswith("# Разведка стоп-входа песочницы: NG-12.26")
    assert "| П30 | Срабатывание стоп-входа | да |" in report
    for text in (report, (runs[0] / "responses.jsonl").read_text(encoding="utf-8"), "\n".join(lines)):
        assert TOKEN not in text
