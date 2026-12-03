"""API v1, the issuer's calls: the call dates to come, the review that prices each note going on and called, and the
call itself (the trader's, audited); a note that is not an issuer callable is refused."""

import pytest
from _api import api, preset_sheet


@pytest.fixture(scope="module")
def a(tmp_path_factory):
    with api(tmp_path_factory.mktemp("api-calls")) as a:
        yield a


@pytest.fixture(scope="module")
def trader(a):
    return a.client("trader")


def _book(trader, name, coupon, quantity=-1.0):
    sheet = preset_sheet(trader, name)
    sheet["values"]["issuer_call"] = {
        **sheet["values"].get("issuer_call", {}),
        "first_call_months": 3,
        "notice_days": 2,
    }
    r = trader.post("/api/v1/trading/trades", json={"sheet": sheet, "coupon_rate": coupon, "quantity": quantity})
    assert r.status_code == 201, r.text
    return r.json()["trade_id"]


def test_the_calls_to_come_the_review_and_the_call(a, trader):
    high = _book(trader, "callable_reverse_convertible", 0.25)  # far above the fair coupon: worth calling
    low = _book(trader, "callable_reverse_convertible", 0.0)  # no coupon: the issuer keeps it
    other = trader.post(
        "/api/v1/trading/trades",
        json={"sheet": preset_sheet(trader, "phoenix"), "coupon_rate": 0.05, "quantity": -1.0},
    ).json()["trade_id"]
    rows = {r["trade_id"]: r for r in trader.get("/api/v1/trading/calls").json()["calls"]}
    assert set(rows) >= {high, low} and other not in rows
    assert rows[high]["notice_date"] < rows[high]["call_date"] and rows[high]["call_price"] == 1.0

    notice = rows[high]["notice_date"]
    at = {"date": notice, "spots": [-0.3, 0.0, 0.1], "vols": [0.0, 0.05], "spreads": [0.0, 100.0]}
    r = trader.post(
        "/api/v1/trading/calls/reviews", json={"trade_ids": [high, low], "options": {"n_paths": 4000}, "at": at}
    )
    assert r.status_code == 202, r.text
    job = r.json()["job_id"]
    got = {x["trade_id"]: x for x in a.wait(trader, job)["result"]["reviews"]}
    assert got[high]["decision"] == "call" and got[high]["gap"]["value"] > 0
    assert got[low]["decision"] == "keep"
    for x in got.values():
        assert x["going_on"]["value"] > 0 and x["called"]["value"] > 0
        unwound = {u["risk"]: u for u in x["unwind"]["lines"]}
        assert set(unwound) == {"delta|SPX", "vega", "rho", "spread"}
        assert 0 < x["unwind"]["cost"] == pytest.approx(sum(u["cost"] for u in unwound.values()))
        assert unwound["delta|SPX"]["amount"] == pytest.approx(x["going_on"]["delta"] - x["called"]["delta"])
        plan = x["schedule"]
        assert plan["calls"][0]["call_date"] == x["call_date"] and 0 <= plan["called"] <= 1 + 1e-9
        cells = x["revaluation"]["cells"]
        assert x["revaluation"]["date"] == notice and len(cells) == 12
        assert {c["decision"] for c in cells} <= {"call", "keep", "close"}
        gaps = {(c["vol"], c["spread"], c["spot"]): c["gap"]["value"] for c in cells}
        assert all(gaps[v, f, -0.3] < gaps[v, f, 0.0] < gaps[v, f, 0.1] for v in (0.0, 0.05) for f in (0.0, 100.0))
    assert got[high]["schedule"]["calls"][0]["probability"] > 0.9  # far above the fair coupon: called at once
    assert got[low]["schedule"]["called"] < 0.05
    for wrong in (
        {"date": "2027-01-31"},  # a Sunday
        {
            "spots": [0.01 * i for i in range(11)],
            "vols": [0.0, 0.1],
            "rates": [0, 1, 2],
            "spreads": [0, 1],
        },  # 132 cells
        {"spots": [-1.5]},
        {"spots": []},
    ):
        assert trader.post("/api/v1/trading/calls/reviews", json={"trade_ids": [low], "at": wrong}).status_code == 422

    viewer = a.client("viewer")
    assert viewer.post(f"/api/v1/trading/trades/{high}/call", json={}).status_code == 403
    wrong = trader.post(f"/api/v1/trading/trades/{high}/call", json={"call_date": "2099-01-01"})
    assert wrong.status_code == 422
    other_note = trader.post(
        f"/api/v1/trading/trades/{high}/call", json={"call_date": rows[high]["call_date"], "job_id": "no-such-job"}
    )
    assert other_note.status_code == 404
    called = trader.post(
        f"/api/v1/trading/trades/{high}/call", json={"call_date": rows[high]["call_date"], "job_id": job}
    )
    assert called.status_code == 200, called.text
    t = called.json()
    kept = t["product"]["issuer_call"]["review"]  # the numbers the decision was taken on
    assert kept["job_id"] == job and kept["decision"] == "call" and kept["gap"] == got[high]["gap"]
    assert kept["unwind"] == got[high]["unwind"] and kept["going_on"]["value"] == got[high]["going_on"]["value"]
    assert t["status"] == "live"  # in the book until its redemption is paid
    given = t["product"]["term_sheet"]["issuer_call"]["notice_given"]
    assert given == t["product"]["issuer_call"]["notice"] <= rows[high]["notice_date"]
    assert t["product"]["issuer_call"]["amount"] == pytest.approx(-1.0 * rows[high]["notional"])
    again = trader.post(f"/api/v1/trading/trades/{high}/call", json={})
    assert again.status_code == 409 and "already called" in again.text
    r = trader.post(f"/api/v1/trading/trades/{high}/valuations", json={})
    value = a.wait(trader, r.json()["job_id"])["result"]
    assert 100.0 < value["unit_price"]["value"] < 110.0, value  # the call price and the coupon due, discounted
    assert trader.post(f"/api/v1/trading/trades/{other}/call", json={}).status_code == 409
    assert high not in {r["trade_id"] for r in trader.get("/api/v1/trading/calls").json()["calls"]}
    assert any(e["action"] == "call_trade" and e["target"] == high for e in a.state.audit.entries(200))


