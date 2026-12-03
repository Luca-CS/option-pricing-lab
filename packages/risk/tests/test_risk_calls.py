"""The call review against closed forms: a reverse convertible with one call left is, going on, coupons and a short put, and,
called, coupons and the call price; its Greeks, its call probability and its values at a later date follow."""

import dataclasses
import datetime as dt
from typing import cast

import numpy as np
import pytest
from _callable_refs import callable_note
from _paths import SPX_CALIBRATION
from _risk_refs import VALUATION, flat_ctx
from _structured_refs import FLAT, S0, VOL, Q, R, prob_below
from scipy.optimize import brentq

from optlab.core.blackscholes import black_price
from optlab.core.models import BlackScholesModel
from optlab.risk import RiskGroup, RiskSettings, Shock
from optlab.risk.calls import Branch, Revaluation, decision, review, schedule, unwind
from optlab.risk.ladder import LadderOptions, ladder
from optlab.risk.scenarios import Scenario
from optlab.risk.scenarios import run as run_scenarios
from optlab.risk.var import revalue_many
from optlab.structured.compiler import compile_sheet
from optlab.structured.context import PricingContext
from optlab.structured.exercise import next_calls
from optlab.structured.portfolio import Book, Position
from optlab.structured.presets import preset
from optlab.structured.quote import wrapper
from optlab.structured.script.timeline import Clock, build_timeline

SETTINGS = RiskSettings(model="bs", n_paths=40_000, engine="numpy")
NOTICE, CALL, END = dt.date(2027, 4, 20), dt.date(2027, 4, 27), dt.date(2027, 10, 27)
CPN = 0.04
YEARS = lambda d, v=VALUATION: (d - v).days / 365  # noqa: E731


def _sheet(**changes):
    return preset(
        "callable_reverse_convertible",
        **{
            "general.strike_date": VALUATION,
            "general.maturity_months": 12,
            "general.pay_lag": 0,
            "coupon.frequency_months": 6,
            "coupon.rate": 2 * CPN,
            "issuer_call.first_call_months": 6,
            "wrapper.solve": "upfront",
            **changes,
        },
    )


def _going_on(valuation=VALUATION, spot=1.0, vol=VOL, r=R, spread=0.0):
    """Coupons and 100 less a put struck at the initial fixing, on flat curves: `r` moves the rate of the forward too."""
    T, tc = YEARS(END, valuation), YEARS(CALL, valuation)
    put = float(black_price(spot * np.exp((r - Q) * T), 1.0, T, vol, 1.0, "put"))
    return 100 * (CPN * np.exp(-(r + spread) * tc) + np.exp(-(r + spread) * T) * (1 + CPN - put))


def _called(valuation=VALUATION, r=R, spread=0.0):
    return 100 * (1 + CPN) * np.exp(-(r + spread) * YEARS(CALL, valuation))


def _close(got, want, se, tolerance=0.0):
    assert abs(got - want) <= 4 * se + tolerance, (got, want, se)


def test_the_two_branches_and_their_greeks_are_the_closed_forms():
    out = review(_sheet(), CALL.isoformat(), flat_ctx(), quantity=-3.0, settings=SETTINGS, seed=11)
    on, called = out.going_on, out.called
    _close(on.value, _going_on(), on.se)
    assert called.value == pytest.approx(_called(), rel=1e-9) and called.se < 1e-9
    assert out.gap == pytest.approx(on.value - called.value) and out.gap_se == pytest.approx(on.se, rel=1e-6)
    q = -3.0
    delta = q * (_going_on(spot=1.01) - _going_on(spot=0.99)) / 2
    vega = q * (_going_on(vol=VOL + 0.01) - _going_on(vol=VOL - 0.01)) / 2
    rho = q * (_going_on(r=R + 1e-3) - _going_on(r=R - 1e-3)) / 20
    spread = q * (_going_on(spread=1e-3) - _going_on(spread=-1e-3)) / 20
    assert on.delta == pytest.approx(delta, rel=0.02) and on.deltas == {"SPX": on.delta}
    assert on.vega == pytest.approx(vega, rel=0.03)
    assert on.rho == pytest.approx(rho, rel=0.02)
    assert on.spread == pytest.approx(spread, rel=0.01)
    assert abs(called.delta) < 1e-9 and abs(called.vega) < 1e-9
    assert called.rho == pytest.approx(q * (_called(r=R + 1e-3) - _called(r=R - 1e-3)) / 20, rel=1e-6)
    assert called.spread == pytest.approx(called.rho, rel=1e-6)


