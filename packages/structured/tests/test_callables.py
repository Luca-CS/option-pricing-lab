"""Issuer-callable products: the mask, the compiler's call dates and notice, the presets, the coupon solved by
refitting the policy, and the compiled products against the PDE with memory and knock-in layers (4 SE plus the
policy's bias)."""

import datetime as dt

import numpy as np
import pytest
from _callable_refs import callable_layers, callable_note
from _quotes import desk_of, some
from _structured_refs import FLAT, VOL, Q, R, flat_context

from optlab.core import BlackScholesModel
from optlab.structured.compiler import compile_sheet
from optlab.structured.costs import CostInputs
from optlab.structured.lifecycle import events
from optlab.structured.presets import preset
from optlab.structured.pricer import price_many
from optlab.structured.profile import profile
from optlab.structured.quote import quote
from optlab.structured.schema import TermSheetError, describe
from optlab.structured.script.nodes import IssuerCall
from optlab.structured.script.timeline import Clock, build_timeline

VALUATION = "2026-10-27"
CALLABLES = (
    "callable_reverse_convertible",
    "callable_barrier_reverse_convertible",
    "callable_phoenix",
    "callable_fixed_coupon_note",
)
BIAS = 0.05  # % of notional: the policy's bias allowed on top of 4 SE


def times_of(product):
    timeline = build_timeline(product.program, Clock(product.valuation, product.calendar))
    return timeline


@pytest.mark.parametrize("name", CALLABLES)
def test_each_callable_preset_compiles_with_its_calls_and_state(name):
    product = compile_sheet(preset(name), VALUATION)
    assert product.program.has_issuer_call
    assert product.program.states
    assert "call pay" in product.script
    prof = profile(product.program, times_of(product))
    assert prof.product_class == "issuer_callable"


def test_the_notice_date_comes_before_each_call_and_holds_the_state():
    product = compile_sheet(preset("callable_phoenix"), VALUATION)
    assert product.program.states == ("notice_perf", "missed")
    events = product.script.split("\nevent ")
    notices = [e for e in events if "notice_perf =" in e]
    calls = [e for e in events if "call pay" in e]
    assert len(notices) == len(calls) == 8  # quarterly from one year to the date before maturity, 3 years
    no_notice = compile_sheet(preset("callable_phoenix", **{"issuer_call.notice_days": 0}), VALUATION)
    assert no_notice.program.states == ("perf", "missed")


def test_a_daily_knock_in_is_part_of_the_state():
    product = compile_sheet(preset("callable_barrier_reverse_convertible"), VALUATION)
    assert product.program.states == ("notice_perf", "notice_breached")


def test_the_call_dates_are_checked():
    with pytest.raises(TermSheetError, match="must be a call date"):
        preset("callable_phoenix", **{"issuer_call.first_call_months": 13})
    with pytest.raises(TermSheetError, match="must be a call date"):
        preset("callable_phoenix", **{"issuer_call.first_call_months": 36})


def test_the_builder_describes_the_issuer_call():
    d = describe("callable")
    names = [s["name"] for s in d["sections"]]
    assert "issuer_call" in names
    assert "autocall" not in names


def _flat_sheet(name, **changes):
    """No pay lag and no notice, so the PDE's dates are the script's."""
    return preset(name, **{"general.pay_lag": 0, "issuer_call.notice_days": 0, "wrapper.solve": "upfront", **changes})


def _pde(product, coupon, barrier, final, memory=False, ki=None):
    timeline = times_of(product)
    pays = [t for t in timeline.event_times if t > 0]
    T = pays[-1]
    calls = {}
    for ev, t in zip(product.program.events, timeline.event_times):
        if any(isinstance(s, IssuerCall) for s in ev.body):
            calls[t] = 1.0
    daily = None
    if ki is not None:
        daily = [t for t in timeline.sim_times if 0 < t <= T]
    return 100 * callable_layers(
        T, pays, coupon, barrier, calls, final, memory=memory, ki=ki, daily=daily, r=R, q=Q, vol=VOL
    )


def test_a_callable_phoenix_with_memory_against_the_pde():
    sheet = _flat_sheet("callable_phoenix", **{"coupon.rate": 0.09})
    product = compile_sheet(sheet, VALUATION)
    (res,) = price_many(
        product.program,
        BlackScholesModel(VOL),
        FLAT,
        [{}],
        n_paths=100_000,
        seed=5,
        valuation=product.valuation,
        calendar=product.calendar,
    )
    ref = _pde(product, 0.09 / 4, 0.7, lambda p, k: np.where(p < 0.6, p, 1.0), memory=True)
    assert ref - 4 * res.stderr < res.price < ref + 4 * res.stderr + BIAS, (res.price, ref, res.stderr)


def test_a_callable_brc_with_a_daily_knock_in_against_the_pde():
    sheet = _flat_sheet("callable_barrier_reverse_convertible", **{"coupon.rate": 0.08})
    product = compile_sheet(sheet, VALUATION)
    (res,) = price_many(
        product.program,
        BlackScholesModel(VOL),
        FLAT,
        [{}],
        n_paths=100_000,
        seed=6,
        valuation=product.valuation,
        calendar=product.calendar,
    )
    ref = _pde(product, 0.02, 0.0, lambda p, k: np.where(k, np.minimum(p, 1.0), 1.0), ki=0.7)
    assert ref - 4 * res.stderr < res.price < ref + 4 * res.stderr + BIAS, (res.price, ref, res.stderr)


