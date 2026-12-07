import math

from .geo import haversine_km, polyline_km

OVERHEAD = 1.1
PLAN_SPEED_KMH = 15.0
CO2_KG_PER_L = 2.68
SALT_G_PER_M = {False: 10.0, True: 25.0}
MAX_UNCOVERED = 50
MAX_CANDIDATES = 400


def effective_priority(city, s):
    bump = 0.5 if city.open_reports(s["id"]) else 0.0
    return min(3.0, s["base_priority"] + bump)


def is_candidate(city, s):
    if city.open_reports(s["id"]):
        return True
    return s["cleared_at"] is None and s.get("pending_at") is None


def oriented(coords, pos):
    if haversine_km(pos, coords[-1]) < haversine_km(pos, coords[0]):
        return coords[::-1]
    return coords


def reasons(city, s):
    out = [f"приоритет {effective_priority(city, s):g}"]
    n = len(city.open_reports(s["id"]))
    if n:
        out.append(f"жалоб: {n}")
    if s["cleared_at"] is None:
        out.append("не расчищалась в этом сезоне")
    return out


def max_gap_m(polyline):
    """Максимальный скачок между соседними точками полилина, метры."""
    worst = 0.0
    for a, b in zip(polyline, polyline[1:]):
        worst = max(worst, haversine_km(a, b) * 1000)
    return worst


