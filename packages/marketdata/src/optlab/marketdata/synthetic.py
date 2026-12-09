"""A small synthetic lake with every table the point-in-time market reads: the offline tests' lake, the CI's, and the
demo data of `optlab demo data` (`optlab serve --demo-data`). Every level is made up, from a fixed seed: no vendor's
data, so it may go anywhere (fixtures, CI artefacts, a demo build). The inputs carry the origin `observed` for the tests,
which play the part of real sources on them; the demo's lake says `synthetic`, which is what they are."""

from __future__ import annotations

import numpy as np
import pandas as pd

from optlab.core.instruments import instrument
from optlab.marketdata.derive.bank import BankParams, build_bank
from optlab.marketdata.derive.carry import build_carry
from optlab.marketdata.derive.correl import build_basket_quotes, build_premium
from optlab.marketdata.derive.curves import build_discount_curves
from optlab.marketdata.derive.surfaces import ShapePrior, build_reconstructed
from optlab.marketdata.lake import Lake

PRIOR = ShapePrior(-0.7, 1.0, 0.3, 0.05, source="test")
NAMES = ("SPX", "NDX", "AAPL", "AMZN", "GOOGL", "GS", "IBM")


def price_paths(days, seed=11, names=NAMES):
    rng = np.random.default_rng(seed)
    common = rng.standard_normal(len(days))
    out = {}
    for i, n in enumerate(names):
        own = rng.standard_normal(len(days))
        out[n] = (1000.0 + 100 * i) * np.exp(np.cumsum(0.008 * common + 0.006 * own + 0.0002))
    return out


def fill_observed(lake: Lake, days, paths=None, origin: str = "observed") -> dict:
    paths = paths or price_paths(days)
    rows = [
        pd.DataFrame({"instrument": n, "obs_date": days, "close": p, "open": p, "high": p, "low": p, "adj_close": p})
        for n, p in paths.items()
    ]
    t = (days - days[0]).days / 365.0
    spx = paths["SPX"]
    rows.append(pd.DataFrame({"instrument": "SPX.TR", "obs_date": days, "close": spx * np.exp(0.015 * t)}))
    lake.ingest("prices_eod", pd.concat(rows), "yahoo", origin)
    wiggle = 1 + 0.1 * np.sin(np.arange(len(days)) / 20)
    vols = {
        "VIX9D": 15.0,
        "VIX": 17.0,
        "VIX3M": 19.0,
        "VIX6M": 20.0,
        "VIX1Y": 21.0,
        "VXN": 22.0,
        "VXAPL": 28.0,
        "SKEW": 130.0,
    }
    lake.ingest(
        "vol_indices",
        pd.concat(
            [pd.DataFrame({"index_name": n, "obs_date": days, "close": lvl * wiggle}) for n, lvl in vols.items()]
        ),
        "cboe",
        origin,
    )
    rates = [
        (c, ten, r)
        for c, ten, r in (
            ("USD.TREASURY", 0.25, 2.0),
            ("USD.TREASURY", 1.0, 2.2),
            ("USD.TREASURY", 5.0, 2.5),
            ("USD.TREASURY", 10.0, 2.8),
            ("USD.FF", 1 / 365, 1.9),
            ("USD.CMT10", 10.0, 2.0),
            ("USD.BAA", 20.0, 4.0),
        )
    ]
    lake.ingest(
        "rate_points",
        pd.concat(
            [pd.DataFrame({"curve": c, "tenor": ten, "obs_date": days, "rate": r * wiggle}) for c, ten, r in rates]
        ),
        "fred",
        origin,
    )
    lake.ingest(
        "correl_implied",
        pd.DataFrame({"index_name": "COR3M", "tenor": 0.25, "obs_date": days, "correlation": 0.5}),
        "cboe",
        origin,
    )
    return paths