def test_the_coupon_is_solved_by_refitting_the_policy():
    ctx = flat_context()
    q = quote(preset("callable_phoenix"), ctx, n_paths=40_000, control=None)
    passes = q.result.timings["solve_passes"]
    assert 2 <= len(passes) <= 6
    assert abs(passes[-1] - passes[-2]) < 1e-5
    # the solved coupon prices the note at its target under a policy fitted at that coupon
    product = compile_sheet(preset("callable_phoenix"), ctx.valuation)
    (at,) = price_many(
        product.program,
        ctx.model("lv", 3.0),
        ctx.market,
        [{"cpn": passes[-1]}],
        n_paths=40_000,
        seed=q.decision.seed,
        batch=q.decision.batch,
        valuation=product.valuation,
        calendar=product.calendar,
    )
    assert abs(at.price - 98.0) < 4 * at.stderr


def test_the_desk_price_of_a_callable_refits_each_line_at_the_solved_coupon():
    """Every line of the desk price fits its own policy at the coupon (the base's, SLV's, the overvol's), and the coupon
    is solved again until it stops moving; the client price is then the target."""
    ctx = flat_context()
    q = quote(
        preset("callable_phoenix"),
        ctx,
        model="lv",
        control=None,
        n_paths=20_000,
        batch=10_000,
        costs=CostInputs({"vol": 0.005}),
    )
    desk = q.desk
    assert desk is not None and len(desk.call_passes) >= 2
    assert abs(desk.call_passes[-1] - desk.call_passes[-2]) < 1e-5 * 0.25
    assert abs(desk.final_price - 98.0) < 1e-6
    assert any(line.key == "vol" for line in desk.lines)


def _with_bias(side, solve, **changes):
    sheet = _flat_sheet("callable_reverse_convertible", **{"wrapper.solve": solve, **changes})
    return quote(
        sheet,
        flat_context(),
        model="lv",
        control=None,
        n_paths=20_000,
        batch=10_000,
        costs=CostInputs(side=side),
        exercise_bias=True,
    )


def test_the_exercise_bias_is_shown_on_a_sale_and_kept_back_on_a_purchase():
    """The gap of the dual bound: on the desk's side when it sells, so it costs nothing; against it when it buys, so the
    price has it and the coupon asked is higher by what it is worth."""
    sold, bought = _with_bias("sell", "coupon"), _with_bias("buy", "coupon")
    target = 100 - 100 * sold.product.sheet.get("wrapper.margin")
    for q in (sold, bought):
        assert abs(desk_of(q).final_price - target) < 1e-6
    shown, kept = desk_of(sold).line("exercise_bias"), desk_of(bought).line("exercise_bias")
    assert shown.cost == 0.0 and shown.coupon_bp == 0.0 and -0.3 < some(shown.gap) <= 0.0
    assert 0.0 < kept.cost == some(kept.gap) < 0.3 and some(kept.coupon_bp) > 0.0
    plain = quote(
        _flat_sheet("callable_reverse_convertible", **{"wrapper.solve": "coupon"}),
        flat_context(),
        model="lv",
        control=None,
        n_paths=20_000,
        batch=10_000,
        costs=CostInputs(),
    )
    assert plain.coupon_rate == sold.coupon_rate and "exercise_bias" not in {x.key for x in desk_of(plain).lines}


def test_the_exercise_bias_brackets_the_pde_on_a_purchase():
    """At a given coupon, the price less the gap is under the note's value with the issuer's best calls, the price above."""
    q = _with_bias("buy", "upfront", **{"coupon.rate": 0.08})
    desk = desk_of(q)
    line = desk.line("exercise_bias")
    gap = some(line.gap)
    ref = _pde(q.product, 0.08 / 4, 0.0, lambda p, k: np.minimum(p, 1.0))
    assert desk.base_price > ref - 4 * desk.base_se
    assert desk.base_price - gap < ref + 4 * np.hypot(desk.base_se, line.se)
    provisions = sum(x.cost for x in desk.lines if x.in_price and x.key != "exercise_bias")
    assert desk.final_price == pytest.approx(desk.base_price - provisions - gap)


def test_the_exercise_bias_says_when_it_does_not_apply():
    q = _with_bias("sell", "upfront", **{"wrapper.format": "swap", "coupon.rate": 0.08})
    assert "exercise_bias" not in {x.key for x in desk_of(q).lines}
    assert any("no exercise bias line: no dual bound for the swap format" in w for w in q.warnings)


# --- a running note ---

STRIKE = "2026-01-15"


def _running(notice, **changes):
    return preset(
        "callable_reverse_convertible",
        **{
            "general.strike_date": STRIKE,
            "coupon.rate": 0.12,
            "issuer_call.first_call_months": 3,
            "issuer_call.notice_days": notice,
            "wrapper.solve": "upfront",
            **changes,
        },
    )