def build_plan(city, crew_ids, hours, ice, graph=None):
    budget = hours * 60
    salt = SALT_G_PER_M[ice]
    all_candidates = [s for s in city.streets.values() if is_candidate(city, s)]
    candidates_total = len(all_candidates)
    ranked = sorted(all_candidates, key=lambda s: -effective_priority(city, s))[:MAX_CANDIDATES]
    pending = {s["id"]: s for s in ranked}

    lanes = []
    for cid in crew_ids:
        crew = city.crews[cid]
        depot = city.depot_pos(crew)
        lanes.append({
            "crew_id": cid,
            "vehicle": crew["vehicle"],
            "depot": depot,
            "pos": depot,
            "t": 0.0,
            "km": 0.0,
            "service_km": 0.0,
            "stops": [],
        })

    progress = True
    while pending and progress:
        progress = False
        for lane in lanes:
            speed = lane["vehicle"]["speed_kmh"]
            best = None
            for sid, s in pending.items():
                coords = oriented(s["coords"], lane["pos"])
                dist = haversine_km(lane["pos"], coords[0])
                d_min = dist / speed * 60
                s_min = s["length_km"] / speed * 60 * OVERHEAD
                if lane["t"] + d_min + s_min > budget:
                    continue
                key = (-effective_priority(city, s), dist)
                if best is None or key < best[0]:
                    best = (key, sid, coords, dist, d_min, s_min)
            if best is None:
                continue
            _, sid, coords, dist, d_min, s_min = best
            s = pending.pop(sid)
            deadhead = [list(lane["pos"]), list(coords[0])]
            road_km = dist
            if graph is not None:
                deadhead = graph.path_between(lane["pos"], coords[0])
                road_km = polyline_km(deadhead)
                d_min = road_km / speed * 60
                if lane["t"] + d_min + s_min > budget:
                    pending[sid] = s
                    continue
            lane["stops"].append({
                "seq": len(lane["stops"]) + 1,
                "street_id": sid,
                "name": s["name"],
                "coords": coords,
                "deadhead_coords": deadhead,
                "priority": effective_priority(city, s),
                "reasons": reasons(city, s),
                "deadhead_km": round(road_km, 2),
                "service_km": round(s["length_km"], 2),
                "deadhead_start_min": round(lane["t"], 1),
                "service_start_min": round(lane["t"] + d_min, 1),
                "end_min": round(lane["t"] + d_min + s_min, 1),
                "done": False,
            })
            lane["km"] += road_km + s["length_km"]
            lane["service_km"] += s["length_km"]
            lane["t"] += d_min + s_min
            lane["pos"] = coords[-1]
            progress = True

    routes = []
    for lane in lanes:
        # непрерывный полилин всего маршрута: депо -> холостые участки -> улицы
        polyline = [list(lane["depot"])]
        for st in lane["stops"]:
            for c in (st.get("deadhead_coords") or []) + st["coords"]:
                last = polyline[-1]
                if last[0] != c[0] or last[1] != c[1]:
                    polyline.append(c)
        routes.append({
            "crew_id": lane["crew_id"],
            "tracker_id": lane["vehicle"]["tracker_id"],
            "vehicle": {"id": lane["vehicle"]["id"], "kind": lane["vehicle"]["kind"],
                        "fuel_l_per_km": lane["vehicle"]["fuel_l_per_km"]},
            "depot": lane["depot"],
            "polyline": polyline,
            "max_gap_m": round(max_gap_m(polyline), 0),
            "km": round(lane["km"], 1),
            "hours": round(lane["t"] / 60, 2),
            "stops": lane["stops"],
            "_fuel_per_km": lane["vehicle"]["fuel_l_per_km"],
            "_service_km": lane["service_km"],
        })

    fuel = sum(r["km"] * r["_fuel_per_km"] for r in routes)
    km_total = sum(r["km"] for r in routes)
    service_km = sum(r["_service_km"] for r in routes)
    for r in routes:
        del r["_fuel_per_km"]
        del r["_service_km"]

    covered = sum(len(r["stops"]) for r in routes)
    p3_covered = sum(1 for r in routes for st in r["stops"] if city.streets[st["street_id"]]["base_priority"] == 3)

    total_work_min = sum(
        s["length_km"] / PLAN_SPEED_KMH * 60 * OVERHEAD for s in city.streets.values() if is_candidate(city, s)
    )
    recommended = math.ceil(total_work_min / budget) if total_work_min else 0

    uncovered = [
        {
            "street_id": sid,
            "name": s["name"],
            "priority": effective_priority(city, s),
            "reason": "не хватило времени смены на выбранных бригадах",
        }
        for sid, s in sorted(pending.items(), key=lambda kv: -effective_priority(city, kv[1]))[:MAX_UNCOVERED]
    ]

    return {
        "routes": routes,
        "covered": covered,
        "left": candidates_total - covered,
        "candidates": candidates_total,
        "uncovered": uncovered,
        "recommended_crews": recommended,
        "eco": {
            "km_total": round(km_total, 1),
            "fuel_l": round(fuel, 1),
            "co2_kg": round(fuel * CO2_KG_PER_L, 1),
            "salt_kg": round(service_km * salt, 1),
        },
        "comparison": {
            "plan": {"covered": covered, "p3_covered": p3_covered, "km": round(km_total, 1)},
            "baseline": _baseline(city, crew_ids, hours, ice),
        },
    }


def _baseline(city, crew_ids, hours, ice):
    budget = hours * 60
    cands = sorted((s for s in city.streets.values() if is_candidate(city, s)), key=lambda s: s["id"])
    lanes = []
    for cid in crew_ids:
        crew = city.crews[cid]
        lanes.append({
            "pos": city.depot_pos(crew),
            "speed": crew["vehicle"]["speed_kmh"],
            "t": 0.0,
            "km": 0.0,
        })
    covered = []
    rr = 0
    for s in cands:
        for k in range(len(lanes)):
            lane = lanes[(rr + k) % len(lanes)]
            dist = haversine_km(lane["pos"], s["coords"][0])
            need = dist / lane["speed"] * 60 + s["length_km"] / lane["speed"] * 60 * OVERHEAD
            if lane["t"] + need <= budget:
                lane["t"] += need
                lane["km"] += dist + s["length_km"]
                lane["pos"] = s["coords"][-1]
                covered.append(s)
                rr = (rr + k + 1) % len(lanes)
                break
    return {
        "covered": len(covered),
        "p3_covered": sum(1 for s in covered if s["base_priority"] == 3),
        "km": round(sum(lane["km"] for lane in lanes), 1),
    }
