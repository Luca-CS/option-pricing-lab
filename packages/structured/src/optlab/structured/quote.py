"""Quoting a term sheet: compile, profile, choose the model (policy), solve the coupon or the upfront, check."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np

from optlab.core.config import DEFAULT_SEED
from optlab.core.log import get_logger
from optlab.structured.cashflows import FundedSwap, Note, Swap, funding_periods
from optlab.structured.compiler import CompiledProduct, compile_sheet
from optlab.structured.context import PricingContext
from optlab.structured.costs import DeskPrice, desk_price, with_exercise_bias
from optlab.structured.hedges.instruments import BANK, LinearEnv, SpreadCurve
from optlab.structured.multiasset import BasketContext

if TYPE_CHECKING:
    from optlab.structured.greeks import Greeks
from optlab.structured.policy import PricingDecision, decide
from optlab.structured.pricer import StructuredResult, check_fixing_scale, history_times, price_many
from optlab.structured.profile import ProductProfile, profile
from optlab.structured.quanto import payment_warnings
from optlab.structured.replication import replication_result
from optlab.structured.schema import TermSheet, solves
from optlab.structured.script.nodes import Param, Program
from optlab.structured.script.printer import to_text
from optlab.structured.script.timeline import Clock, build_timeline
from optlab.structured.solve import combine, solve_affine, solve_with_policy


@dataclass
class Quote:
    product: CompiledProduct
    profile: ProductProfile
    decision: PricingDecision
    fmt: str
    result: StructuredResult  # at the solved (or given) coupon
    target: float | None  # price aimed at, in % (coupon mode)
    coupon_rate: float | None  # per annum
    coupon_rate_se: float | None
    upfront: float | None  # upfront mode: paid by the investor, in % (note: the price)
    margin: float  # in % of notional
    control: StructuredResult | None = None
    seconds: float = 0.0
    warnings: list = field(default_factory=list)
    greeks: Greeks | None = None  # at the solved coupon, with the policy model
    snapshot_id: str | None = None  # the market the quote was priced on
    mix_band: dict | None = None  # {mix: {"value", "se", "atm_error_bp"}}: coupon p.a. or upfront per SLV mix
    desk: DeskPrice | None = None  # base, lines and client price, when costs were asked
    reference: dict | None = None  # a swap's strike replicated on the smile, model-free: {"label", "strike"}

    @property
    def control_gap_se(self) -> float | None:
        if self.control is None:
            return None
        se = np.hypot(self.result.stderr, self.control.stderr)
        return (self.result.price - self.control.price) / se if se > 0 else float("inf")

    @property
    def strike(self) -> dict | None:
        """A variance or volatility swap's solved strike, in vol: the root of the solved variance strike (its error by
        the delta method), or the vol strike itself. None for another product or when the strike was not solved."""
        sheet = self.product.sheet
        if sheet.mask.name != "variance" or self.coupon_rate is None:
            return None
        if sheet.get("variance.type") == "variance":
            k = float(np.sqrt(max(self.coupon_rate, 0.0)))
            return {"value": k, "se": (self.coupon_rate_se or 0.0) / (2 * k) if k > 0 else None}
        return {"value": float(self.coupon_rate), "se": self.coupon_rate_se}

    @property
    def script(self) -> str:
        """The product's script with the solved coupon written in."""
        if self.coupon_rate is None or self.product.coupon_param is None:
            return self.product.script
        cpn = self.coupon_rate * self.product.coupon_scale
        p = self.product.program
        params = tuple(Param(x.name, cpn, x.line) if x.name == self.product.coupon_param else x for x in p.params)
        return to_text(Program(p.underlyings, params, p.events, p.states))

    def table(self) -> str:
        from optlab.structured.report import quote_table

        return quote_table(self)


LOG = get_logger(__name__)


def variance_reference(sheet: TermSheet, product: CompiledProduct, ctx) -> dict | None:
    """The strike of a fresh variance swap (or of its corridor) replicated on the smile by the log contract
    (`varswap.fair_variance`), in vol: model-free, with continuous monitoring and no cap. For a vol swap the same root
    is the strike before its convexity. None for another product, a basket, a running swap or a flat vol."""
    from optlab.structured.compiler import CORRIDOR_UP
    from optlab.structured.varswap import fair_variance

    if sheet.mask.name != "variance" or isinstance(ctx, BasketContext) or product.strike_date > product.valuation:
        return None
    if product.strike_date < product.valuation or np.isscalar(getattr(ctx, "surface", None)):
        return None
    params = product.program.param_values
    spot = float(ctx.market.spot)
    lower = params.get("floor", 0.0) * spot or None
    ceiling = params.get("ceiling")
    upper = None if ceiling is None or ceiling >= CORRIDOR_UP else ceiling * spot
    T = max(product.horizon, 1 / 365)
    k = float(np.sqrt(max(fair_variance(ctx.surface, ctx.market, T, lower, upper), 0.0)))
    vol = sheet.get("variance.type") == "volatility"
    label = "the replicated variance's root, before the vol swap's convexity" if vol else "replicated on the smile"
    return {"label": f"Log contract on the surface: {label}", "strike": k}