def test_the_revaluation_at_a_later_date_is_the_closed_form_there():
    """Rolled to a date before the notice, the spot frozen, then moved with the volatility, the rates and the spread."""
    date = dt.date(2027, 2, 1)
    at = Revaluation(date, spots=(-0.2, 0.0, 0.1), vols=(0.0, 0.05), rates=(0.0, 50.0), spreads=(0.0, 100.0))
    out = review(_sheet(), CALL.isoformat(), flat_ctx(), settings=SETTINGS, seed=11, at=at)
    assert out.date == date and len(out.cells) == 24
    for c in out.cells:
        r, f = R + 1e-4 * c.rates, 1e-4 * c.spread
        want = _going_on(date, 1 + c.spot, VOL + c.vol, r, f)
        _close(c.going_on, want, c.gap_se)
        assert c.called == pytest.approx(_called(date, r, f), rel=1e-6)
        assert c.gap == pytest.approx(c.going_on - c.called, abs=1e-9)
    low, high = min(out.cells, key=lambda c: c.gap), max(out.cells, key=lambda c: c.gap)
    assert low.spot == -0.2 and high.spot == 0.1


def test_a_coupon_paid_before_the_date_is_not_in_the_note_s_value():
    sheet = _sheet(**{"coupon.frequency_months": 3, "coupon.rate": 4 * CPN, "issuer_call.first_call_months": 6})
    date = dt.date(2027, 2, 1)  # after the first coupon, of 27 January
    out = review(
        sheet, CALL.isoformat(), flat_ctx(), settings=SETTINGS, seed=11, at=Revaluation(date, spots=(0.0, 0.01))
    )
    assert out.cells[0].called == pytest.approx(_called(date), rel=1e-6)


def test_the_date_is_a_business_day_and_the_grid_is_bounded():
    with pytest.raises(ValueError, match="not a business day"):
        Revaluation(dt.date(2027, 1, 31)).roll_days(VALUATION)
    assert Revaluation(VALUATION).roll_days(VALUATION) == 0
    with pytest.raises(ValueError, match="at most"):
        Revaluation(spots=tuple(np.linspace(-0.3, 0.3, 11)), vols=(0.0, 0.1), rates=(0.0, 1.0, 2.0), spreads=(0, 1))
    with pytest.raises(ValueError, match="no issuer's call on 2027-04-28"):
        review(_sheet(), "2027-04-28", flat_ctx(), settings=SETTINGS)


def _running_callable():
    """A 25 % coupon, worth calling almost anywhere: its value far below the initial fixing is the issuer's call there."""
    return preset(
        "callable_reverse_convertible",
        **{
            "general.strike_date": VALUATION,
            "general.maturity_months": 24,
            "general.pay_lag": 0,
            "coupon.frequency_months": 3,
            "coupon.rate": 0.25,
            "issuer_call.first_call_months": 3,
            "issuer_call.notice_days": 0,
            "wrapper.solve": "upfront",
        },
    )


def _smile_ctx():
    """The SPX calibration's surface on the flat curves: far below the spot, the local volatility is not the base's."""
    return dataclasses.replace(flat_ctx(), surface=PricingContext.from_calibration(SPX_CALIBRATION).surface)


def _pde(sheet, spot: float, first: int) -> float:
    """The note after a spot move under sticky moneyness: the same local vol in moneyness, the initial fixing kept."""
    surface = _smile_ctx().surface

    def local_vol(t, S):
        return np.sqrt(surface.local_var(np.log(S / (S0 * np.exp((R - Q) * t))), max(t, 1 / 365)))

    product = compile_sheet(sheet, VALUATION)
    times = [float(t) for t in build_timeline(product.program, Clock(VALUATION, product.calendar)).event_times if t > 0]
    coupons = [(t, 0.25 / 4) for t in times]
    calls = [(t, 1.0) for t in times[first:-1]]
    final = lambda perf: np.minimum(spot * perf, 1.0)  # noqa: E731
    return 100 * callable_note(final, times[-1], coupons, calls, r=R, q=Q, vol=0.25, local_vol=local_vol)


SMILE = RiskSettings(model="lv", n_paths=40_000, engine="numpy")


def test_a_large_move_fits_the_issuer_s_policy_where_it_lands():
    """30 % lower, the base's policy, fitted on paths that fell there in a crash of their own, keeps a note worth calling
    and overstates it by 2.6 % of notional; fitted where the move lands, it is the PDE's."""
    sheet = _running_callable()
    product = compile_sheet(sheet, VALUATION)
    k = next_calls(product.program, build_timeline(product.program, Clock(VALUATION, product.calendar)))[0]
    call = str(product.program.events[k].when.value)
    at = Revaluation(spots=(-0.3, -0.15, 0.0, 0.1))
    out = review(sheet, call, _smile_ctx(), settings=SMILE, seed=11, at=at)
    for c in out.cells:
        want = _pde(sheet, 1 + c.spot, 1)
        assert abs(c.going_on - want) <= 4 * c.gap_se + 0.10, (c, want)


