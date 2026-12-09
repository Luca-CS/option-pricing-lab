"""The demo's made-up market (`synthetic.realistic_market`): every series moves as a market's does, and its lake derives
like a real one. The tests' own lake (`synthetic_lake` without `realistic`) is left as it was."""

import numpy as np
import pandas as pd
import pytest

from optlab.marketdata.synthetic import TERMS, realistic_market, synthetic_lake

DAYS = pd.bdate_range("2019-01-01", "2021-06-30")


@pytest.fixture(scope="module")
def market():
    return realistic_market(DAYS)


def test_the_market_is_a_function_of_its_seed(market):
    again = realistic_market(DAYS)
    assert np.array_equal(market["closes"]["SPX"], again["closes"]["SPX"])
    other = realistic_market(DAYS, seed=1)
    assert not np.array_equal(market["closes"]["SPX"], other["closes"]["SPX"])


def test_the_index_has_a_calm_rally_a_crisis_and_a_recovery(market):
    spx, vix = pd.Series(market["closes"]["SPX"], DAYS), pd.Series(market["indices"]["VIX"], DAYS)
    peak = spx[:"2020-02-20"].max()
    trough = spx["2020-02-20":"2020-04-30"].min()
    assert 0.25 < 1 - trough / peak < 0.45  # the crisis: a fall of a third
    assert spx.iloc[-1] > peak  # recovered by the end
    assert 55 < vix["2020-03"].max() < 90 and 14 < vix.median() < 22 and vix["2021-04":].mean() < 22
    r = spx.pct_change().dropna()
    assert r.kurt() > 3  # pyright: ignore[reportOperatorIssue] (pandas-stubs types kurt as a Scalar; a Series gives a float)
    assert r.corr(vix.diff().dropna()) < -0.4  # the volatility rises when the index falls


def test_the_volatility_term_structure_inverts_in_the_crisis_only(market):
    ix = {k: pd.Series(market["indices"][k], DAYS) for k in TERMS}
    calm = DAYS[(ix["VIX"] < 15).to_numpy()]
    assert (ix["VIX3M"][calm] > ix["VIX"][calm]).mean() > 0.9 and (ix["VIX1Y"][calm] > ix["VIX9D"][calm]).mean() > 0.9
    crisis = ix["VIX"]["2020-03-09":"2020-03-27"]
    assert (crisis > ix["VIX3M"]["2020-03-09":"2020-03-27"]).all() and (crisis > ix["VIX1Y"][crisis.index]).all()
    single = pd.Series(market["indices"]["VXAPL"], DAYS)
    assert (single > ix["VIX"]).mean() > 0.95  # a single name is more volatile than the index


def test_rates_and_spreads_answer_the_crisis(market):
    rates = {k: pd.Series(v, DAYS) for k, v in market["rates"].items()}
    policy, ten, baa = rates[("USD.FF", 1 / 365)], rates[("USD.TREASURY", 10.0)], rates[("USD.BAA", 20.0)]
    assert policy.iloc[0] > 2.0 and policy["2020-04":].max() < 0.3  # cut to the floor in the crisis
    assert ten["2020-04"].mean() < ten["2020-01"].mean() - 0.5  # the flight to quality
    assert (baa - ten)["2020-03":"2020-04"].max() > (baa - ten)["2019"].mean() + 0.8  # the credit spread widens
    corr = pd.Series(market["cor3m"], DAYS)
    assert corr["2020-03":"2020-04"].mean() > corr["2019"].mean() + 0.15
    assert all((r > 0).all() for r in rates.values())


def test_the_demo_lake_derives_and_its_chains_follow_the_volatility(tmp_path):
    lake, days, paths = synthetic_lake(tmp_path, "2020-01-01", "2020-04-30", origin="synthetic", realistic=True)
    vix = lake.read("vol_indices", where="index_name = 'VIX'", columns="obs_date, close", order="obs_date")
    assert len(vix) == len(days) and vix["close"].max() > 50
    prices = lake.read("prices_eod", where="instrument = 'SPX'", columns="open, high, low, close")
    assert (prices["high"] >= prices[["open", "close"]].max(axis=1)).all()
    assert (prices["low"] <= prices[["open", "close"]].min(axis=1)).all()
    surfaces = lake.read("vol_surfaces", columns="obs_date", order="obs_date")
    assert len(surfaces) > 0