def _book_greeks(
    sheet: TermSheet,
    params: dict,
    fixings,
    ctx,
    decision: PricingDecision,
    slv_vega: bool,
    workers: int | None = None,
    funding: SpreadCurve | None = None,
):
    """Greeks of a running product or of a basket, through a one-position book (which keeps the fixings and bumps
    each name), converted to % of notional. For a basket, delta and vega are the sums over the names (all names
    moved together, to first order) and `per_name` holds each name; the SE of a sum adds the SEs in quadrature."""
    from optlab.structured.greeks import Greeks
    from optlab.structured.portfolio import Book, Position

    model = None if decision.method == "replication" else decision.model
    env = LinearEnv(funding={BANK: funding}) if funding is not None else None
    g = Book([Position("quote", sheet, 1.0, params=params, fixings=fixings)], env).greeks(
        ctx,
        model=model,
        n_paths=decision.n_paths,
        seed=decision.seed,
        batch=decision.batch,
        slv_vega=slv_vega,
        workers=workers,
    )
    scale = 100 / sheet.get("general.notional")

    def one(d) -> tuple[Any, Any]:
        return (scale * d["positions"][0], scale * d["positions_se"][0]) if d is not None else (None, None)

    if isinstance(ctx, BasketContext):
        per = {
            n: dict(zip(("delta", "delta_se"), one(g["delta"][n])), **dict(zip(("vega", "vega_se"), one(g["vega"][n]))))
            for n in g["delta"]
        }
        delta = sum(v["delta"] for v in per.values())
        delta_se = float(np.sqrt(sum(v["delta_se"] ** 2 for v in per.values())))
        vega = sum(v["vega"] for v in per.values())
        vega_se = float(np.sqrt(sum(v["vega_se"] ** 2 for v in per.values())))
        return Greeks(
            delta,
            delta_se,
            vega,
            vega_se,
            g["smoothing"],
            0.0,
            0.0,
            g["method"],
            g["model"],
            {},
            "basket: delta and vega summed over the names, see per_name",
            per_name=per,
        )
    delta, delta_se = one(g["delta"])
    vega, vega_se = one(g.get("vega"))
    return Greeks(
        delta,
        delta_se,
        vega,
        vega_se,
        g["smoothing"],
        0.0,
        0.0,
        g["method"],
        g["model"],
        {},
        g.get("note", "running product: Greeks through a one-position book, fixings kept"),
    )


def on_bank_curve(product) -> bool:
    """A note discounted on the bank's funding curve by tenor (`wrapper.issuer_curve`), a Quote's sheet included."""
    sheet = getattr(getattr(product, "product", None), "sheet", product)
    if not isinstance(sheet, TermSheet) or sheet.get("wrapper.format") != "note":
        return False
    return sheet.get("wrapper.issuer_curve") == "bank"


def wrapper(sheet: TermSheet, product: CompiledProduct, funding: SpreadCurve | None = None):
    """Note (issuer spread, over the bank's `funding` curve when the sheet asks for it), Swap (upfront only) or FundedSwap
    (floating leg until redemption) for a sheet."""
    if sheet.get("wrapper.format") == "note":
        if not on_bank_curve(sheet):
            return Note(sheet.get("wrapper.issuer_spread"))
        if funding is None:
            raise ValueError(
                "wrapper.issuer_curve = bank needs the bank's funding curve at the valuation date: give `funding`"
            )
        return Note(sheet.get("wrapper.issuer_spread"), funding)
    if sheet.get("wrapper.funding") != "floating":
        return Swap()
    g = sheet.get
    periods = funding_periods(
        product.strike_date,
        g("general.maturity_months"),
        g("wrapper.funding_frequency_months"),
        product.valuation,
        g("general.convention"),
        g("general.pay_lag"),
        product.calendar,
    )
    tl = build_timeline(product.program, Clock(product.valuation, product.calendar))
    return FundedSwap(g("wrapper.funding_spread"), periods, tuple(float(t) for t in tl.event_times))


