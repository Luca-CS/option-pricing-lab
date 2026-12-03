"""A note on the bank's funding curve by tenor (`wrapper.issuer_curve = bank`, ADR-0027). References: the discounted flows
by hand, and the flat spread when the curve is flat."""

import datetime as dt
from typing import Any

import numpy as np
import pytest
from _quotes import some
from _risk_refs import flat_ctx

from optlab.risk import RiskGroup, RiskSettings
from optlab.risk.curves import CurveMove
from optlab.risk.engine import run_group
from optlab.risk.shocks import Shock
from optlab.structured import Note, price, quote
from optlab.structured.dates import business_days
from optlab.structured.hedges import LinearEnv, SpreadCurve
from optlab.structured.hedges.instruments import BANK
from optlab.structured.portfolio import Book, Position
from optlab.structured.presets import preset

CTX = flat_ctx()
FLAT = SpreadCurve.flat(0.008)
SLOPED = SpreadCurve(BANK, (0.5, 1.0, 2.0, 5.0), (0.004, 0.006, 0.009, 0.013))
BANK_RC: dict[str, Any] = {"wrapper.issuer_curve": "bank"}
SETTINGS = RiskSettings(model="lv", n_paths=4_000, engine="numpy")


def by_hand(flows: dict, spread: float, curve: SpreadCurve) -> float:
    """100 x the expected flows discounted on D(t) exp(-spread t) times the curve's survival, read between the pillars."""
    t_, s_ = np.array(curve.tenors, dtype=float), np.array(curve.spreads, dtype=float)
    total = 0.0
    for (t, _), f in flows.items():
        log_p = -s_[0] * t if t < t_[0] else np.interp(t, t_, -s_ * t_)
        total += f * float(CTX.market.D(t)) * np.exp(-spread * t + log_p)
    return total


def test_a_note_on_the_curve_is_its_flows_discounted_by_hand():
    sheet = preset("phoenix", **{"wrapper.solve": "upfront", "coupon.rate": 0.08})
    q = quote(sheet, CTX, control=None, n_paths=10_000, batch=5_000)
    kw: dict[str, Any] = dict(
        n_paths=10_000, seed=q.decision.seed, batch=5_000, valuation=CTX.valuation, calendar=q.product.calendar
    )
    for spread in (0.0, 0.002):
        r = price(q.product.program, CTX.model("lv"), CTX.market, fmt=Note(spread, SLOPED), **kw)
        assert len(r.expected_flows) > 4  # coupons, calls and the maturity, on several tenors of the curve
        assert r.price == pytest.approx(by_hand(r.expected_flows, spread, SLOPED), rel=1e-12)


def test_a_flat_curve_is_the_flat_spread():
    flat = quote(preset("reverse_convertible", **{"wrapper.issuer_spread": 0.008}), CTX, control=None)
    bank = quote(preset("reverse_convertible", **BANK_RC), CTX, control=None, funding=FLAT)
    assert some(bank.coupon_rate) == pytest.approx(some(flat.coupon_rate), rel=1e-12)
    both = quote(
        preset("reverse_convertible", **BANK_RC, **{"wrapper.issuer_spread": 0.002}), CTX, control=None, funding=FLAT
    )
    sum_ = quote(preset("reverse_convertible", **{"wrapper.issuer_spread": 0.010}), CTX, control=None)
    assert some(both.coupon_rate) == pytest.approx(some(sum_.coupon_rate), rel=1e-12)  # the spread adds to the curve


def test_the_curve_is_opt_in_named_in_the_quote_and_required_when_asked():
    plain = quote(preset("reverse_convertible"), CTX, control=None)
    given = quote(preset("reverse_convertible"), CTX, control=None, funding=SLOPED)
    assert given.coupon_rate == plain.coupon_rate  # a flat note ignores the curve, bit for bit
    assert not any("funding curve" in w for w in given.warnings)
    bank = quote(preset("reverse_convertible", **BANK_RC), CTX, control=None, funding=SLOPED)
    assert some(bank.coupon_rate) > some(plain.coupon_rate)  # the issuer pays more than the risk-free curve
    assert any(BANK in w and "(synthetic)" in w for w in bank.warnings)
    with pytest.raises(ValueError, match=r"wrapper\.issuer_curve = bank"):
        quote(preset("reverse_convertible", **BANK_RC), CTX, control=None)


def test_an_issuer_callable_on_the_curve_calls_against_its_own_funding():
    """The call compares the continuation and the redemption on the issuer's curve: a flat curve gives the flat spread's
    value, its policy included."""
    terms: dict[str, Any] = {"wrapper.solve": "upfront", "coupon.rate": 0.07, "general.strike_date": CTX.valuation}
    kw: dict[str, Any] = dict(control=None, n_paths=10_000, batch=5_000)
    flat = quote(preset("callable_reverse_convertible", **terms, **{"wrapper.issuer_spread": 0.008}), CTX, **kw)
    bank = quote(preset("callable_reverse_convertible", **terms, **BANK_RC), CTX, funding=FLAT, **kw)
    assert bank.result.price == pytest.approx(flat.result.price, rel=1e-10)


def test_the_book_reads_the_curve_of_its_environment_and_the_funding_shock_moves_it():
    sheet = preset("phoenix", **{"general.strike_date": CTX.valuation, "coupon.rate": 0.05, **BANK_RC})
    flat = sheet.replace(**{"wrapper.issuer_curve": "flat", "wrapper.issuer_spread": 0.008})

    def run(s, shocks, env):
        return run_group(RiskGroup("SPX", Book([Position("n", s, -1.0)], env), CTX, 7), shocks, None, SETTINGS)

    book = Book([Position("n", sheet, -1.0)])
    assert book.needs_funding and not Book([Position("n", flat, -1.0)]).needs_funding
    shock = {"f": Shock(funding={"*": CurveMove(10.0)}), "j2": Shock(funding={BANK: CurveMove(tenors={2: 1.0})})}
    on_curve, on_spread = run(sheet, shock, LinearEnv(funding={BANK: FLAT})), run(flat, shock, None)
    assert on_curve.values["base"][0] == pytest.approx(on_spread.values["base"][0], rel=1e-12)
    for k in shock:
        assert on_curve.pnl[k][2] == pytest.approx(on_spread.pnl[k][2], rel=1e-9)
    with pytest.raises(ValueError, match="give `funding`"):
        run(sheet, {}, None)


def test_the_curve_survives_a_running_note_and_its_greeks():
    """A running note's Greeks go through a one-position book: the curve follows it there."""
    strike = CTX.valuation - dt.timedelta(days=28)
    fixings = {"SPX": {d: 100.0 for d in business_days(strike, CTX.valuation)}}
    terms: dict[str, Any] = {"general.strike_date": strike, "wrapper.solve": "upfront", "coupon.rate": 0.06}
    kw: dict[str, Any] = dict(control=None, n_paths=5_000, batch=5_000, fixings=fixings, with_greeks=True)
    flat = quote(preset("phoenix", **terms, **{"wrapper.issuer_spread": 0.008}), CTX, **kw)
    bank = quote(preset("phoenix", **terms, **BANK_RC), CTX, funding=FLAT, **kw)
    assert some(bank.greeks).delta == pytest.approx(some(flat.greeks).delta, rel=1e-9)