# --- the demo's market: made up, but shaped like one -----------------------------------------------------------------
# The lake above is the tests' (flat levels, a slow wave): its numbers are what the tests assert. The demo shows its data
# to a reader, so its lake comes from a small model of an equity market instead, every series a function of one state:
# - the index's instantaneous variance v is a mean-reverting square-root process whose shocks move against the index's
#   returns (the leverage effect), with Student-t returns (fat tails) and a few scripted episodes, the largest a fall
#   of a third with the variance above 60 % in the spring of 2020, then a recovery;
# - the volatility indices are the variance expected over their horizon under the pricing measure (a slower reversion
#   to a higher level than the history's), times a variance risk premium: the term structure is upward sloping in calm
#   markets, the one-year index about four points over the VIX, and inverted in a crisis, as quoted indices are;
# - each single name is a beta on the index plus its own noise, whose variance rises with the index's;
# - the policy rate is cut at a meeting when the market is stressed and at once in a crisis, the long rate follows it
#   and falls when the volatility jumps, the credit spread and the implied correlation widen with the volatility.
REALISTIC_SEED = 20190241
DT = 1 / 252
KAPPA, THETA, XI, RHO = (
    5.0,
    0.145**2,
    0.24,
    -0.72,
)  # the index's variance: reversion, long-run level, vol of vol, leverage
FEEDBACK = 10.0  # variance added per squared surprise of the day before: 3 % beyond two deviations adds 0.009
VRP = 1.21  # implied over expected variance: the variance risk premium (implied vol about 10 % over realised)
KAPPA_Q, THETA_Q = 3.0, 0.20**2  # the variance under the pricing measure: the long-dated vols' term premium
TERMS = {"VIX9D": 9 / 365, "VIX": 30 / 365, "VIX3M": 93 / 365, "VIX6M": 183 / 365, "VIX1Y": 1.0}
# name: (first close, beta on the index, own vol at the long-run variance, drift, its 30-day vol index)
LEVELS = {
    "SPX": (2510.0, 1.0, 0.0, 0.08, "VIX"),
    "NDX": (6330.0, 1.12, 0.07, 0.12, "VXN"),
    "AAPL": (39.5, 1.20, 0.21, 0.16, "VXAPL"),
    "AMZN": (1510.0, 1.08, 0.24, 0.14, "VXAZN"),
    "GOOGL": (1045.0, 1.04, 0.19, 0.10, "VXGOG"),
    "GS": (168.0, 1.32, 0.20, 0.06, "VXGS"),
    "IBM": (114.0, 0.92, 0.18, 0.02, "VXIBM"),
}
# scripted episodes: first day, business days, variance added per day, drift of the index per day
EPISODES = (
    ("2019-05-06", 4, 0.006, -0.006),  # a trade dispute: a few weeks with the VIX near 20
    ("2019-08-01", 4, 0.010, -0.008),
    ("2020-02-21", 6, 0.020, -0.022),  # the crisis: the fall begins
    ("2020-03-02", 12, 0.030, -0.015),  # the variance above 60 %, the worst days of the year
    ("2020-03-24", 45, 0.0, 0.0045),  # the rebound
    ("2020-09-03", 3, 0.012, -0.012),
    ("2020-10-26", 3, 0.010, -0.010),
    ("2021-01-27", 2, 0.012, -0.012),
)


def _expected_var(v, tau):
    """The variance the square-root process expects on average over the next `tau` years, from `v` today, under the
    pricing measure."""
    k = (1 - np.exp(-KAPPA_Q * tau)) / (KAPPA_Q * tau)
    return THETA_Q + (v - THETA_Q) * k