def _mix_band(mixes, product, ctx, fmt, decision, prof, fixings, workers, margin, sheet) -> dict:
    """Coupon (or upfront) under SLV for each mixing fraction, and the ATM vol error of each recalibrated model."""
    from optlab.core.validation import mc_smile

    T = max(product.horizon, 1 / 365)
    T_check = min(T, ctx.t_max)
    F = float(ctx.market.F(T_check))
    out = {}
    for mix in mixes:
        model = ctx.slv_at_mix(mix, T)
        run = _pricer(
            product,
            ctx,
            fmt,
            decision,
            prof,
            "slv",
            "monte_carlo",
            fixings=fixings,
            workers=workers,
            model_object=model,
        )
        if solves(sheet):
            target = 100 - margin if fmt.name == "note" else -margin
            r0, r1 = run([{product.coupon_param: 0.0}, {product.coupon_param: 1.0}])
            x, x_se = solve_affine(r0, r1, target)
            value, se = product.coupon_rate(x), x_se / product.coupon_scale
        else:
            (r,) = run([{}])
            value, se = (r.price if fmt.name == "note" else r.price + margin), r.stderr
        iv, _ = mc_smile(model, ctx.market, T_check, [F], n_paths=200_000, rng=decision.seed)
        out[float(mix)] = {"value": value, "se": se, "atm_error_bp": (float(iv[0]) - ctx.atm_vol(T_check)) * 1e4}
    return out


def _pricer(
    product: CompiledProduct,
    ctx: PricingContext | BasketContext,
    fmt,
    decision: PricingDecision,
    prof: ProductProfile,
    model_name: str,
    method: str,
    n_paths: int | None = None,
    fixings: dict | None = None,
    workers: int | None = None,
    control_forwards: bool = False,
    fast: bool = False,
    model_object=None,
):
    program, valuation = product.program, product.valuation
    clock = Clock(valuation, product.calendar)
    timeline = build_timeline(program, clock)
    names = program.underlying_names
    history = history_times(fixings, names[0], clock) if len(names) == 1 else None
    if history:
        check_fixing_scale(history, ctx.market.spot, names[0])

    def run(param_sets, **extra):
        if method == "replication":
            assert not isinstance(ctx, BasketContext)  # noqa: S101 (narrows the type for pyright: replication prices one name)
            T_obs = prof.observation_times[-1] if prof.observation_times else timeline.horizon
            return [
                replication_result(program, timeline, ctx.surface, ctx.market, T_obs, fmt, p, history=history)
                for p in param_sets
            ]
        T = max(product.horizon, 1 / 365)
        if model_object is not None:
            model = model_object
        elif isinstance(ctx, BasketContext):
            model = ctx.model(model_name, T, names)
        else:  # `fast` only when asked, so that contexts with their own model(name, T) keep working
            model = ctx.model(model_name, T, fast=True) if fast else ctx.model(model_name, T)
        return price_many(
            program,
            model,
            ctx.market,
            param_sets,
            fmt,
            n_paths or decision.n_paths,
            decision.seed,
            decision.batch,
            valuation=valuation,
            fixings=fixings,
            calendar=product.calendar,
            workers=workers,
            control_forwards=control_forwards,
            **extra,
        )

    return run


def _refuse(sheet: TermSheet, ctx, product, basket: bool) -> None:
    """The term sheets a market cannot price: a running product asked for its coupon, a basket on a single name's
    market (or the reverse), a sheet on another name's market."""
    if product.strike_date < product.valuation and solves(sheet):
        raise ValueError("a running product has a fixed coupon: price it with wrapper.solve = 'upfront'")
    if basket != isinstance(ctx, BasketContext):
        raise ValueError("a worst-of term sheet needs a BasketContext, a single-name one a PricingContext")
    if not basket and getattr(ctx, "underlying", None) not in (None, *sheet.underlyings):
        raise ValueError(
            f"the market in use is {ctx.underlying}, the term sheet is on {sheet.underlyings[0]}: "
            "choose a market of that name"
        )


def _quote_greeks(sheet, product, ctx, decision, fmt, params, fixings, basket, slv_vega, workers, sticky, funding):
    """Delta and vega at the quoted coupon: the book's Greeks for a basket or a running product, else greeks()."""
    if basket or fixings:
        return _book_greeks(sheet, params, fixings, ctx, decision, slv_vega, workers, funding)
    from optlab.structured.greeks import greeks

    return greeks(
        product.program,
        ctx,
        decision.model,
        decision.method,
        params,
        fmt,
        product.valuation,
        decision.n_paths,
        decision.seed,
        decision.batch,
        slv_vega=slv_vega,
        calendar=product.calendar,
        workers=workers,
        sticky=sticky,
    )


