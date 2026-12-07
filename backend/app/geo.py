import math

EARTH_R_KM = 6371.0


def haversine_km(a, b):
    lat1, lon1 = map(math.radians, a)
    lat2, lon2 = map(math.radians, b)
    d = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_R_KM * math.asin(math.sqrt(d))


def polyline_km(coords):
    return sum(haversine_km(coords[i], coords[i + 1]) for i in range(len(coords) - 1))


def lerp(a, b, t):
    return [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]


def point_at(coords, fraction):
    total = polyline_km(coords)
    if total == 0 or fraction <= 0:
        return coords[0]
    if fraction >= 1:
        return coords[-1]
    target = total * fraction
    walked = 0.0
    for a, b in zip(coords, coords[1:]):
        seg = haversine_km(a, b)
        if seg > 0 and walked + seg >= target:
            return lerp(a, b, (target - walked) / seg)
        walked += seg
    return coords[-1]