def realistic_market(days, seed: int = REALISTIC_SEED) -> dict:
    """Every series of the demo's market on the business days `days` (see the comment above): closes with their open,
    high and low, the volatility indices, the rate points and the implied correlation, plus the index's variance path
    (`var`) from which the option chains take their level."""
    rng = np.random.default_rng(seed)
    n = len(days)
    index = pd.DatetimeIndex(days)
    kick, drift = np.zeros(n), np.zeros(n)
    for first, length, dv, mu in EPISODES:
        i = int(index.searchsorted(pd.Timestamp(first)))
        kick[i : i + length] += dv
        drift[i : i + length] += mu

    def student(size):  # unit variance, fat tails, no draw beyond 4.5 deviations
        return np.clip(rng.standard_t(5, size) * np.sqrt(3 / 5), -4.5, 4.5)

    z, e = student(n), rng.standard_normal(n)
    w = RHO * z + np.sqrt(1 - RHO**2) * e
    v = np.empty(n)
    v[0] = 0.14**2
    ret = np.zeros(n)
    for t in range(1, n):
        prev = v[t - 1]
        surprise = max(-ret[t - 1] - 2 * np.sqrt(v[t - 2 if t > 1 else 0] * DT), 0.0)
        jolt = FEEDBACK * surprise**2  # a fall beyond two deviations lifts the variance the next day
        v[t] = max(prev + KAPPA * (THETA - prev) * DT + XI * np.sqrt(prev * DT) * w[t] + kick[t] + jolt, 0.07**2)
        ret[t] = (LEVELS["SPX"][3] - 0.5 * prev) * DT + np.sqrt(prev * DT) * z[t] + drift[t]
    out: dict = {"var": v, "closes": {}, "ohlc": {}, "indices": {}}
    noise = np.exp(np.cumsum(rng.normal(0, 0.01, n)) * 0.3)  # the premium breathes a little
    for name, tau in TERMS.items():
        out["indices"][name] = 100 * np.sqrt(VRP * _expected_var(v, tau) * noise)
    for name, (first, beta, own, mu, vol_index) in LEVELS.items():
        if name == "SPX":
            r = ret
            implied = out["indices"]["VIX"]
        else:
            own_var = own**2 * (0.5 + 0.5 * v / THETA)
            eps = student(n) * np.sqrt(own_var * DT)
            r = beta * (ret - (LEVELS["SPX"][3] - 0.5 * v) * DT) + (mu - 0.5 * (beta**2 * v + own_var)) * DT + eps
            r[0] = 0.0
            implied = 100 * np.sqrt(VRP * (beta**2 * _expected_var(v, TERMS["VIX"]) + own_var) * noise)
            out["indices"][vol_index] = implied
        close = first * np.exp(np.cumsum(r))
        sd = implied / 100 * np.sqrt(DT)
        open_ = np.concatenate([[first], close[:-1]]) * np.exp(rng.normal(0, 0.25, n) * sd)
        high = np.maximum(open_, close) * np.exp(np.abs(rng.normal(0, 0.45, n)) * sd)
        low = np.minimum(open_, close) * np.exp(-np.abs(rng.normal(0, 0.45, n)) * sd)
        out["closes"][name] = close
        out["ohlc"][name] = (open_, high, low)
    out["indices"]["SKEW"] = _skew(rng, v)
    out["rates"], out["cor3m"] = _rates_and_correlation(rng, index, out["indices"], out["closes"]["SPX"])
    return out


def _skew(rng, v):
    """The SKEW index: about 128, wandering between 115 and 150, a little lower when the variance is high."""
    s = np.empty(len(v))
    s[0] = 126.0
    for t in range(1, len(v)):
        target = 128.0 - 9.0 * np.tanh((v[t] - THETA) / 0.08)
        s[t] = target + 0.97 * (s[t - 1] - target) + rng.normal(0, 1.6)
    return np.clip(s, 108.0, 158.0)


