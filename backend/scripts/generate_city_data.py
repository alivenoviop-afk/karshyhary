"""Генерация данных по городам.

Улицы и объекты берутся из OpenStreetMap через Overpass API: все именованные улицы внутри
административной границы города и объекты (больницы, школы, детсады, остановки).
Сырой ответ кэшируется в backend/data/osm/<city>.json, повторный запуск работает без сети.

Статус уборки (расчищена или нет и когда), приоритеты сверх OSM, техника, бригады и районы
генерируются: открытых данных по ним нет.

Запуск:
    python backend/scripts/generate_city_data.py
    python backend/scripts/generate_city_data.py --city almaty --refresh
    python backend/scripts/generate_city_data.py --source synthetic

Результат: backend/data/generated/<city>.json
"""

import argparse
import json
import math
import random
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "cities.json"
DATA = HERE.parent / "data"
OUT = DATA / "generated"
RAW = DATA / "osm"

OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
HIGHWAYS = "^(motorway|trunk|primary|secondary|tertiary|unclassified|residential|living_street)$"
CRITICAL_AMENITIES = {"hospital", "school", "kindergarten"}
FACILITY_KINDS = ["hospital", "school", "kindergarten", "bus_stop"]
CRITICAL_RADIUS_KM = 0.1
CLEARED_SHARE = 0.4
GRID = 200

VEHICLE_KINDS = [
    ("plow", 15.0, 0.35, 0),
    ("salt_spreader", 18.0, 0.42, 4000),
    ("combi", 16.0, 0.40, 2500),
]


def haversine_km(a, b):
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    d = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(d))


def polyline_m(coords):
    return sum(haversine_km(coords[i], coords[i + 1]) for i in range(len(coords) - 1)) * 1000


def core_box(cfg):
    clat, clon = cfg["center"]
    dlat, dlon = cfg["core_deg"]
    return clat - dlat, clon - dlon, clat + dlat, clon + dlon


def district_for(cfg, lat, lon):
    clat, clon = cfg["center"]
    idx = (1 if lat >= clat else 0) * 2 + (1 if lon >= clon else 0)
    districts = cfg["districts"]
    return districts[idx % len(districts)]


def overpass(query, attempts=6):
    last = None
    wait = 15
    for attempt in range(attempts):
        for url in OVERPASS:
            try:
                req = urllib.request.Request(
                    url,
                    data=urllib.parse.urlencode({"data": query}).encode(),
                    headers={"User-Agent": "snow-plus-demo/1.0"},
                )
                with urllib.request.urlopen(req, timeout=700) as r:
                    return json.loads(r.read())
            except Exception as e:
                last = f"{url}: {e}"
        time.sleep(wait)
        wait = min(wait * 2, 120)
    raise RuntimeError(f"Overpass недоступен после {attempts} попыток: {last}")


def area_scope(cfg):
    area = cfg.get("area")
    if area:
        return f"{area['type']}({area['id']});map_to_area->.a;", "(area.a)"
    s, w, n, e = core_box(cfg)
    return "", f"({s},{w},{n},{e})"


def tiles(bbox, n):
    s, w, nn, e = bbox
    lat_step = (nn - s) / n
    lon_step = (e - w) / n
    for i in range(n):
        for j in range(n):
            yield (s + i * lat_step, w + j * lon_step,
                   s + (i + 1) * lat_step, w + (j + 1) * lon_step)


def fetch_osm(code, cfg, refresh):
    RAW.mkdir(parents=True, exist_ok=True)
    cache = RAW / f"{code}.json"
    if cache.exists() and not refresh:
        return json.loads(cache.read_text(encoding="utf-8"))
    head, scope = area_scope(cfg)
    n = cfg.get("tiles", 1)
    boxes = [None] if n <= 1 else list(tiles(cfg["bbox"], n))
    seen = {}
    for box in boxes:
        tile = "" if box is None else "({},{},{},{})".format(*box)
        query = (
            f"[out:json][timeout:600];{head}("
            f'way["highway"~"{HIGHWAYS}"]["name"]{scope}{tile};'
            f'node["amenity"~"^(hospital|school|kindergarten)$"]{scope}{tile};'
            f'node["highway"="bus_stop"]{scope}{tile};'
            ");out geom;"
        )
        for el in overpass(query)["elements"]:
            seen[(el["type"], el["id"])] = el
        time.sleep(2)
    elements = list(seen.values())
    cache.write_text(json.dumps(elements, ensure_ascii=False), encoding="utf-8")
    return elements


