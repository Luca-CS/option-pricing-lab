"""An issuer callable in the risk engine: the base's exercise policy is kept by every shock, so its Greeks are
smooth (the envelope theorem), and its vega has the sign of the note's."""

import datetime as dt

import numpy as np
import pytest
from _risk_refs import VALUATION, flat_ctx
from _structured_refs import R

from optlab.risk import RiskGroup, RiskSettings
from optlab.risk.greeks import GreekOptions, compute
from optlab.structured.compiler import compile_sheet
from optlab.structured.portfolio import Book, Position
from optlab.structured.presets import preset

SETTINGS = RiskSettings(model="lv", n_paths=20_000, engine="numpy")
OPTIONS = GreekOptions(kxt="none", curves=False, sticky_strike=False, realistic=False, cross=False, theta=False)


def _callable():
    return preset(
        "callable_phoenix",
        **{
            "general.strike_date": VALUATION,
            "general.maturity_months": 24,
            "coupon.rate": 0.06,
            "issuer_call.first_call_months": 6,
            "wrapper.solve": "upfront",
        },
    )


def test_a_callable_s_greeks_keep_the_base_s_policy_and_are_measured():
    sheet = _callable()
    rep = compute(
        [RiskGroup("SPX", Book([Position("sold", sheet, -1.0)]), flat_ctx(), 11)], options=OPTIONS, settings=SETTINGS
    )
    g = {p["name"]: p for p in rep.positions}["sold"]["greeks"]
    for key in ("delta|SPX|", "vega|SPX|", "gamma|SPX|"):
        value, se = g[key]
        assert np.isfinite(value) and np.isfinite(se)
    assert abs(g["delta|SPX|"][0]) > 4 * g["delta|SPX|"][1]
    assert g["vega|SPX|"][1] < 0.25 * abs(g["vega|SPX|"][0]) + 1e-9  # frozen policy: no regression noise in the bump


def test_the_roll_over_a_notice_date_keeps_the_issuer_s_decision():
    """Valued on a notice date, a note worth calling is worth its redemption there; rolled over the date, it is still
    called (the base's policy decides on the frozen spot): its theta is a day's accrual, not the issuer's option lost."""
    ctx = flat_ctx()
    assert ctx.valuation == dt.date(2026, 10, 27)  # five business days before the call of 3 November
    sheet = _callable().replace(
        **{"general.strike_date": "2026-08-03", "coupon.rate": 0.20, "issuer_call.first_call_months": 3}
    )
    after = ctx.valuation + dt.timedelta(days=1)
    assert compile_sheet(sheet, ctx.valuation).script.count("call pay") == 7
    assert compile_sheet(sheet, after).script.count("call pay") == 6  # lapsed the day after
    days = {(dt.date(2026, 8, 3) + dt.timedelta(days=i)).isoformat(): 100.0 for i in range(86)}
    book = Book([Position("sold", sheet, -1.0, fixings={"SPX": days})])
    options = GreekOptions(kxt="none", curves=False, sticky_strike=False, realistic=False, cross=False, theta=True)
    rep = compute([RiskGroup("SPX", book, ctx, 11)], options=options, settings=SETTINGS)
    p = {p["name"]: p for p in rep.positions}["sold"]
    assert p["value"] == pytest.approx(-105.0, abs=0.3)  # called: the call price and the quarter's coupon, discounted
    theta, _ = p["greeks"]["theta|*|"]
    assert theta == pytest.approx(p["value"] * R / 365, rel=1e-3)