def _with_costs(sheet, product, ctx, fmt, decision, prof, costs, aim, fixings, workers, fast, dual_run):
    """The desk price of a sheet, the coupon solved at `aim` when given; with a `dual_run` (the base's pricer), an issuer
    callable's exercise bias among its lines."""
    cpn, scale, issuer = product.coupon_param, product.coupon_scale, prof.product_class == "issuer_callable"

    def price(target, start):
        of = (product, ctx, fmt, decision, prof, costs, target, cpn, scale, fixings, workers, fast, start)
        return desk_price(*of)

    anchor = sheet.get("coupon.rate") * scale if issuer else None
    if dual_run is None or not issuer:
        return price(aim, anchor)
    size = (500, 100) if decision.n_paths < 100_000 else (1_000, 200)  # outer paths, continuations at each call
    return with_exercise_bias(price, dual_run, aim, cpn, scale, anchor, {"n_outer": size[0], "n_inner": size[1]})


def quote(
    sheet: TermSheet,
    ctx: PricingContext | BasketContext | None = None,
    model: str | None = None,
    control: str | None = "default",
    n_paths: int = 200_000,
    batch: int | None = 25_000,
    seed: int = DEFAULT_SEED,
    control_paths: int | None = None,
    fixings: dict | None = None,
    with_greeks: bool = False,
    slv_vega: bool = False,
    workers: int | None = None,
    control_forwards: bool = False,
    fast: bool = False,
    sticky: str = "moneyness",
    mix_band: tuple | None = None,
    costs=None,
    funding: SpreadCurve | None = None,
    exercise_bias: bool = False,
) -> Quote:
    """Price a term sheet with the policy model. In 'coupon' mode the coupon is solved so that the note price is
    100 - margin, or the swap upfront is -margin (zero upfront paid, the margin kept by the bank); in 'upfront' mode
    the coupon is given and the result is the note price, or the swap upfront paid by the investor (leg value +
    margin). A running product (strike date before the valuation date) needs its past `fixings`. `with_greeks`
    adds delta and vega with the policy model, on the same paths, at the solved coupon (under SLV, the vega needs
    `slv_vega=True`: the leverage is recalibrated on the shifted surfaces). `workers` runs the Monte Carlo batches
    on a process pool (same numbers bit for bit); `control_forwards` adds forward control variates to the Monte
    Carlo estimator; `fast` uses the grid-interpolated local vol and SLV models (fastmodels); `sticky` sets the
    smile dynamics of the delta (moneyness, strike or model). `mix_band`, e.g. (0, 0.25, 0.5, 0.75), reprices
    the product under SLV with the leverage recalibrated for each mixing fraction (same mode, seed and paths): the
    mix is not calibrated, and for autocalls it moves the coupon more than the SLV - LV gap. `costs` (costs.CostInputs) adds the desk's
    lines to the base price: the coupon is solved on the client price, or the upfront is that price, and `result` stays the base.
    `funding`: the bank's funding curve at the valuation date, for a note on it (`wrapper.issuer_curve`).
    `exercise_bias` adds to the desk's lines of an issuer callable what the dual bound leaves to its best calls (a nested
    simulation: up to a minute more)."""
    t0 = time.perf_counter()
    if ctx is None:
        raise TypeError("quote needs a market: a PricingContext (from_calibration(path), or the lake's context_at)")
    product = compile_sheet(sheet, ctx.valuation)
    basket = len(product.program.underlyings) > 1
    _refuse(sheet, ctx, product, basket)
    prof = profile(product.program, build_timeline(product.program, Clock(product.valuation, product.calendar)))
    payment_notes = payment_warnings(sheet, ctx)
    decision = decide(
        prof,
        ctx.t_max,
        model,
        control,
        n_paths,
        batch,
        seed,
        has_surfaces=getattr(ctx, "has_surfaces", True),
        has_rates=bool(getattr(ctx, "rates", None)),
    )
    fmt = wrapper(sheet, product, funding)
    margin = 100 * sheet.get("wrapper.margin")
    run = _pricer(
        product,
        ctx,
        fmt,
        decision,
        prof,
        decision.model,
        decision.method,
        fixings=fixings,
        workers=workers,
        control_forwards=control_forwards,
        fast=fast,
    )
    cpn = product.coupon_param
    target = rate = rate_se = upfront = desk = None
    if costs is not None and decision.model not in ("lv", "surface"):
        costs = None
        decision.warnings.append(
            f"no hedging costs under {decision.model.upper()}: they are measured on a base in local vol or replication"
        )
    if costs is not None:
        aim = (100 - margin if fmt.name == "note" else -margin) if solves(sheet) else None
        desk, base, x, x_se = _with_costs(
            sheet, product, ctx, fmt, decision, prof, costs, aim, fixings, workers, fast, run if exercise_bias else None
        )
        if aim is not None:
            target = aim
            result = base.at(x)
            assert x is not None and x_se is not None  # noqa: S101 (narrows the type for pyright: desk_price solves the coupon it aims at)
            rate, rate_se = product.coupon_rate(x), x_se / product.coupon_scale
            params = {cpn: x}
        else:
            result = base.at(None)
            upfront = desk.final_price if fmt.name == "note" else desk.final_price + margin
            params = {}
    elif solves(sheet) and prof.product_class == "issuer_callable":
        target = 100 - margin if fmt.name == "note" else -margin
        start = sheet.get("coupon.rate") * product.coupon_scale
        assert cpn is not None  # noqa: S101 (narrows the type for pyright: a sheet that solves has its coupon parameter)
        x, x_se, result, passes = solve_with_policy(run, cpn, target, start)
        result.timings = {**result.timings, "solve_passes": passes}
        rate, rate_se = product.coupon_rate(x), x_se / product.coupon_scale
        params = {cpn: x}
    elif solves(sheet):
        target = 100 - margin if fmt.name == "note" else -margin
        r0, r1 = run([{cpn: 0.0}, {cpn: 1.0}])
        x, x_se = solve_affine(r0, r1, target)
        result = combine(r0, r1, x)
        rate, rate_se = product.coupon_rate(x), x_se / product.coupon_scale
        params = {cpn: x}
    else:
        (result,) = run([{}])
        upfront = result.price if fmt.name == "note" else result.price + margin
        params = {}
    band = None
    if mix_band and decision.method == "monte_carlo" and not basket:
        band = _mix_band(mix_band, product, ctx, fmt, decision, prof, fixings, workers, margin, sheet)
    ctrl = None
    if desk is not None and decision.control in desk.model_results:  # on the base's paths already
        ctrl = desk.model_results[decision.control]
    elif decision.control:
        ctrl_run = _pricer(
            product,
            ctx,
            fmt,
            decision,
            prof,
            decision.control,
            "monte_carlo",
            control_paths or decision.n_paths,
            fixings,
            workers,
            fast=fast,
        )
        (ctrl,) = ctrl_run([params])
    warnings = list(decision.warnings) + payment_notes + (desk.warnings if desk else [])
    if isinstance(fmt, Note) and fmt.curve is not None:
        s, T = fmt.curve, product.horizon
        warnings.append(
            f"discounted on {s.entity}'s funding curve by tenor ({s.origin}): {1e4 * float(s.spread(T)):.0f} bp at maturity"
            f"{f', plus the spread of {1e4 * fmt.spread:.0f} bp' if fmt.spread else ''}"
        )
    if rate is not None and rate < 0:
        warnings.append(
            "the solved variance strike is negative: the margin is larger than the variance"
            if sheet.mask.name == "variance"
            else "the solved coupon is negative: the product cannot reach the target price with a coupon"
        )
    g = None
    if with_greeks:
        g = _quote_greeks(
            sheet, product, ctx, decision, fmt, params, fixings, basket, slv_vega, workers, sticky, funding
        )
    seconds = time.perf_counter() - t0
    LOG.info(
        "quote %s %s: %s, %s, %.2f s",
        sheet.mask.name,
        ", ".join(sheet.underlyings),
        decision.label,
        f"coupon {rate:.6f} p.a." if rate is not None else f"upfront {upfront:.4f} %",
        seconds,
    )
    if band:
        warnings += [
            f"mix {m:.2f}: the recalibrated SLV misses the ATM vol at the horizon by {b['atm_error_bp']:+.1f} "
            "bp (over 5 bp)"
            for m, b in band.items()
            if abs(b["atm_error_bp"]) > 5
        ]
    return Quote(
        product,
        prof,
        decision,
        fmt.name,
        result,
        target,
        rate,
        rate_se,
        upfront,
        margin,
        ctrl,
        seconds,
        warnings,
        g,
        getattr(ctx, "snapshot_id", None),
        band,
        desk,
        variance_reference(sheet, product, ctx),
    )
