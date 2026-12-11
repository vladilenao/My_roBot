"""Карта конфигураций стратегий контуров и истории покрывает реестр (КБ9: cluster_reversal пропускался ботом)."""

from src.assembly.contour import _family_warmup, _strategy_map
from src.catalog import BindingCatalog
from src.strategies.registry import default_config, strategy_names
from src.strategies.contracts import Assignment
from tests.unit.catalog.support import STARTER


def test_strategy_map_covers_registry():
    mapping = _strategy_map()
    assert set(mapping) == set(strategy_names())
    for name in strategy_names():
        assert mapping[name] == default_config(name)


def test_family_warmup_accepts_cluster_reversal_binding():
    binding = Assignment("future-ng-cluster", "cluster_reversal", "levels_rr", "raw", timeframe="5m")
    catalog = BindingCatalog.from_mappings({}, {"NG": [binding]}, profiles=STARTER.profiles)
    requirements = _family_warmup("NG", catalog)
    assert requirements["1m"] == 1
    assert requirements["5m"] > 1