def test_a_note_on_the_rates_alone_is_a_group_of_its_own(a, trader, monkeypatch):
    """The book and the review on the quote's base (ADR-0027), the stochastic rates, when the market has a rates model."""
    rates = {"a": 0.03, "sigma": 0.008, "rho": 0.0, "particles": 2_000}
    monkeypatch.setattr(a.state.desk, "rates_model", lambda name, ctx: rates)
    sheet = preset_sheet(trader, "callable_fixed_coupon_note")
    r = trader.post("/api/v1/trading/trades", json={"sheet": sheet, "coupon_rate": 0.045, "quantity": -1.0})
    assert r.status_code == 201, r.text
    note = r.json()["trade_id"]
    r = trader.post("/api/v1/trading/book/valuations", json={"options": {"n_paths": 2000, "greeks": False}})
    book = a.wait(trader, r.json()["job_id"])["result"]
    (group,) = [p["group"] for p in book["positions"] if p["name"] == note]
    models = {g["label"]: g["model"] for g in book["groups"]}
    assert group.endswith(" rates") and models[group] == "hybrid"
    assert all(m != "hybrid" for label, m in models.items() if label != group)
    r = trader.post("/api/v1/trading/calls/reviews", json={"trade_ids": [note], "options": {"n_paths": 2000}})
    (row,) = a.wait(trader, r.json()["job_id"])["result"]["reviews"]
    assert abs(row["going_on"]["delta"]) < 0.02 and row["decision"] in ("call", "keep", "close")
    assert row["going_on"]["vega"] == 0.0 and row["revaluation"] is None
    r = trader.post(
        "/api/v1/trading/calls/reviews",
        json={"trade_ids": [note], "options": {"n_paths": 2000}, "at": {"date": "2029-01-02"}},
    )
    (row,) = a.wait(trader, r.json()["job_id"])["result"]["reviews"]
    assert row["revaluation"] is None and "before it" in row["warnings"][0]  # past the notice: the review, and why not
