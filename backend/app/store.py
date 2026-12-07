import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import planner
from .geo import haversine_km
from .graph import RoadGraph

DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "generated"
NEAR_KM = 0.15
OPEN_STATUSES = ("open", "accepted", "in_progress")
FUEL_PRICE_TGE = 265.0  # цена дизеля, тенге/л (для демо-расчёта экономии)


def now_utc():
    return datetime.now(timezone.utc)


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class City:
    def __init__(self, raw):
        self.code = raw["city"]["code"]
        self.name = raw["city"]["name"]
        self.center = raw["city"]["center"]
        self.note = raw["city"].get("note", "")
        self.depots = {d["id"]: d for d in raw["depots"]}
        vehicles = {v["id"]: v for v in raw["vehicles"]}
        now = now_utc()
        self.streets = {
            s["id"]: {
                **s,
                "length_km": s["length_m"] / 1000,
                "cleared_at": now - timedelta(hours=s["cleared_hours_ago"])
                if s.get("cleared_hours_ago") is not None else None,
                "pending_at": None,
            }
            for s in raw["streets"]
        }
        self.facilities = raw["facilities"]
        self.crews = {}
        used = set()
        for c in raw["crews"]:
            veh = next(
                (v for v in vehicles.values() if v["depot_id"] == c["depot_id"] and v["id"] not in used),
                None,
            )
            if veh:
                used.add(veh["id"])
                self.crews[c["id"]] = {**c, "vehicle": veh}
        self.reports = []
        self.plans = {}
        self.active_plan_id = None
        self.clearings = []
        self.next_report_id = 1
        self.next_plan_id = 1
        self.next_clearing_id = 1
        self.tracker_running = False
        self.tracker_started_at = None
        self.tracker_base_min = 0.0  # накопленные минуты симуляции на паузе
        self._graph = None

    @property
    def graph(self):
        g = _GRAPH_CACHE.get(self.code)
        if g is None:
            g = RoadGraph(list(self.streets.values()))
            _GRAPH_CACHE[self.code] = g
        self._graph = g
        return g

    def depot_pos(self, crew):
        d = self.depots[crew["depot_id"]]
        return [d["lat"], d["lon"]]

    def open_reports(self, sid):
        return [r for r in self.reports if r["street_id"] == sid and r["status"] in OPEN_STATUSES]

    def nearest_street(self, lat, lon):
        best, best_d = None, float("inf")
        for s in self.streets.values():
            d = min(haversine_km((lat, lon), c) for c in s["coords"])
            if d < best_d:
                best, best_d = s["id"], d
        return best if best_d <= NEAR_KM else None

    # --- жалобы -------------------------------------------------------

    def add_report(self, lat, lon, kind, note, actor_id, source, photo=None):
        rep = {
            "id": self.next_report_id,
            "lat": lat,
            "lon": lon,
            "kind": kind,
            "note": note,
            "photo": photo,
            "actor_id": actor_id,
            "source": source,
            "street_id": self.nearest_street(lat, lon),
            "status": "open",
            "created_at": now_utc(),
            "resolved_at": None,
            "replies": [],
        }
        self.next_report_id += 1
        self.reports.append(rep)
        return rep

    def find_report(self, rid):
        for r in self.reports:
            if r["id"] == rid:
                return r
        raise ApiError(404, "report_not_found", "Жалоба не найдена")

    def add_reply(self, rid, role, text):
        rep = self.find_report(rid)
        rep["replies"].append({"role": role, "text": text, "at": now_utc()})
        if role == "contractor" and rep["status"] in ("open", "accepted"):
            rep["status"] = "in_progress"
        return rep

    def set_report_photo(self, rid, photo):
        rep = self.find_report(rid)
        rep["photo"] = photo
        return rep

    # --- план ---------------------------------------------------------

    def active_plan(self):
        return self.plans.get(self.active_plan_id) if self.active_plan_id else None

    def create_plan(self, crews, hours, ice):
        crew_ids = sorted(self.crews)[:crews]
        if not crew_ids:
            raise ApiError(400, "no_crews", "В городе нет бригад с техникой")
        plan = planner.build_plan(self, crew_ids, hours, ice, graph=self.graph)
        plan.update({
            "id": self.next_plan_id,
            "status": "draft",
            "hours": hours,
            "ice": ice,
            "created_at": now_utc(),
            "approved_at": None,
        })
        self.next_plan_id += 1
        self.plans[plan["id"]] = plan
        return plan

    def approve_plan(self, pid):
        plan = self.plans.get(pid)
        if not plan:
            raise ApiError(404, "plan_not_found", "План не найден")
        if plan["status"] != "draft":
            raise ApiError(409, "bad_state", "Утвердить можно только черновик")
        old = self.active_plan()
        if old:
            old["status"] = "replaced"
        plan["status"] = "active"
        plan["approved_at"] = now_utc()
        self.active_plan_id = pid
        self.tracker_reset()
        self.tracker_run(True)  # после утверждения техника выезжает, кнопкой можно поставить на паузу
        return plan

    # --- управление симуляцией тракторов ---------------------------------

    def tracker_run(self, run):
        t = now_utc()
        if run and not self.tracker_running:
            self.tracker_started_at = t
            self.tracker_running = True
        elif not run and self.tracker_running:
            self.tracker_base_min += (t - self.tracker_started_at).total_seconds() / 60
            self.tracker_started_at = None
            self.tracker_running = False

    def tracker_reset(self):
        self.tracker_running = False
        self.tracker_started_at = None
        self.tracker_base_min = 0.0

    def tracker_elapsed_min(self, speed):
        """Минуты симуляции с учётом ускорения и паузы."""
        if self.tracker_running and self.tracker_started_at:
            delta = (now_utc() - self.tracker_started_at).total_seconds() / 60
            return self.tracker_base_min + delta * speed
        return self.tracker_base_min

    # --- уборка: подрядчик сдаёт, акимат принимает ---------------------

    def submit_clearing(self, sid, reagent_kg, crew_id, by, photo=None):
        if sid not in self.streets:
            raise ApiError(404, "street_not_found", "Улица не найдена")
        t = now_utc()
        street = self.streets[sid]
        if street["cleared_at"] is not None:
            raise ApiError(409, "already_cleared", "Улица уже расчищена")
        if street["pending_at"] is not None:
            raise ApiError(409, "already_pending", "Улица уже сдана на приёмку")
        street["pending_at"] = t
        plan = self.active_plan()
        if plan:
            for route in plan["routes"]:
                for st in route["stops"]:
                    if st["street_id"] == sid:
                        st["done"] = True
            if all(st["done"] for route in plan["routes"] for st in route["stops"]):
                plan["status"] = "completed"
        event = {
            "id": self.next_clearing_id,
            "street_id": sid,
            "crew_id": crew_id,
            "reagent_kg": reagent_kg,
            "photo": photo,
            "by": by,
            "at": t,
            "accepted": False,
            "accepted_at": None,
            "accepted_by": None,
        }
        self.next_clearing_id += 1
        self.clearings.append(event)
        return event

    def find_clearing(self, eid):
        for e in self.clearings:
            if e["id"] == eid:
                return e
        raise ApiError(404, "event_not_found", "Запись об уборке не найдена")

    def accept_clearing(self, eid, by):
        event = self.find_clearing(eid)
        if event["accepted"]:
            raise ApiError(409, "already_accepted", "Уже принято")
        t = now_utc()
        event["accepted"] = True
        event["accepted_at"] = t
        event["accepted_by"] = by
        street = self.streets[event["street_id"]]
        street["cleared_at"] = t
        street["pending_at"] = None
        for r in self.reports:
            if r["street_id"] == event["street_id"] and r["status"] in OPEN_STATUSES:
                r["status"] = "resolved"
                r["resolved_at"] = t
        return event

    def pending_acceptances(self):
        return [
            {**e, "street_name": self.streets[e["street_id"]]["name"]}
            for e in self.clearings if not e["accepted"]
        ]

    # --- районы и подсказка «где больше работ» --------------------------

    def districts(self):
        stats = {}
        for s in self.streets.values():
            d = stats.setdefault(s["district"], {
                "name": s["district"], "streets": 0, "uncleared_km": 0.0,
                "open_reports": 0, "p3_uncleared": 0,
            })
            d["streets"] += 1
            uncleared = s["cleared_at"] is None and s["pending_at"] is None
            if uncleared:
                d["uncleared_km"] += s["length_km"]
                if s["base_priority"] == 3:
                    d["p3_uncleared"] += 1
        for r in self.reports:
            if r["street_id"] and r["status"] in OPEN_STATUSES:
                name = self.streets[r["street_id"]]["district"]
                if name in stats:
                    stats[name]["open_reports"] += 1
        out = []
        for d in stats.values():
            d["uncleared_km"] = round(d["uncleared_km"], 1)
            d["score"] = round(d["uncleared_km"] + 8 * d["open_reports"] + 15 * d["p3_uncleared"], 1)
            out.append(d)
        out.sort(key=lambda d: -d["score"])
        return out

    def district_hint(self):
        ds = self.districts()
        if not ds:
            return {"available": False}
        top = ds[0]
        return {
            "available": True,
            "district": top["name"],
            "score": top["score"],
            "reasons": [
                f"{top['uncleared_km']} км не расчищено",
                f"{top['open_reports']} открытых жалоб",
                f"{top['p3_uncleared']} критичных улиц (приоритет 3)",
            ],
            "all": ds,
        }

    def streets_in_district(self, name):
        return [s for s in self.streets.values() if s["district"] == name]

    # --- ресурсы: потрачено и сэкономлено --------------------------------

    def dashboard(self):
        approved = [p for p in self.plans.values() if p["approved_at"] is not None]
        accepted = [e for e in self.clearings if e["accepted"]]
        spent = {
            "km": round(sum(p["eco"]["km_total"] for p in approved), 1),
            "fuel_l": round(sum(p["eco"]["fuel_l"] for p in approved), 1),
            "co2_kg": round(sum(p["eco"]["co2_kg"] for p in approved), 1),
            "salt_kg": round(sum(p["eco"]["salt_kg"] for p in approved), 1),
        }
        saved_km = sum(
            p["comparison"]["baseline"]["km"] - p["comparison"]["plan"]["km"] for p in approved
        )
        saved_fuel = sum(
            (p["comparison"]["baseline"]["km"] - p["comparison"]["plan"]["km"]) * route_fuel(p)
            for p in approved
        )
        saved = {
            "km": round(saved_km, 1),
            "fuel_l": round(saved_fuel, 1),
            "co2_kg": round(saved_fuel * 2.68, 1),
            "tenge": round(saved_fuel * FUEL_PRICE_TGE),
        }
        resolved = [r for r in self.reports if r["status"] == "resolved"]
        minutes = [(r["resolved_at"] - r["created_at"]).total_seconds() / 60 for r in resolved]
        return {
            "spent": spent,
            "saved": saved,
            "actual": {
                "accepted": len(accepted),
                "pending": len(self.clearings) - len(accepted),
                "reagent_kg": round(sum(e["reagent_kg"] or 0 for e in accepted), 1),
            },
            "reports": {
                "total": len(self.reports),
                "resolved": len(resolved),
                "median_resolve_min": round(statistics.median(minutes), 1) if minutes else None,
            },
            "fuel_price_tge": FUEL_PRICE_TGE,
        }

    def eco_report(self):
        d = self.dashboard()
        return {
            "plans_approved": len([p for p in self.plans.values() if p["approved_at"]]),
            "planned": d["spent"],
            "actual": {"streets_cleared": d["actual"]["accepted"], "reagent_kg": d["actual"]["reagent_kg"]},
            "reports": d["reports"],
            "saved": d["saved"],
        }


def route_fuel(plan):
    """Средний расход топлива на км по маршрутам плана."""
    fuels = []
    for r in plan["routes"]:
        veh = r.get("vehicle", {})
        if "fuel_l_per_km" in veh:
            fuels.append(veh["fuel_l_per_km"])
    return sum(fuels) / len(fuels) if fuels else 0.4


def load_city(code):
    raw = json.loads((DATA_DIR / f"{code}.json").read_text(encoding="utf-8"))
    return City(raw)


_GRAPH_CACHE = {}  # код города -> RoadGraph (граф зависит только от геометрии улиц)


def load_all():
    cities = {}
    for path in sorted(DATA_DIR.glob("*.json")):
        city = load_city(path.stem)
        cities[city.code] = city
    return cities


CITIES = load_all()
