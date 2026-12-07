from .geo import lerp, point_at, polyline_km


def _along(coords, start_km, target_km):
    """Точка на полилинии на расстоянии target_km от начала, с учётом смещения start_km."""
    total = polyline_km(coords)
    walked = start_km
    for a, b in zip(coords, coords[1:]):
        seg = polyline_km([a, b])
        if seg > 0 and walked + seg >= target_km:
            t = (target_km - walked) / seg
            return lerp(a, b, t)
        walked += seg
    return coords[-1]


def _stop_position(stops, depot, elapsed):
    prev = depot
    for st in stops:
        dead = st.get("deadhead_coords") or [prev, st["coords"][0]]
        if elapsed < st["service_start_min"]:
            span = st["service_start_min"] - st["deadhead_start_min"]
            t = 0.0 if span <= 0 else min(1.0, max(0.0, (elapsed - st["deadhead_start_min"]) / span))
            p = _along(dead, 0.0, polyline_km(dead) * t)
            return p[0], p[1], "deadhead", st["street_id"]
        if elapsed < st["end_min"]:
            span = st["end_min"] - st["service_start_min"]
            f = (elapsed - st["service_start_min"]) / span if span > 0 else 1.0
            p = point_at(st["coords"], f)
            return p[0], p[1], "service", st["street_id"]
        prev = dead[-1] if st.get("deadhead_coords") else st["coords"][-1]
    return prev[0], prev[1], "done", None


def fleet_state(plan, elapsed_min):
    """Позиции техники и предложения по выполнению.

    elapsed_min — минуты симуляции (учитывают паузу и ускорение).
    """
    elapsed = elapsed_min
    positions = []
    suggestions = []
    for route in plan["routes"]:
        lat, lon, status, sid = _stop_position(route["stops"], route["depot"], elapsed)
        positions.append({
            "crew_id": route["crew_id"],
            "tracker_id": route["tracker_id"],
            "vehicle": route["vehicle"]["kind"],
            "lat": lat,
            "lon": lon,
            "status": status,
            "street_id": sid,
        })
        for st in route["stops"]:
            if not st["done"] and st["end_min"] <= elapsed:
                suggestions.append({
                    "street_id": st["street_id"],
                    "name": st["name"],
                    "crew_id": route["crew_id"],
                })
    return {"elapsed_min": round(elapsed, 1), "positions": positions, "suggestions": suggestions}