def test_the_scenarios_the_var_and_the_ladder_fit_it_too():
    sheet = _running_callable()
    group = RiskGroup("SPX", Book([Position("note", sheet, 1.0)]), _smile_ctx(), 11)
    want = _pde(sheet, 0.7, 0) - _pde(sheet, 1.0, 0)
    sc = run_scenarios([group], [Scenario("crash", "", Shock(spot={"*": -0.3}))], SMILE, spot_vol_grid=False)
    got, se = sc.positions[0]["pnl"]["crash"]
    assert abs(got - want) <= 4 * se + 0.10, (got, want, se)
    of_var = revalue_many([group], {"crash": Shock(spot={"*": -0.3})}, SMILE)["pnl"]["crash"]
    assert of_var == pytest.approx((got, se))
    options = LadderOptions(points=(-0.3, 0.0), rules=("sticky_moneyness",), tenors=False)
    values = ladder([group], options, SMILE).positions[0]["values"]
    pnl, se = values["pnl@sticky_moneyness@-0.3000"]
    assert abs(pnl - want) <= 4 * se + 0.10, (pnl, want, se)
    delta, se = values["delta@sticky_moneyness@-0.3000"]
    exact = (_pde(sheet, 0.707, 0) - _pde(sheet, 0.693, 0)) / 2  # per 1 % of the spot there
    assert abs(delta - exact) <= 4 * se + 0.02, (delta, exact, se)


def test_the_call_probability_is_the_closed_form_of_the_one_call():
    """The issuer decides on the notice date: it calls where the coupon and the put left are worth more than the price."""
    sheet = _sheet()
    product = compile_sheet(sheet, VALUATION)
    s = schedule(product, BlackScholesModel(VOL), FLAT, wrapper(sheet, product), 80_000, 3, 20_000)
    tn = YEARS(NOTICE)
    tail, pay = YEARS(END, NOTICE), YEARS(CALL, NOTICE)

    def gap(x):
        put = float(black_price(x * np.exp((R - Q) * tail), 1.0, tail, VOL, 1.0, "put"))
        return np.exp(-R * tail) * (1 + CPN - put) - np.exp(-R * pay)

    boundary = cast(float, brentq(gap, 0.5, 2.0))  # the root alone (full_output is off)
    want = 1 - prob_below(boundary * S0, tn)
    (call,) = s.calls
    assert call.call_date == CALL.isoformat() and s.called == call.probability
    assert s.expected_call == CALL.isoformat()
    assert abs(call.probability - want) <= 4 * np.sqrt(want * (1 - want) / 80_000) + 0.01, (call.probability, want)
    end = want * YEARS(CALL) + (1 - want) * YEARS(END)
    assert abs((dt.date.fromisoformat(s.expected_end) - VALUATION).days / 365 - end) < 0.01


def test_the_unwinding_is_priced_at_the_cost_table_s_half_spreads():
    on = Branch(99.0, 0.1, 30.0, -40.0, 2.0, 5.0, {"SPX": 10.0, "NVDA": 20.0})
    called = Branch(98.0, 0.1, 0.0, 0.0, 1.0, 1.0, {"SPX": 0.0, "NVDA": 0.0})
    rows = {"future_ticks": 2.0, "cash_bp": 4.0, "irs_bp": 0.5, "deposit_bp": 2.0, "otc_vol_points": 0.25}
    lines = {x.risk: x for x in unwind(on, called, rows, {"SPX": 5000.0, "NVDA": 150.0})}
    assert lines["delta|SPX"].instrument == "ES"
    assert lines["delta|SPX"].cost == pytest.approx(1000.0 * 2 * 0.25 / 5000)  # 10 per 1 %: 1000 of the index
    assert lines["delta|NVDA"].cost == pytest.approx(2000.0 * 4e-4) and lines["delta|NVDA"].instrument == "cash"
    assert lines["vega"].cost == pytest.approx(40 * 0.25)
    assert lines["rho"].cost == pytest.approx(0.5) and lines["spread"].cost == pytest.approx(8.0)
    assert lines["spread"].amount == 4.0


def test_the_decision_counts_the_unwinding():
    assert decision(1.0, 0.1) == "call" and decision(1.0, 0.1, 0.95) == "close" and decision(1.0, 0.1, 2.0) == "keep"


def test_a_note_on_the_rates_alone_has_no_vega_to_unwind():
    note = preset(
        "callable_fixed_coupon_note",
        **{"general.strike_date": VALUATION, "wrapper.solve": "upfront", "coupon.rate": 0.045},
    )
    ctx = dataclasses.replace(flat_ctx(), rates={"a": 0.03, "sigma": 0.008, "rho": 0.0, "particles": 2_000})
    out = review(
        note,
        "2027-10-27",
        ctx,
        settings=RiskSettings(n_paths=4_000, engine="numpy"),
        seed=5,
        vega=False,
    )
    assert out.going_on.vega == 0.0 and abs(out.going_on.delta) < 1e-3
    assert out.going_on.rho < out.called.rho < 0