def grid_key(lat, lon):
    return int(lat * GRID), int(lon * GRID)


def category_of(tags):
    name = (tags.get("name:ru") or tags.get("name") or "").lower()
    hw = tags.get("highway")
    if "проспект" in name or "даңғыл" in name:
        return "Проспект"
    if hw in ("motorway", "trunk", "primary"):
        return "Магистраль"
    if hw == "secondary":
        return "Магистральная улица"
    if hw in ("residential", "living_street"):
        return "Жилая улица"
    if hw == "unclassified":
        return "Проезд"
    return "Улица"


BASE_BY_CATEGORY = {"Магистраль": 2, "Магистральная улица": 2, "Проспект": 2}


def build_from_osm(cfg, elements, rnd):
    nodes = [e for e in elements if e["type"] == "node"]
    ways = [e for e in elements if e["type"] == "way" and e.get("geometry")]

    facilities = []
    critical_grid = {}
    for nd in nodes:
        tags = nd.get("tags", {})
        kind = "bus_stop" if tags.get("highway") == "bus_stop" else tags.get("amenity")
        if kind not in FACILITY_KINDS:
            continue
        facilities.append({"kind": kind, "name": tags.get("name:ru") or tags.get("name") or kind,
                           "lat": nd["lat"], "lon": nd["lon"]})
        if kind in CRITICAL_AMENITIES:
            critical_grid.setdefault(grid_key(nd["lat"], nd["lon"]), []).append((nd["lat"], nd["lon"]))

    def near_critical(lat, lon):
        gi, gj = grid_key(lat, lon)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for p in critical_grid.get((gi + di, gj + dj), []):
                    if haversine_km((lat, lon), p) <= CRITICAL_RADIUS_KM:
                        return True
        return False

    streets = []
    for w in ways:
        coords = [[g["lat"], g["lon"]] for g in w["geometry"]]
        if len(coords) < 2:
            continue
        tags = w.get("tags", {})
        category = category_of(tags)
        surface = (tags.get("surface") or "").lower() or None
        base = BASE_BY_CATEGORY.get(category, 1)
        if any(near_critical(lat, lon) for lat, lon in coords):
            base = 3
        mid = coords[len(coords) // 2]
        cleared_hours = rnd.uniform(1, 72) if rnd.random() < CLEARED_SHARE else None
        streets.append({
            "id": len(streets) + 1,
            "name": tags.get("name:ru") or tags.get("name"),
            "category": category,
            "district": district_for(cfg, mid[0], mid[1]),
            "base_priority": base,
            "surface": surface,
            "length_m": round(polyline_m(coords), 1),
            "coords": coords,
            "cleared_hours_ago": round(cleared_hours, 1) if cleared_hours is not None else None,
        })
    return streets, facilities


def make_streets_synthetic(rnd, cfg, n_streets):
    s, w, n, e = core_box(cfg)
    streets = []
    for i in range(n_streets):
        horizontal = i % 2 == 0
        if horizontal:
            lat = rnd.uniform(s, n)
            lon = rnd.uniform(w, e - (e - w) * 0.3)
            direction = (0.0, 1.0)
            length = (e - w) * rnd.uniform(0.2, 0.4)
        else:
            lat = rnd.uniform(s, n - (n - s) * 0.3)
            lon = rnd.uniform(w, e)
            direction = (1.0, 0.0)
            length = (n - s) * rnd.uniform(0.2, 0.4)
        coords = [[lat, lon]]
        for _ in range(4):
            lat += direction[0] * length / 4
            lon += direction[1] * length / 4
            coords.append([round(lat, 6), round(lon, 6)])
        cleared_hours = rnd.uniform(1, 72) if rnd.random() < CLEARED_SHARE else None
        streets.append({
            "id": i + 1,
            "name": f"Улица {i + 1}",
            "category": "Улица",
            "district": district_for(cfg, coords[2][0], coords[2][1]),
            "base_priority": rnd.choices([1, 2, 3], weights=[6, 3, 1])[0],
            "length_m": round(polyline_m(coords), 1),
            "coords": coords,
            "cleared_hours_ago": round(cleared_hours, 1) if cleared_hours is not None else None,
        })
    return streets


def make_facilities_synthetic(rnd, streets):
    facilities = []
    for kind in FACILITY_KINDS:
        count = {"hospital": 2, "school": 4, "kindergarten": 4, "bus_stop": 12}[kind]
        for i in range(count):
            street = rnd.choice(streets)
            lat, lon = street["coords"][rnd.randrange(len(street["coords"]))]
            facilities.append({"kind": kind, "name": f"{kind}-{i + 1}", "lat": lat, "lon": lon})
    return facilities


def make_depots_and_fleet(rnd, cfg, streets):
    depots, vehicles, crews = [], [], []
    vid = 1
    crew_id = 1
    for d in range(cfg["depots"]):
        depot_id = d + 1
        street = rnd.choice(streets)
        lat, lon = street["coords"][0]
        depots.append({"id": depot_id, "name": f"ПЧ-{depot_id}", "lat": lat, "lon": lon})
    per_depot = max(1, cfg["crews"] // cfg["depots"])
    for depot in depots:
        for _ in range(per_depot):
            if crew_id > cfg["crews"]:
                break
            crews.append({"id": crew_id, "depot_id": depot["id"], "name": f"Бригада {crew_id}", "shift_hours": 8})
            kind, speed, fuel, reagent = rnd.choice(VEHICLE_KINDS)
            vehicles.append({
                "id": vid,
                "depot_id": depot["id"],
                "kind": kind,
                "plate": f"{rnd.choice('ABCEHKMOPTXY')}{rnd.randint(100, 999)}"
                         f"{rnd.choice('ABCEHKMOPTXY')}{rnd.choice('ABCEHKMOPTXY')} 0{depot['id']:02d}",
                "speed_kmh": speed,
                "fuel_l_per_km": fuel,
                "reagent_capacity_kg": reagent,
                "tracker_id": f"TRK-{vid:04d}",
            })
            vid += 1
            crew_id += 1
    return depots, vehicles, crews


def generate(code, seed, source, refresh):
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))[code]
    rnd = random.Random(f"{code}-{seed}")
    used_source = "synthetic"
    streets = facilities = None

    if source in ("osm", "auto"):
        try:
            elements = fetch_osm(code, cfg, refresh)
            streets, facilities = build_from_osm(cfg, elements, rnd)
            if streets:
                used_source = "osm"
        except Exception as e:
            print(f"  {code}: OSM не загружен ({e}), использую синтетику")

    if used_source == "synthetic":
        streets = make_streets_synthetic(rnd, cfg, 20 if code == "kosmos" else 60)
        facilities = make_facilities_synthetic(rnd, streets)

    depots, vehicles, crews = make_depots_and_fleet(rnd, cfg, streets)
    scope = "в административных границах" if cfg.get("area") and used_source == "osm" else "в демо-области"
    note = (
        f"Улицы и объекты: OpenStreetMap (ODbL), улицы {scope}. "
        if used_source == "osm" else "Улицы и объекты: синтетика. "
    ) + "Статус уборки, техника, бригады, районы и приоритеты условные, это демо."

    return {
        "city": {
            "code": code,
            "name": cfg["name"],
            "center": cfg["center"],
            "bbox": cfg["bbox"],
            "seed": seed,
            "source": used_source,
            "note": note,
        },
        "depots": depots,
        "vehicles": vehicles,
        "crews": crews,
        "streets": streets,
        "facilities": facilities,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--city", default="all", help="astana | almaty | pavlodar | kosmos | all")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--source", default="auto", choices=["auto", "osm", "synthetic"])
    parser.add_argument("--refresh", action="store_true", help="заново скачать из OSM, игнорируя кэш")
    args = parser.parse_args()

    codes = list(json.loads(CONFIG.read_text(encoding="utf-8")).keys()) if args.city == "all" else [args.city]
    OUT.mkdir(parents=True, exist_ok=True)
    for code in codes:
        data = generate(code, args.seed, args.source, args.refresh)
        path = OUT / f"{code}.json"
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{code}: источник {data['city']['source']}, улиц {len(data['streets'])}, "
              f"техники {len(data['vehicles'])}, объектов {len(data['facilities'])} -> {path}")


if __name__ == "__main__":
    main()
