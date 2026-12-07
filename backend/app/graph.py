"""Граф дорожной сети и поиск маршрута (A*).

Узлы — координаты точек улиц (округление до 6 знаков, ~0.1 м). Рёбра — отрезки улиц.
Индекс узлов — пространственная сетка для быстрого поиска ближайшего узла.
"""

import heapq
import math

from .geo import haversine_km

CELL = 0.002  # ~200 м, тонкая сетка для поиска ближайшего узла при A*
COARSE = 0.02  # ~2 км, грубая сетка основной компоненты


def _key(lat, lon):
    return (round(lat, 6), round(lon, 6))


class RoadGraph:
    def __init__(self, streets):
        self.adj = {}
        self.grid = {}
        for s in streets:
            coords = s["coords"]
            for a, b in zip(coords, coords[1:]):
                ka, kb = _key(a[0], a[1]), _key(b[0], b[1])
                if ka == kb:
                    continue
                d = haversine_km(ka, kb)
                self.adj.setdefault(ka, []).append((kb, d))
                self.adj.setdefault(kb, []).append((ka, d))
        for node in self.adj:
            self.grid.setdefault(self._cell(node), []).append(node)
        self._connect_components()

    def _connect_components(self):
        """Соединяет изолированные фрагменты дорог с основной сетью.

        Иначе часть улиц недостижима из депо и маршруты по ним не строятся.
        Каждый узел из меньшей компоненты связывается с ближайшим узлом
        крупнейшей (основной) компоненты.
        """
        comps = []
        seen = set()
        for start in self.adj:
            if start in seen:
                continue
            comp = set()
            stack = [start]
            while stack:
                n = stack.pop()
                if n in comp:
                    continue
                comp.add(n)
                for nb, _ in self.adj.get(n, []):
                    if nb not in comp:
                        stack.append(nb)
            seen |= comp
            comps.append(comp)
        if len(comps) <= 1:
            return
        main = max(comps, key=len)
        # грубая сетка только по узлам основной компоненты: поиск ближайшего
        # узла идёт по дешёвой квадратичной метрике, без haversine
        index = {}
        for n in main:
            index.setdefault((int(n[0] / COARSE), int(n[1] / COARSE)), []).append(n)
        for comp in comps:
            if comp is main:
                continue
            # одно ребро на компоненту: внутренняя связность уже есть,
            # поэтому достаточно присоединить её одним ближайшим узлом
            best_pair, best_d2 = None, float("inf")
            for node in list(comp)[:8]:
                target, d2 = self._nearest_main(node, index)
                if target is not None and d2 < best_d2:
                    best_pair, best_d2 = (node, target), d2
            if best_pair is None:
                continue
            a, b = best_pair
            d = haversine_km(a, b)
            self.adj[a].append((b, d))
            self.adj[b].append((a, d))

    @staticmethod
    def _nearest_main(node, index):
        """Ближайший узел основной компоненты (грубая сетка, квадратичная метрика)."""
        base = (int(node[0] / COARSE), int(node[1] / COARSE))
        coslat = math.cos(math.radians(node[0]))
        best, best_d2 = None, float("inf")
        for r in range(0, 80):
            for di in range(-r, r + 1):
                for dj in range(-r, r + 1):
                    if r > 0 and abs(di) != r and abs(dj) != r:
                        continue
                    for n in index.get((base[0] + di, base[1] + dj), ()):
                        dlat = n[0] - node[0]
                        dlon = (n[1] - node[1]) * coslat
                        d2 = dlat * dlat + dlon * dlon
                        if d2 < best_d2:
                            best, best_d2 = n, d2
            if best is not None and math.sqrt(best_d2) <= r * COARSE:
                break
        return best, best_d2

    @staticmethod
    def _cell(node):
        return (int(node[0] / CELL), int(node[1] / CELL))

    def nearest(self, lat, lon):
        """Ближайший узел графа к точке."""
        base = self._cell((lat, lon))
        best, best_d = None, float("inf")
        for r in range(0, 4):
            for di in range(-r, r + 1):
                for dj in range(-r, r + 1):
                    if r > 0 and abs(di) != r and abs(dj) != r:
                        continue
                    for node in self.grid.get((base[0] + di, base[1] + dj), []):
                        d = haversine_km((lat, lon), node)
                        if d < best_d:
                            best, best_d = node, d
            if best is not None and best_d <= r * CELL:
                break
        return best if best is not None else _key(lat, lon)

    def path(self, from_latlon, to_latlon):
        """Маршрут по дорогам между точками. Возвращает список координат."""
        start = self.nearest(from_latlon[0], from_latlon[1])
        goal = self.nearest(to_latlon[0], to_latlon[1])
        if start == goal:
            return [list(to_latlon)]
        if start not in self.adj or goal not in self.adj:
            return [list(from_latlon), list(to_latlon)]

        open_heap = [(haversine_km(start, goal), 0.0, start, None)]
        came = {}
        g_best = {start: 0.0}
        while open_heap:
            _, g, node, prev = heapq.heappop(open_heap)
            if node == goal:
                coords = []
                cur = node
                while cur is not None:
                    coords.append([cur[0], cur[1]])
                    cur = came.get(cur)
                coords.reverse()
                coords[0] = [from_latlon[0], from_latlon[1]]
                coords[-1] = [to_latlon[0], to_latlon[1]]
                return coords
            if g > g_best.get(node, math.inf):
                continue
            for nb, w in self.adj.get(node, []):
                ng = g + w
                if ng < g_best.get(nb, math.inf):
                    g_best[nb] = ng
                    came[nb] = node
                    heapq.heappush(open_heap, (ng + haversine_km(nb, goal), ng, nb, node))
        return [list(from_latlon), list(to_latlon)]

    def path_between(self, from_latlon, to_latlon):
        """Маршрут по дорогам с гарантией непрерывности.

        Отличие от path(): если обе точки снаппятся в один узел графа,
        возвращается from -> узел -> to, а не одна конечная точка —
        иначе между улицами возникает прямой «прыжок» мимо дорог.
        """
        start = self.nearest(from_latlon[0], from_latlon[1])
        goal = self.nearest(to_latlon[0], to_latlon[1])
        if start == goal:
            node = [start[0], start[1]]
            out = [[from_latlon[0], from_latlon[1]], node, [to_latlon[0], to_latlon[1]]]
            # убираем дубликаты соседних точек
            dedup = [out[0]]
            for p in out[1:]:
                if p[0] != dedup[-1][0] or p[1] != dedup[-1][1]:
                    dedup.append(p)
            return dedup
        return self.path(from_latlon, to_latlon)
