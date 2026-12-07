import uuid

import pytest
from fastapi.testclient import TestClient

from backend.app import forecast, store
from backend.app.geo import haversine_km
from backend.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def fresh_almaty():
    store.CITIES["almaty"] = store.load_city("almaty")
    yield


def h(role="akimat", crew=None, actor=None):
    headers = {"X-Role": role}
    if crew is not None:
        headers["X-Crew-Id"] = str(crew)
    if actor is not None:
        headers["X-Actor-Id"] = actor
    return headers


def build_and_approve(crews=3, hours=8.0, ice=False):
    r = client.post("/api/plans?city=almaty", json={"crews": crews, "hours": hours, "ice": ice}, headers=h())
    assert r.status_code == 200, r.text
    plan = r.json()
    r = client.post(f"/api/plans/{plan['id']}/approve?city=almaty", headers=h())
    assert r.status_code == 200, r.text
    return r.json()


def test_resident_cannot_build_plan():
    r = client.post("/api/plans?city=almaty", json={"crews": 2, "hours": 8}, headers=h("resident", actor="u1"))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"


def test_contractor_requires_crew():
    r = client.get("/api/plans/current?city=almaty", headers=h("contractor"))
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "crew_required"


def test_plan_has_no_duplicate_streets_and_respects_shift():
    plan = client.post("/api/plans?city=almaty", json={"crews": 3, "hours": 8}, headers=h()).json()
    ids = [st["street_id"] for r in plan["routes"] for st in r["stops"]]
    assert len(ids) == len(set(ids))
    for r in plan["routes"]:
        assert r["hours"] <= 8.0 + 1e-6


def test_route_polyline_is_continuous():
    """Маршрут бригады — одна непрерывная линия: каждый холостой участок
    начинается ровно там, где закончилась предыдущая улица."""
    plan = client.post("/api/plans?city=almaty", json={"crews": 3, "hours": 8}, headers=h()).json()
    for r in plan["routes"]:
        poly = r.get("polyline")
        assert poly and len(poly) > 10, "у маршрута нет готового полилина"
        prev_end = r["depot"]
        for st in r["stops"]:
            dead = st.get("deadhead_coords") or []
            assert dead, f"нет холостого участка перед улицей {st['name']}"
            # стык: холостой участок начинается с предыдущей точки маршрута
            gap_m = haversine_km(dead[0], prev_end) * 1000
            assert gap_m < 1, f"разрыв {gap_m:.0f} м перед улицей {st['name']}"
            # конец холостого участка совпадает с началом улицы
            gap_end = haversine_km(dead[-1], st["coords"][0]) * 1000
            assert gap_end < 1, f"разрыв {gap_end:.0f} м на въезде на {st['name']}"
            # длинный переход (>300 м) обязан идти по дорогам, а не прямой линией:
            # объезды в городе нормальны, важно лишь, что это путь по графу дорог
            if len(dead) >= 2:
                straight = haversine_km(dead[0], dead[-1])
                if straight > 0.3:
                    road = sum(haversine_km(dead[i], dead[i + 1]) for i in range(len(dead) - 1))
                    assert len(dead) > 2 and road >= straight, \
                        f"прямая линия {straight:.2f} км вместо маршрута по дорогам: {st['name']}"
            prev_end = st["coords"][-1]


def test_plan_recommendations_and_comparison_present():
    plan = client.post("/api/plans?city=almaty", json={"crews": 2, "hours": 8}, headers=h()).json()
    assert "comparison" in plan
    assert set(plan["comparison"]) == {"plan", "baseline"}
    assert plan["eco"]["fuel_l"] >= 0
    assert plan["recommended_crews"] >= 0


def test_approve_and_contractor_sees_only_own_route():
    plan = build_and_approve(crews=3)
    r = client.get("/api/plans/current?city=almaty", headers=h("contractor", crew=1))
    body = r.json()
    assert body["active"] is True
    assert all(route["crew_id"] == 1 for route in body["routes"])


def test_resident_cannot_see_routes():
    build_and_approve(crews=2)
    r = client.get("/api/plans/current?city=almaty", headers=h("resident", actor="u-test-1"))
    assert "routes" not in r.json()


def test_report_rate_limit_per_device():
    actor = f"dev-{uuid.uuid4()}"
    body = {"lat": 43.24, "lon": 76.95, "kind": "not_cleared", "note": ""}
    for _ in range(5):
        r = client.post("/api/reports?city=almaty", json=body, headers=h("resident", actor=actor))
        assert r.status_code == 200
    r = client.post("/api/reports?city=almaty", json=body, headers=h("resident", actor=actor))
    assert r.status_code == 429