def _rates_and_correlation(rng, index, indices, spx):
    """The policy rate (cut at a meeting when the market is stressed, at once in a crisis), the Treasury curve around it,
    the 10-year and the corporate yield, and the 3-month implied correlation; rates in percent."""
    n = len(index)
    vix, vix3m = indices["VIX"], indices["VIX3M"]
    policy, long_ = np.empty(n), np.empty(n)
    policy[0], long_[0] = 2.40, 2.68
    peak = np.maximum.accumulate(spx)
    emergency = 0
    for t in range(1, n):
        p = policy[t - 1]
        drawdown = 1 - spx[t] / peak[max(0, t - 63) : t + 1].max()
        if vix[t] > 45 and p > 0.1 and emergency < 2:  # an unscheduled cut, at most two in a crisis
            p, emergency = max(0.08, p - 1.0 if emergency == 0 else p - 0.5), emergency + 1
        elif t % 30 == 0:  # a meeting every six weeks
            if (vix[t] > 21 or drawdown > 0.06) and p > 0.1:
                p = max(0.08, p - 0.25)
            elif vix[t] < 13.5 and drawdown < 0.02 and p < 2.4 and rng.random() < 0.35:
                p += 0.25
        if vix[t] < 25:
            emergency = 0
        policy[t] = p
        target = p + 0.85
        long_[t] = (
            long_[t - 1] + 2.0 * (target - long_[t - 1]) * DT + rng.normal(0, 0.045) - 0.012 * (vix[t] - vix[t - 1])
        )
    long_ = np.maximum(long_, 0.45)
    effective = policy + rng.normal(0, 0.01, n)

    def treasury(tenor):  # Nelson-Siegel between the policy rate and the long rate, with a little noise of its own
        k = (1 - np.exp(-tenor / 2.5)) / (tenor / 2.5)
        return long_ + (policy + 0.06 - long_) * k + rng.normal(0, 0.012, n)

    bills = policy + 0.04 + rng.normal(0, 0.012, n)  # three months: the policy rate and a few basis points

    stress = pd.Series(vix).ewm(span=20).mean().to_numpy()
    ten = treasury(10.0)
    rates = {
        ("USD.TREASURY", 0.25): bills,
        ("USD.TREASURY", 1.0): treasury(1.0),
        ("USD.TREASURY", 5.0): treasury(5.0),
        ("USD.TREASURY", 10.0): ten,
        ("USD.FF", 1 / 365): effective,
        ("USD.CMT10", 10.0): ten,
        ("USD.BAA", 20.0): ten + 0.35 + 1.75 + 0.032 * (stress - 15.0),
    }
    rates = {k: np.maximum(r, 0.02) for k, r in rates.items()}
    corr = np.empty(n)
    corr[0] = 0.40
    for t in range(1, n):
        target = 0.38 + 0.0085 * (vix3m[t] - 17.0)
        corr[t] = target + 0.9 * (corr[t - 1] - target) + rng.normal(0, 0.012)
    return rates, np.clip(corr, 0.12, 0.88)


def fill_realistic(lake: Lake, days, origin: str = "synthetic", seed: int = REALISTIC_SEED) -> dict:
    """The demo's market (`realistic_market`) in the lake, under the same tables and sources as `fill_observed`.
    Returns the market, its closes under "closes" and the index's variance under "var"."""
    m = realistic_market(days, seed)
    rows = []
    for name, close in m["closes"].items():
        open_, high, low = m["ohlc"][name]
        rows.append(
            pd.DataFrame(
                {"instrument": name, "obs_date": days, "close": close, "open": open_, "high": high, "low": low}
                | {"adj_close": close}
            )
        )
    t = (days - days[0]).days / 365.0
    rows.append(
        pd.DataFrame({"instrument": "SPX.TR", "obs_date": days, "close": m["closes"]["SPX"] * np.exp(0.018 * t)})
    )
    lake.ingest("prices_eod", pd.concat(rows), "yahoo", origin)
    lake.ingest(
        "vol_indices",
        pd.concat(
            [
                pd.DataFrame({"index_name": k, "obs_date": days, "close": np.round(s, 2)})
                for k, s in m["indices"].items()
            ]
        ),
        "cboe",
        origin,
    )
    lake.ingest(
        "rate_points",
        pd.concat(
            [
                pd.DataFrame({"curve": c, "tenor": ten, "obs_date": days, "rate": np.round(r, 3)})
                for (c, ten), r in m["rates"].items()
            ]
        ),
        "fred",
        origin,
    )
    lake.ingest(
        "correl_implied",
        pd.DataFrame({"index_name": "COR3M", "tenor": 0.25, "obs_date": days, "correlation": np.round(m["cor3m"], 4)}),
        "cboe",
        origin,
    )
    return m


def derive_all(lake: Lake, start: str, names=("SPX", "NDX"), prior: ShapePrior = PRIOR) -> None:
    build_discount_curves(lake, start)
    build_carry(lake, [instrument(n) for n in NAMES])
    build_premium(lake)
    build_bank(lake, BankParams(start=start))
    build_reconstructed(lake, names, start, prior=prior)


def _third_friday(year: int, month: int) -> pd.Timestamp:
    first = pd.Timestamp(year, month, 1)
    return first + pd.Timedelta(days=(4 - first.weekday()) % 7 + 14)


