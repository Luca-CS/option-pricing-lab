"""Declarative term-sheet schema: sections of fields, product masks and validated term sheets.

A mask (product type) exposes some sections and restricts some choices; a field may be visible only for some
values of another field (`visible_if`). `describe()` exports the visible form, so a front end can build its
inputs from the schema instead of duplicating the rules. Levels are fractions of the initial fixing (1.0 = 100 %),
rates are fractions per annum.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, cast

from optlab.core.instruments import _BY_ID, enabled_names


@dataclass(frozen=True)
class Field:
    name: str
    kind: str  # number, int, bool, choice, date, names (tuple of underlying names)
    default: Any
    label: str
    unit: str = ""
    choices: tuple = ()
    visible_if: tuple = ()  # ((dotted field, allowed values), ...), all must hold
    minimum: float | None = None
    maximum: float | None = None
    derived: bool = False  # read-only, computed from other fields
    life: bool = False  # written by the trade's life, never by a form: accepted in a sheet, left out of describe()


@dataclass(frozen=True)
class Section:
    name: str
    label: str
    fields: tuple

    def field(self, name: str) -> Field:
        return next(f for f in self.fields if f.name == name)


NOTICE_MAX = 18  # business days of notice per month between two issuer's calls: less than the shortest month has
LEVEL_MAX = 3.0  # levels are fractions of the initial fixing: 3.0 = 300 %
FRACTIONS = "levels and rates are fractions: 0.6 = 60 %, 0.08 = 8 % p.a."


def _v(path: str, *values) -> tuple:
    return ((path, values),)


SECTIONS = {
    s.name: s
    for s in [
        Section(
            "general",
            "General",
            (
                Field("basket", "choice", "single", "Underlying type", choices=("single", "worst_of")),
                Field(
                    "underlying",
                    "choice",
                    "SPX",
                    "Underlying",
                    choices=enabled_names(),
                    visible_if=_v("general.basket", "single"),
                ),
                Field(
                    "underlyings",
                    "names",
                    ("SPX", "SX5E"),
                    "Basket (worst-of)",
                    visible_if=_v("general.basket", "worst_of"),
                ),
                Field("notional", "number", 100.0, "Notional", minimum=0.0),
                Field(
                    "payment_currency",
                    "choice",
                    "native",
                    "Payment currency (native: of the first name)",
                    choices=("native", "USD", "EUR", "JPY", "GBP"),
                ),
                Field("strike_date", "date", None, "Strike date (default: valuation date)"),
                Field("maturity_months", "int", 24, "Maturity", "months", minimum=1),
                Field("pay_lag", "int", 5, "Payment lag", "business days", minimum=0),
                Field("calendar", "choice", "weekend", "Business-day calendar", choices=("weekend", "nyse", "eurex")),
                Field(
                    "convention",
                    "choice",
                    "modified_following",
                    "Roll convention",
                    choices=("modified_following", "following", "preceding", "unadjusted"),
                ),
            ),
        ),
        Section(
            "wrapper",
            "Wrapper",
            (
                Field("format", "choice", "note", "Format", choices=("note", "swap")),
                Field(
                    "issuer_spread",
                    "number",
                    0.0,
                    "Issuer funding spread",
                    "per annum",
                    minimum=-0.05,
                    maximum=0.2,
                    visible_if=_v("wrapper.format", "note"),
                ),
                Field(
                    "issuer_curve",
                    "choice",
                    "flat",
                    "Issuer curve (bank: its funding curve by tenor, the spread above added)",
                    choices=("flat", "bank"),
                    visible_if=_v("wrapper.format", "note"),
                ),
                Field(
                    "funding",
                    "choice",
                    "none",
                    "Funding leg",
                    choices=("none", "floating"),
                    visible_if=_v("wrapper.format", "swap"),
                ),
                Field(
                    "funding_spread",
                    "number",
                    0.0,
                    "Funding spread",
                    "per annum",
                    minimum=-0.05,
                    maximum=0.2,
                    visible_if=(("wrapper.format", ("swap",)), ("wrapper.funding", ("floating",))),
                ),
                Field(
                    "funding_frequency_months",
                    "int",
                    3,
                    "Funding frequency",
                    "months",
                    minimum=1,
                    visible_if=(("wrapper.format", ("swap",)), ("wrapper.funding", ("floating",))),
                ),
                Field("solve", "choice", "coupon", "Solve for", choices=("coupon", "upfront", "strike")),
                Field("margin", "number", 0.02, "Margin", "of notional", minimum=-0.5, maximum=0.5),
            ),
        ),
        Section(
            "autocall",
            "Autocall",
            (
                Field("frequency_months", "int", 3, "Call frequency", "months", minimum=1),
                Field("trigger", "number", 1.0, "Autocall trigger", "of initial", minimum=0.0, maximum=LEVEL_MAX),
                Field("step_down", "number", 0.0, "Step-down per call date", "of initial", minimum=0.0, maximum=1.0),
                Field("first_call", "int", 1, "First call date (non-call periods + 1)", minimum=1),
                Field(
                    "mechanism",
                    "choice",
                    "standard",
                    "Call condition",
                    choices=("standard", "asynchronous"),
                    visible_if=_v("general.basket", "worst_of"),
                ),
                Field(
                    "lizard", "bool", False, "Lizard: early redemption with a bonus if no close breached its barrier"
                ),
                Field(
                    "lizard_months",
                    "int",
                    12,
                    "Lizard date",
                    "months",
                    minimum=1,
                    visible_if=_v("autocall.lizard", True),
                ),
                Field(
                    "lizard_barrier",
                    "number",
                    0.75,
                    "Lizard barrier, every close",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("autocall.lizard", True),
                ),
                Field(
                    "lizard_coupon",
                    "number",
                    0.1,
                    "Lizard bonus",
                    "of notional",
                    minimum=0.0,
                    maximum=1.0,
                    visible_if=_v("autocall.lizard", True),
                ),
            ),
        ),
        Section(
            "issuer_call",
            "Issuer's call",
            (
                Field("first_call_months", "int", 12, "Non-call period", "months", minimum=1),
                Field(
                    "frequency_months",
                    "int",
                    3,
                    "Call frequency",
                    "months",
                    minimum=1,
                    visible_if=_v("coupon.type", "snowball"),
                ),
                Field(
                    "call_price",
                    "number",
                    1.0,
                    "Call price (the period's coupon paid besides)",
                    "of notional",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                ),
                Field("notice_days", "int", 5, "Notice", "business days", minimum=0, maximum=30),
                Field("notice_given", "date", None, "Notice of the call given on (none: not called)", life=True),
            ),
        ),
        Section(
            "coupon",
            "Coupon",
            (
                Field("type", "choice", "fixed", "Coupon type", choices=("none", "fixed", "conditional", "snowball")),
                Field(
                    "rate",
                    "number",
                    0.08,
                    "Coupon rate",
                    "per annum",
                    minimum=0.0,
                    maximum=1.0,
                    visible_if=_v("coupon.type", "fixed", "conditional", "snowball"),
                ),
                Field(
                    "frequency_months",
                    "int",
                    3,
                    "Coupon frequency",
                    "months",
                    minimum=1,
                    visible_if=_v("coupon.type", "fixed", "conditional"),
                ),
                Field(
                    "barrier",
                    "number",
                    0.7,
                    "Coupon barrier",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("coupon.type", "conditional"),
                ),
                Field("memory", "bool", True, "Memory", visible_if=_v("coupon.type", "conditional")),
            ),
        ),
        Section(
            "upside",
            "Upside",
            (
                Field("type", "choice", "none", "Upside", choices=("none", "call", "call_spread", "digital")),
                Field(
                    "strike",
                    "number",
                    1.0,
                    "Strike",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("upside.type", "call", "call_spread", "digital"),
                ),
                Field(
                    "participation",
                    "number",
                    1.0,
                    "Participation",
                    minimum=0.0,
                    maximum=10.0,
                    visible_if=_v("upside.type", "call", "call_spread"),
                ),
                Field(
                    "cap",
                    "number",
                    1.3,
                    "Cap",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("upside.type", "call_spread"),
                ),
                Field(
                    "digital_amount",
                    "number",
                    0.1,
                    "Digital amount",
                    "of notional",
                    minimum=0.0,
                    maximum=1.0,
                    visible_if=_v("upside.type", "digital"),
                ),
            ),
        ),
        Section(
            "downside",
            "Downside",
            (
                Field("type", "choice", "pdi", "Downside", choices=("none", "pdi", "geared_put")),
                Field(
                    "strike",
                    "number",
                    1.0,
                    "Put strike",
                    "of initial",
                    minimum=0.0,
                    maximum=2.0,
                    visible_if=_v("downside.type", "pdi", "geared_put"),
                ),
                Field(
                    "barrier",
                    "number",
                    0.6,
                    "Knock-in barrier",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("downside.type", "pdi"),
                ),
                Field(
                    "observation",
                    "choice",
                    "european",
                    "Barrier observation",
                    choices=("european", "daily"),
                    visible_if=_v("downside.type", "pdi"),
                ),
                Field(
                    "gearing",
                    "number",
                    None,
                    "Gearing (1 / strike)",
                    derived=True,
                    visible_if=_v("downside.type", "geared_put"),
                ),
            ),
        ),
        # Variance and volatility swaps (varswap.py): the notional is a vega notional, per vol point.
        Section(
            "variance",
            "Variance and volatility",
            (
                Field("type", "choice", "variance", "Swap on", choices=("variance", "volatility")),
                Field("strike", "number", 0.2, "Strike", "vol", minimum=0.01, maximum=2.0),
                Field("corridor", "choice", "none", "Corridor", choices=("none", "down", "up", "range")),
                Field(
                    "lower",
                    "number",
                    0.8,
                    "Corridor floor",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("variance.corridor", "up", "range"),
                ),
                Field(
                    "upper",
                    "number",
                    1.0,
                    "Corridor ceiling",
                    "of initial",
                    minimum=0.0,
                    maximum=LEVEL_MAX,
                    visible_if=_v("variance.corridor", "down", "range"),
                ),
                Field(
                    "cap",
                    "number",
                    2.5,
                    "Cap on the realised vol, times the strike (0: none)",
                    "",
                    minimum=0.0,
                    maximum=10.0,
                    visible_if=_v("variance.type", "variance"),
                ),
            ),
        ),
        # Accumulators and decumulators (compiler._accumulator_lines): N is the most the investor buys or sells at the
        # strike over the life, every day geared.
        Section(
            "accumulator",
            "Accumulator",
            (
                Field("direction", "choice", "accumulate", "The investor", choices=("accumulate", "decumulate")),
                Field("strike", "number", 0.9, "Strike", "of initial", minimum=0.01, maximum=LEVEL_MAX),
                Field(
                    "knock_out", "number", 1.05, "Knock-out, every close", "of initial", minimum=0.01, maximum=LEVEL_MAX
                ),
                Field("gearing", "number", 2.0, "Gearing beyond the strike", "", minimum=1.0, maximum=5.0),
                Field("settlement_months", "int", 1, "Settlement every", "months", minimum=1),
                Field("guarantee_months", "int", 0, "Guaranteed period, no knock-out", "months", minimum=0),
            ),
        ),
        # Empty takes the default of the groups and the size (defaults.py); a value overrides it, with its sign.
        Section(
            "costs",
            "Hedging costs",
            (
                Field("side", "choice", "sell", "The desk", choices=("sell", "buy")),
                Field("vol", "number", None, "Overvol", "vol points", minimum=-0.2, maximum=0.2),
                Field(
                    "skew",
                    "number",
                    None,
                    "Overskew, 90-110 % at 1 year",
                    "vol points",
                    minimum=-0.2,
                    maximum=0.2,
                ),
                Field(
                    "corr",
                    "number",
                    None,
                    "Overcorrel",
                    "points",
                    minimum=-0.5,
                    maximum=0.5,
                    visible_if=_v("general.basket", "worst_of"),
                ),
                Field(
                    "corr_skew",
                    "number",
                    None,
                    "Overcorrel skew: slope per standard deviation",
                    "points",
                    minimum=-0.5,
                    maximum=0.5,
                    visible_if=_v("general.basket", "worst_of"),
                ),
                Field("dividend", "number", None, "Overdiv", "of dividends", minimum=-1.0, maximum=1.0),
                Field("repo", "number", None, "Overrepo", "bp", minimum=-0.05, maximum=0.05),
                Field("spot", "number", None, "Delta bid-ask", "bp", minimum=-0.02, maximum=0.02),
                Field("slv_mix", "number", None, "SLV mix (not calibrated)", "", minimum=0.0, maximum=1.0),
                Field("min_spread", "number", None, "Digitals: minimum spread", "of initial", minimum=0.0, maximum=0.5),
                Field(
                    "rates_mean_reversion",
                    "number",
                    None,
                    "Rates mean reversion (stochastic rates reserve, an assumption)",
                    "per annum",
                    minimum=0.001,
                    maximum=0.5,
                    visible_if=_v("issuer_call.notice_days", *range(31)),
                ),
                Field(
                    "delta_max_coupon",
                    "number",
                    None,
                    "Delta max, coupon barrier",
                    "% per 1 %",
                    minimum=0.01,
                    maximum=100.0,
                    visible_if=_v("coupon.type", "conditional"),
                ),
                Field(
                    "delta_max_autocall",
                    "number",
                    None,
                    "Delta max, autocall trigger",
                    "% per 1 %",
                    minimum=0.01,
                    maximum=100.0,
                ),
                Field(
                    "delta_max_barrier",
                    "number",
                    None,
                    "Delta max, final barrier",
                    "% per 1 %",
                    minimum=0.01,
                    maximum=100.0,
                    visible_if=_v("downside.type", "pdi"),
                ),
                Field(
                    "delta_max_upside",
                    "number",
                    None,
                    "Delta max, upside digital",
                    "% per 1 %",
                    minimum=0.01,
                    maximum=100.0,
                    visible_if=_v("upside.type", "digital"),
                ),
            ),
        ),
    ]
}


@dataclass(frozen=True)
class Mask:
    name: str
    label: str
    sections: tuple
    choices: dict = field(default_factory=dict)  # dotted field → allowed choices under this mask
    hidden: tuple = ()  # dotted fields this mask does not show
    defaults: dict = field(default_factory=dict)  # dotted field → its default under this mask


MASKS = {
    "autocall": Mask(
        "autocall",
        "Autocallable",
        ("general", "wrapper", "autocall", "coupon", "downside", "costs"),
        {"coupon.type": ("fixed", "conditional", "snowball"), "wrapper.solve": ("coupon", "upfront")},
    ),
    "callable": Mask(
        "callable",
        "Issuer callable",
        ("general", "wrapper", "issuer_call", "coupon", "downside", "costs"),
        {"coupon.type": ("fixed", "conditional", "snowball"), "wrapper.solve": ("coupon", "upfront")},
        ("costs.delta_max_autocall",),
        {"general.maturity_months": 36},
    ),
    "bullet": Mask(
        "bullet",
        "Bullet (non-callable)",
        ("general", "wrapper", "coupon", "upside", "downside", "costs"),
        {"coupon.type": ("none", "fixed", "conditional"), "wrapper.solve": ("coupon", "upfront")},
        ("costs.delta_max_autocall",),
    ),
    "accumulator": Mask(
        "accumulator",
        "Accumulators and decumulators",
        ("general", "wrapper", "accumulator", "costs"),
        {"general.basket": ("single",), "wrapper.solve": ("upfront",)},
        ("wrapper.funding", "costs.min_spread", "costs.delta_max_autocall"),
        {
            "wrapper.format": "swap",
            "wrapper.solve": "upfront",
            "wrapper.margin": 0.01,
            "general.calendar": "nyse",
            "general.maturity_months": 12,
        },
    ),
    "variance": Mask(
        "variance",
        "Variance and volatility swaps",
        ("general", "wrapper", "variance", "costs"),
        {"general.basket": ("single",), "wrapper.format": ("swap",), "wrapper.solve": ("strike", "upfront")},
        ("wrapper.funding", "costs.min_spread", "costs.delta_max_autocall"),
        {
            "wrapper.format": "swap",
            "wrapper.solve": "strike",
            "wrapper.margin": 0.25,
            "general.calendar": "nyse",
            "general.maturity_months": 12,
        },
    ),
}


def solves(sheet: TermSheet) -> bool:
    """True when the quote solves a parameter (a coupon, or a swap's strike) rather than pricing the sheet as given."""
    return sheet.get("wrapper.solve") in ("coupon", "strike")


class TermSheetError(ValueError):
    pass


def _hint(f: Field) -> str:
    return f" ({FRACTIONS})" if f.unit in ("of initial", "per annum", "of notional") else ""


def _split(path: str) -> tuple[str, str]:
    parts = path.split(".")
    if len(parts) != 2 or not all(parts):
        raise TermSheetError(f"{path!r} is not a field path: use 'section.field', e.g. 'coupon.rate'")
    return parts[0], parts[1]


def _coerce(f: Field, value, path: str):
    if value is None:
        return None
    if f.kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TermSheetError(f"{path} must be a number, got {value!r}")
        value = float(value)
    elif f.kind == "int":
        if isinstance(value, bool) or not float(value).is_integer():
            raise TermSheetError(f"{path} must be an integer, got {value!r}")
        value = int(value)
    elif f.kind == "bool":
        if not isinstance(value, bool):
            raise TermSheetError(f"{path} must be true or false, got {value!r}")
    elif f.kind == "date":
        value = dt.date.fromisoformat(value) if isinstance(value, str) else value
    elif f.kind == "names":
        value = tuple(value)
        if not 2 <= len(value) <= 5 or len(set(value)) != len(value):
            raise TermSheetError(f"{path} needs 2 to 5 distinct names, got {value!r}")
        if not all(isinstance(n, str) and n.isidentifier() for n in value):
            raise TermSheetError(f"{path}: names must be identifiers (letters, digits, _), got {value!r}")
        return value
    if f.minimum is not None and cast(float, value) < f.minimum:
        raise TermSheetError(f"{path} = {value} is below the minimum {f.minimum}" + _hint(f))
    if f.maximum is not None and cast(float, value) > f.maximum:
        raise TermSheetError(f"{path} = {value} is above the maximum {f.maximum}" + _hint(f))
    return value


class TermSheet:
    """Validated values of the visible fields of a mask, as {section: {field: value}}."""

    def __init__(self, mask: str, values: dict | None = None, strict: bool = True):
        if mask not in MASKS:
            raise TermSheetError(f"unknown product type {mask!r}, expected one of {', '.join(MASKS)}")
        self.mask = MASKS[mask]
        given = {s: dict(v) for s, v in (values or {}).items()}
        if not strict:  # a form switched to another product shape keeps the sections the new one has
            given = {s: v for s, v in given.items() if s in self.mask.sections or s not in SECTIONS}
        for s in given:
            if s not in self.mask.sections:
                raise TermSheetError(
                    f"section {s!r} is not part of the {mask} mask (sections: {', '.join(self.mask.sections)})"
                )
        self.values: dict = {}
        # defaults first, so that visibility can be evaluated on the merged values
        for s in self.mask.sections:
            sec = SECTIONS[s]
            unknown = set(given.get(s, {})) - {f.name for f in sec.fields}
            if unknown:
                raise TermSheetError(f"unknown field(s) in {s}: {', '.join(sorted(unknown))}")
            own = self.mask.defaults
            self.values[s] = {
                f.name: given.get(s, {}).get(f.name, own.get(f"{s}.{f.name}", f.default)) for f in sec.fields
            }
        for s in self.mask.sections:
            for f in SECTIONS[s].fields:
                path = f"{s}.{f.name}"
                visible = self.visible(path)
                if not visible:
                    default = self.mask.defaults.get(path, f.default)
                    if strict and f.name in given.get(s, {}) and given[s][f.name] != default:
                        cond = ", ".join(f"{p} in {v}" for p, v in f.visible_if)
                        raise TermSheetError(f"{path} is not used here (it needs {cond})")
                    del self.values[s][f.name]
                    continue
                if f.derived:
                    if f.name in given.get(s, {}):
                        raise TermSheetError(f"{path} is computed, it cannot be set")
                    continue
                v = _coerce(f, self.values[s][f.name], path)
                allowed = self.mask.choices.get(path, f.choices)
                if f.kind == "choice" and v not in allowed:
                    raise TermSheetError(
                        f"{path} = {v!r} is not allowed for the {self.mask.name} mask (choices: {', '.join(allowed)})"
                    )
                self.values[s][f.name] = v
        if self.visible("downside.gearing"):
            self.values["downside"]["gearing"] = 1.0 / self.values["downside"]["strike"]
        self._check()

    def visible(self, path: str) -> bool:
        s, name = _split(path)
        if s not in self.mask.sections:
            return False
        if path in self.mask.hidden:
            return False
        f = SECTIONS[s].field(name)
        for dep, allowed in f.visible_if:
            ds, dn = dep.split(".")
            if ds not in self.values or self.values[ds].get(dn) not in allowed:
                return False
        return True

    def get(self, path: str, default=None):
        s, name = _split(path)
        return self.values.get(s, {}).get(name, default)

    def _check(self):
        m = self.get("general.maturity_months")
        for freq in ("coupon.frequency_months", "autocall.frequency_months", "wrapper.funding_frequency_months"):
            f = self.get(freq)
            if f is not None and m % f:
                raise TermSheetError(f"the maturity ({m} months) must be a multiple of {freq} ({f} months)")
        if self.get("downside.type") == "pdi" and self.get("downside.barrier") > self.get("downside.strike"):
            raise TermSheetError("the knock-in barrier must be at or below the put strike")
        if self.get("downside.type") == "geared_put" and self.get("downside.strike") <= 0:
            raise TermSheetError("the geared put needs a positive strike")
        if self.get("upside.type") == "call_spread" and self.get("upside.cap") <= self.get("upside.strike"):
            raise TermSheetError("the cap must be above the call strike")
        if self.get("wrapper.solve") == "strike" and self.mask.name != "variance":
            raise TermSheetError("only a variance or volatility swap solves its strike: use 'coupon' or 'upfront'")
        if self.get("wrapper.solve") == "coupon" and self.get("coupon.type", "none") == "none":
            raise TermSheetError("there is no coupon to solve for: use wrapper.solve = 'upfront'")
        if self.mask.name == "accumulator":
            k, ko = self.get("accumulator.strike"), self.get("accumulator.knock_out")
            if self.get("accumulator.direction") == "accumulate" and ko <= k:
                raise TermSheetError("an accumulator's knock-out must be above its strike")
            if self.get("accumulator.direction") == "decumulate" and ko >= k:
                raise TermSheetError("a decumulator's knock-out must be below its strike")
            if m % self.get("accumulator.settlement_months"):
                raise TermSheetError(
                    f"the maturity ({m} months) must be a multiple of the settlement ({self.get('accumulator.settlement_months')} months)"
                )
            if self.get("accumulator.guarantee_months") >= m:
                raise TermSheetError("the guaranteed period must end before the maturity")
        if self.get("variance.corridor") == "range" and self.get("variance.lower") >= self.get("variance.upper"):
            raise TermSheetError("the corridor's floor must be below its ceiling")
        self._check_product(m)

    def _check_product(self, m: int):
        """An autocall's own rules: its first call and its lizard on a call date; an issuer callable's call dates."""
        if self.mask.name == "callable":
            freq = (
                self.get("issuer_call.frequency_months")
                if self.get("coupon.type") == "snowball"
                else self.get("coupon.frequency_months")
            )
            first = self.get("issuer_call.first_call_months")
            if first % freq or first >= m:
                raise TermSheetError(
                    f"issuer_call.first_call_months = {first} must be a call date: a multiple of {freq} months "
                    f"before the maturity ({m})"
                )
            if m % freq:
                raise TermSheetError(f"the maturity ({m} months) must be a multiple of the call frequency ({freq})")
            notice = self.get("issuer_call.notice_days")
            if notice > NOTICE_MAX * freq:  # a call's notice would fall before the previous call date
                raise TermSheetError(
                    f"issuer_call.notice_days = {notice} is longer than the call period: at most {NOTICE_MAX} business "
                    f"days per month between two calls ({freq})"
                )
        if self.mask.name == "autocall":
            n_calls = m // self.get("autocall.frequency_months")
            if self.get("autocall.first_call") > n_calls:
                raise TermSheetError(
                    f"first_call = {self.get('autocall.first_call')} is after the last observation ({n_calls})"
                )
            if self.get("autocall.lizard"):
                freq, lizard = self.get("autocall.frequency_months"), self.get("autocall.lizard_months")
                first = self.get("autocall.first_call") * freq
                if lizard % freq or not first <= lizard < m:
                    raise TermSheetError(
                        f"autocall.lizard_months = {lizard} must be a call date: a multiple of {freq} months from "
                        f"{first} to {m - freq}"
                    )

    def solved_parameter(self) -> bool:
        """True when a quote of this sheet solves a parameter that the trade then keeps: a coupon, or a swap's strike."""
        if not solves(self):
            return False
        return self.mask.name == "variance" or self.get("coupon.type", "none") != "none"

    def with_solved(self, rate: float | None) -> TermSheet:
        """The sheet priced as it stands, the solve set to upfront and the solved parameter written in: a coupon's rate,
        or a swap's strike in vol (the root of a variance strike)."""
        changes: dict = {"wrapper.solve": "upfront"}
        if rate is not None and self.mask.name == "variance":
            if self.get("variance.type") == "variance" and float(rate) <= 0:
                raise TermSheetError("variance.strike: a variance strike must be positive")
            changes["variance.strike"] = float(rate) ** 0.5 if self.get("variance.type") == "variance" else float(rate)
        elif rate is not None and self.get("coupon.type", "none") != "none":
            changes["coupon.rate"] = float(rate)
        return self.replace(**changes)

    def replace(self, **changes) -> TermSheet:
        """Copy with dotted-path changes, e.g. replace(**{"coupon.rate": 0.1}). Fields that the changes hide are
        dropped; changing a field that ends up hidden is an error."""
        values = {s: dict(v) for s, v in self.values.items()}
        for path, v in changes.items():
            s, name = _split(path)
            values.setdefault(s, {})[name] = v
        for s in values:  # computed fields (the downside's gearing) are computed again
            for f in SECTIONS[s].fields if s in SECTIONS else ():
                if f.derived:
                    values[s].pop(f.name, None)
        new = TermSheet(self.mask.name, values, strict=False)
        for path in changes:
            if not new.visible(path):
                raise TermSheetError(f"{path} is not used by this term sheet")
        return new

    @property
    def underlyings(self) -> tuple:
        if self.get("general.basket") == "worst_of":
            return self.get("general.underlyings")
        return (self.get("general.underlying"),)

    @property
    def payment_currency(self) -> str | None:
        """The currency of the payments: as set, or the first name's. A name in another currency is then a quanto.
        None for a native sheet on a name outside the registry."""
        chosen = self.get("general.payment_currency")
        if chosen != "native":
            return chosen
        first = _BY_ID.get(self.underlyings[0])
        return first.currency if first else None

    def to_dict(self, json_safe: bool = False) -> dict:
        """{"type": mask, section: {field: value}}; with json_safe, dates are ISO strings and tuples lists."""
        out = {"type": self.mask.name, **{s: dict(v) for s, v in self.values.items()}}
        if json_safe:
            out = {k: ({f: _json(x) for f, x in v.items()} if isinstance(v, dict) else v) for k, v in out.items()}
        return out

    @classmethod
    def from_dict(cls, d: dict, strict: bool = True) -> TermSheet:
        """Inverse of to_dict: computed fields (the gearing) are dropped, ISO dates and lists are accepted."""
        d = dict(d)
        if "type" not in d:
            raise TermSheetError("a term-sheet dict needs its product type under 'type'")
        mask = d.pop("type")
        values = {}
        for section, fields in d.items():
            if section not in SECTIONS:
                raise TermSheetError(f"unknown section {section!r}")
            spec = {f.name: f for f in SECTIONS[section].fields}
            values[section] = {}
            for k, v in fields.items():
                if k in spec and spec[k].derived:
                    continue
                if k in spec and spec[k].kind == "names" and isinstance(v, list):
                    v = tuple(v)
                values[section][k] = v
        return cls(mask, values, strict)

    def __repr__(self) -> str:
        return f"TermSheet({self.mask.name!r}, {self.values!r})"


def _json(v):
    if isinstance(v, tuple):
        return list(v)
    return v.isoformat() if isinstance(v, dt.date) else v


def json_schema() -> dict:
    """JSON Schema (2020-12) of a term-sheet dict: one branch per mask, enums and bounds from the field list.
    The visibility rules are listed per field under "x-visible-if"; the TermSheet constructor enforces them."""
    kinds = {
        "number": "number",
        "int": "integer",
        "bool": "boolean",
        "choice": "string",
        "date": "string",
        "names": "array",
    }
    branches = []
    for mask in MASKS.values():
        props: dict = {"type": {"const": mask.name}}
        for sname in mask.sections:
            fields = {}
            for f in SECTIONS[sname].fields:
                if f.derived:
                    continue
                path = f"{sname}.{f.name}"
                optional = f.kind == "number" and f.default is None
                spec: dict = {
                    "type": [kinds[f.kind], "null"] if optional else kinds[f.kind],
                    "description": f.label + (f" ({f.unit})" if f.unit else ""),
                }
                if f.kind == "choice":
                    spec["enum"] = list(mask.choices.get(path, f.choices))
                if f.kind == "date":
                    spec["format"] = "date"
                if f.kind == "names":
                    spec.update(items={"type": "string"}, minItems=2, maxItems=5, uniqueItems=True)
                if f.minimum is not None:
                    spec["minimum"] = f.minimum
                if f.maximum is not None:
                    spec["maximum"] = f.maximum
                default = mask.defaults.get(path, f.default)
                if default is not None:
                    spec["default"] = _json(default)
                if f.visible_if:
                    spec["x-visible-if"] = {dep: list(v) for dep, v in f.visible_if}
                fields[f.name] = spec
            props[sname] = {"type": "object", "properties": fields, "additionalProperties": False}
        branches.append({"type": "object", "properties": props, "required": ["type"], "additionalProperties": False})
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "optlab structured term sheet",
        "oneOf": branches,
    }


def describe(mask: str, sheet: TermSheet | None = None) -> dict:
    """The visible form of a mask: sections, fields with kind, unit, choices and current value."""
    sheet = sheet or TermSheet(mask)
    out = {"type": mask, "label": MASKS[mask].label, "sections": []}
    for s in MASKS[mask].sections:
        fields = []
        for f in SECTIONS[s].fields:
            path = f"{s}.{f.name}"
            if f.life or not sheet.visible(path):
                continue
            fields.append(
                {
                    "name": f.name,
                    "path": path,
                    "label": f.label,
                    "kind": f.kind,
                    "unit": f.unit,
                    "choices": list(MASKS[mask].choices.get(path, f.choices)),
                    "value": _json(sheet.get(path)),
                    "read_only": f.derived,
                    "optional": f.kind == "number" and f.default is None and not f.derived,
                }
            )
        out["sections"].append({"name": s, "label": SECTIONS[s].label, "fields": fields})
    return out