def test_clearing_resolves_reports_on_street():
    actor = f"dev-{uuid.uuid4()}"
    plan = build_and_approve(crews=2)
    stop = None
    rep = None
    for candidate in plan["routes"][0]["stops"][:30]:
        mid = candidate["coords"][len(candidate["coords"]) // 2]
        rep = client.post("/api/reports?city=almaty",
                          json={"lat": mid[0], "lon": mid[1], "kind": "not_cleared", "note": "тест"},
                          headers=h("resident", actor=actor)).json()
        if rep["street_id"] == candidate["street_id"]:
            stop = candidate
            break
    assert stop is not None, "не нашлось участка с однозначной привязкой жалобы"

    r = client.post("/api/reports/%d/accept?city=almaty" % rep["id"], headers=h())
    assert r.status_code == 200

    r = client.post("/api/clearing?city=almaty", json={"street_id": stop["street_id"], "reagent_kg": 12.5},
                    headers=h("contractor", crew=1))
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] is False

    reports = client.get("/api/reports?city=almaty", headers=h()).json()
    mine = next(x for x in reports if x["id"] == rep["id"])
    assert mine["status"] == "accepted", "жалоба не закрывается до приёмки акиматом"

    pending = client.get("/api/clearing/pending?city=almaty", headers=h()).json()
    eid = next(e["id"] for e in pending if e["street_id"] == stop["street_id"])
    r = client.post("/api/clearing/accept?city=almaty", json={"event_id": eid}, headers=h())
    assert r.status_code == 200

    reports = client.get("/api/reports?city=almaty", headers=h()).json()
    mine = next(x for x in reports if x["id"] == rep["id"])
    assert mine["status"] == "resolved"


def test_replies_and_status():
    actor = f"dev-{uuid.uuid4()}"
    plan = build_and_approve(crews=2)
    mid = plan["routes"][0]["stops"][0]["coords"][1]
    rep = client.post("/api/reports?city=almaty",
                      json={"lat": mid[0], "lon": mid[1], "kind": "ice", "note": "гололёд"},
                      headers=h("resident", actor=actor)).json()
    rid = rep["id"]

    r = client.post(f"/api/reports/{rid}/replies?city=almaty", json={"text": "приняли в работу"},
                    headers=h("contractor", crew=1))
    assert r.status_code == 200
    assert r.json()["status"] == "in_progress"

    r = client.post(f"/api/reports/{rid}/replies?city=almaty", json={"text": "бригада выехала"},
                    headers=h())
    assert r.status_code == 200
    assert len(r.json()["replies"]) == 2

    mine = client.get("/api/reports?city=almaty", headers=h("resident", actor=actor)).json()
    assert mine[0]["replies"][0]["role"] == "contractor"


def test_districts_and_hint():
    r = client.get("/api/districts?city=almaty", headers=h())
    assert r.status_code == 200
    ds = r.json()
    assert ds and all("score" in d for d in ds)
    assert ds == sorted(ds, key=lambda d: -d["score"])

    r = client.get("/api/districts/hint?city=almaty", headers=h())
    hint = r.json()
    assert hint["available"] is True
    assert hint["district"] == ds[0]["name"]
    assert hint["reasons"]


def test_dashboard_saved_vs_spent():
    build_and_approve(crews=3)
    r = client.get("/api/eco/dashboard?city=almaty", headers=h())
    assert r.status_code == 200
    d = r.json()
    assert d["spent"]["km"] > 0
    assert d["saved"]["km"] >= 0
    assert d["saved"]["tenge"] >= 0


def test_contractor_cannot_accept():
    plan = build_and_approve(crews=2)
    sid = plan["routes"][0]["stops"][0]["street_id"]
    ev = client.post("/api/clearing?city=almaty", json={"street_id": sid, "reagent_kg": 1},
                     headers=h("contractor", crew=1)).json()
    r = client.post("/api/clearing/accept?city=almaty", json={"event_id": ev["id"]},
                    headers=h("contractor", crew=1))
    assert r.status_code == 403


def test_contractor_cannot_clear_foreign_street():
    plan = build_and_approve(crews=2)
    foreign = plan["routes"][1]["stops"][0]["street_id"]
    r = client.post("/api/clearing?city=almaty", json={"street_id": foreign, "reagent_kg": 0},
                    headers=h("contractor", crew=1))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "not_your_street"


def test_tracker_positions_per_crew():
    build_and_approve(crews=3)
    state = client.get("/api/tracker?city=almaty", headers=h()).json()
    assert state["active"] is True
    assert len(state["positions"]) == 3
    for p in state["positions"]:
        assert -90 <= p["lat"] <= 90 and -180 <= p["lon"] <= 180


def test_contractor_tracker_has_no_suggestions():
    build_and_approve(crews=2)
    state = client.get("/api/tracker?city=almaty", headers=h("contractor", crew=1)).json()
    assert state["suggestions"] == []
    assert all(p["crew_id"] == 1 for p in state["positions"])


def test_forecast_unavailable_is_explicit(monkeypatch):
    monkeypatch.setattr(forecast, "_cache", {})
    monkeypatch.setattr(forecast.httpx, "get", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("offline")))
    r = client.get("/api/forecast?city=almaty", headers=h())
    assert r.json()["available"] is False


def test_forecast_summary(monkeypatch):
    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"hourly": {"snowfall": [0.03] * 24, "temperature_2m": [-5.0] * 24}}

    monkeypatch.setattr(forecast, "_cache", {})
    monkeypatch.setattr(forecast.httpx, "get", lambda *a, **k: Resp())
    r = client.get("/api/forecast?city=almaty", headers=h())
    data = r.json()
    assert data["available"] is True
    assert data["level"] == "medium"
    assert data["snow_cm_24h"] == 0.7
    assert data["ice_risk"] is False


def test_eco_report_only_for_akimat():
    r = client.get("/api/eco/report?city=almaty", headers=h("contractor", crew=1))
    assert r.status_code == 403
    r = client.get("/api/eco/report?city=almaty", headers=h())
    assert r.status_code == 200
    assert "planned" in r.json() and "actual" in r.json()


def test_unknown_city_error_format():
    r = client.get("/api/streets?city=nowhere", headers=h())
    assert r.status_code == 404
    assert r.json()["error"]["code"] == "unknown_city"