def _fixings(until, level=100.0, start=STRIKE):
    first, last = dt.date.fromisoformat(start), dt.date.fromisoformat(until)
    return {"SPX": {(first + dt.timedelta(days=i)).isoformat(): level for i in range((last - first).days + 1)}}


def _value(sheet, valuation, fixings=None, n_paths=40_000, **kwargs):
    product = compile_sheet(sheet, valuation)
    (r,) = price_many(
        product.program,
        BlackScholesModel(VOL),
        FLAT,
        [{}],
        n_paths=n_paths,
        seed=5,
        valuation=product.valuation,
        calendar=product.calendar,
        fixings=fixings,
        **kwargs,
    )
    return r, product


def test_a_running_callable_without_notice_against_the_pde():
    """Valued past two call dates, the spot at its strike: the PDE of what is left, the calls that lapsed gone."""
    valuation = "2026-10-27"
    r, product = _value(_running(0), valuation, _fixings(valuation), n_paths=100_000)
    tl = times_of(product)
    left = [(round(float(t), 9), round(float(p), 9)) for t, p in zip(tl.event_times, tl.pay_times) if t > 0]
    last, pay_last = left[-1]
    # paid five business days after the observation: the flow's value at its observation
    late = [np.exp(-R * (p - t)) for t, p in left]
    ref = callable_note(
        lambda perf: np.exp(-R * (pay_last - last)) * np.minimum(perf, 1.0),
        last,
        [(t, 0.03 * f) for (t, _), f in zip(left, late)],
        [(t, f) for (t, _), f in zip(left[:-1], late)],
        r=R,
        q=Q,
        vol=VOL,
    )
    assert abs(r.price - 100 * ref) < 4 * r.stderr + BIAS, (r.price, 100 * ref, r.stderr)


def test_a_running_callable_is_the_fresh_note_of_what_is_left():
    """On a call date whose notice lapsed, the spot at its strike: the fresh note of the remaining dates, number for
    number, and the coupon of the day, still to be paid."""
    valuation = "2026-10-15"
    running, product = _value(_running(5), valuation, _fixings(valuation))
    fresh, _ = _value(_running(5, **{"general.strike_date": valuation, "general.maturity_months": 15}), valuation)
    assert product.program.has_issuer_call
    coupon = 3.0 * np.exp(-R * 7 / 365)  # five business days from a Thursday
    assert running.price == pytest.approx(fresh.price + coupon, abs=1e-6)


def test_the_call_of_the_day_is_still_open():
    """On the notice date the issuer has the close to decide: the call is in, and lapses the day after."""
    sheet = _running(5)
    for day, calls in (("2026-07-08", 6), ("2026-07-09", 5)):  # the notice of the call of 15 July
        assert compile_sheet(sheet, day).script.count("call pay") == calls


def test_a_called_note_is_worth_its_redemption_until_it_is_paid():
    sheet = _running(5, **{"issuer_call.notice_given": "2026-07-01"})
    before, product = _value(sheet, "2026-06-30", _fixings("2026-06-30"))
    assert product.program.has_issuer_call  # the day before the notice, nobody knows
    assert before.price == _value(_running(5), "2026-06-30", _fixings("2026-06-30"))[0].price
    for day, flow in (("2026-07-01", 21), ("2026-07-20", 2)):  # paid on 22 July, five business days after 15 July
        r, product = _value(sheet, day, _fixings(day))
        assert not product.program.has_issuer_call
        assert r.price == pytest.approx(103.0 * np.exp(-R * flow / 365), abs=1e-6)
    assert _value(sheet, "2026-12-01", _fixings("2026-12-01"))[0].price == 0.0
    past = [(e.date.isoformat(), e.kind, e.amount) for e in events(sheet, _fixings("2026-12-01"), "2026-12-01")]
    assert past == [
        ("2026-04-15", "coupon_paid", 3.0),
        ("2026-07-15", "coupon_paid", 3.0),
        ("2026-07-15", "called", 100.0),
    ]


def test_a_called_snowball_pays_its_coupons_since_the_issue():
    sheet = preset(
        "callable_reverse_convertible",
        **{
            "general.strike_date": STRIKE,
            "coupon.type": "snowball",
            "coupon.rate": 0.12,
            "issuer_call.frequency_months": 3,
            "issuer_call.notice_given": "2026-07-01",
            "wrapper.solve": "upfront",
        },
    )
    r, _ = _value(sheet, "2026-07-01", _fixings("2026-07-01"))
    assert r.price == pytest.approx(106.0 * np.exp(-R * 21 / 365), abs=1e-6)


def test_a_notice_longer_than_the_call_period_is_refused():
    with pytest.raises(TermSheetError, match="longer than the call period"):
        _running(19, **{"coupon.frequency_months": 1})
    _running(30)  # a quarter holds it


def test_the_notice_given_is_not_a_form_field():
    fields = [f["name"] for s in describe("callable")["sections"] for f in s["fields"]]
    assert "notice_days" in fields and "notice_given" not in fields