def option_chain(day, spot: float, discount, seed: int, q: float = 0.015, atm_var=None) -> pd.DataFrame:
    """A made-up SPX chain of one day: European calls and puts on monthly expiries up to two years, strikes from 60 % to
    140 % of the spot, their implied vols from an SSVI smile (skew and term structure of an equity index) plus a little
    noise, and a bid and an ask around the Black price. `discount` is T -> D(T), the lake's curve, so that the cleaning
    finds the forward back from the put-call parity. `atm_var` is T -> the at-the-money implied variance (the demo's
    market gives it), else 17 % short, rising with the maturity."""
    from optlab.core.blackscholes import black_price

    day = pd.Timestamp(day)
    rng = np.random.default_rng(seed)
    months = [day + pd.DateOffset(months=m) for m in (1, 2, 3, 6, 9, 12, 18, 24)]
    expiries = sorted({_third_friday(d.year, d.month) for d in months})
    rows = []
    for expiry in expiries:
        T = (expiry - day).days / 365.0
        if T < 7 / 365:
            continue
        D = float(discount(T))
        F = spot * np.exp(-q * T) / D
        theta = (atm_var(T) if atm_var else 0.17**2 + 0.01 * T) * T  # ATM total variance
        phi = 0.8 / theta**0.4
        rho = -0.7
        for m in np.arange(0.60, 1.401, 0.025):
            K = round(m * spot / 5) * 5.0
            k = np.log(K / F)
            w = 0.5 * theta * (1 + rho * phi * k + np.sqrt((phi * k + rho) ** 2 + 1 - rho**2))
            iv = np.sqrt(w / T) + rng.normal(0.0, 0.002)
            for cp in ("C", "P"):
                mid = float(black_price(F, K, T, iv, D, "call" if cp == "C" else "put"))
                half = max(0.05, 0.015 * mid)
                if mid <= 2 * half:
                    continue  # too far out of the money to carry a two-sided quote
                rows.append(
                    {
                        "underlying": "SPX",
                        "root": "SPXW",
                        "expiry": expiry.date(),
                        "strike": K,
                        "cp": cp,
                        "bid": round(mid - half, 2),
                        "ask": round(mid + half, 2),
                        "iv": iv,
                        "underlying_close": spot,
                        "obs_date": day.date(),
                    }
                )
    return pd.DataFrame(rows)


def fill_option_quotes(lake: Lake, days, paths: dict, origin: str, n_days: int = 3, var=None) -> int:
    """The last `n_days` business days get an SPX chain each (source `synthetic`): what the vol lab fits. `var` is the
    demo market's variance path: each day's chain then takes its level and term structure from it, as the VIX does."""
    from optlab.marketdata.quotes import discount_function

    def atm(i):
        return None if var is None else lambda T, v=float(var[i]): VRP * _expected_var(v, T)

    first = len(days) - n_days
    chains = [
        option_chain(
            d,
            float(paths["SPX"][first + i]),
            discount_function(lake, "USD", d),
            seed=100 + i,
            q=0.015 if var is None else 0.018,
            atm_var=atm(first + i),
        )
        for i, d in enumerate(days[-n_days:])
    ]
    lake.ingest("option_quotes", pd.concat(chains), "synthetic", origin)
    return sum(len(c) for c in chains)


def synthetic_lake(
    root,
    start="2019-01-01",
    end="2021-12-31",
    origin: str = "observed",
    options: bool = False,
    realistic: bool = False,
) -> tuple[Lake, pd.DatetimeIndex, dict]:
    """The tests' lake, or with `realistic` the demo's (see `realistic_market`)."""
    lake = Lake(root)
    days = pd.bdate_range(start, end)
    var = None
    if realistic:
        market = fill_realistic(lake, days, origin)
        paths, var = market["closes"], market["var"]
    else:
        paths = fill_observed(lake, days, origin=origin)
    derive_all(lake, start)
    if options:
        fill_option_quotes(lake, days, paths, origin, var=var)
        # the CvC and PvP pseudo-quotes of the last day, on the reconstructed surfaces (origin synthetic either way)
        build_basket_quotes(lake, [("SPX", "NDX")], [days[-1]], n_pairs=20_000)
    return lake, days, paths
