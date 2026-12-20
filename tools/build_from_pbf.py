"""Geofabrik などの OSM データファイル (.osm.pbf) から Road ATC 用の道路データを作る。
Overpass API に問い合わせないので、広い範囲・長い路線でも確実に作れる。

使い方:
  高速道路を路線名で:
    python tools/build_from_pbf.py <名前> --roads "中国自動車道,山陽自動車道" <ファイル.osm.pbf> [...]
  都道府県の一般道（県道以上・ランプ・SA/PA。住宅街の道路は含まない）:
    python tools/build_from_pbf.py <名前> --pref 三重県 S W N E <ファイル.osm.pbf> [...]
    （S W N E は県が収まるおおよその範囲。読み込む量を減らすためのもので、実際は県境で切る）
  範囲内の IC・JCT の名前だけ（既に取った地域データに後から足す）:
    python tools/build_from_pbf.py <名前> --ic-only S W N E <ファイル.osm.pbf> [...]

  データファイルは https://download.geofabrik.de/asia/japan.html の地方別ファイル。
  路線が複数の地方にまたがるときは、該当する地方のファイルを全部並べる。
  必要なライブラリ: pip install osmium
"""
import math
import pickle
from pathlib import Path
import re
import sys
import time

import osmium

from osmlib import DATA_DIR, Collector, save

LINKS = {"motorway_link", "trunk_link", "primary_link", "secondary_link"}
SA_TAGS = {"services", "rest_area"}
POINT_TAGS = (("railway", {"level_crossing", "crossing"}), ("highway", {"stop", "traffic_signals", "motorway_junction"}),
              ("barrier", {"toll_booth"}))


def interesting(tags):
    return any(tags.get(k) in v for k, v in POINT_TAGS)


def tagdict(tags, keys):
    return {k: tags.get(k) for k in keys if tags.get(k) is not None}


WAY_KEYS = ("highway", "name", "ref", "maxspeed", "maxspeed:forward", "maxspeed:backward", "oneway", "junction",
            "motorroad", "tunnel", "bridge", "toll", "service")


class Pass1(osmium.SimpleHandler):
    """本線・ランプ・SA/PA・地点（IC・料金所など）を集める"""

    def __init__(self):
        super().__init__()
        self.ways = {}     # id -> {nodes:[ids], coords:[(lat,lon)], tags}
        self.points = {}   # node id -> {lat, lon, tags}
        self.sa = {}       # key -> {type, id, tags, lat/lon or geometry}

    def node(self, n):
        t = n.tags
        if t.get("highway") in SA_TAGS:
            self.sa[("node", n.id)] = {"type": "node", "id": n.id, "lat": n.location.lat, "lon": n.location.lon, "tags": dict(t)}
        if interesting(t):
            self.points[n.id] = {"lat": n.location.lat, "lon": n.location.lon, "tags": dict(t)}

    def way(self, w):
        h = w.tags.get("highway")
        if h != "motorway" and h not in LINKS:
            return
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        self.ways[w.id] = {"nodes": [nd.ref for nd in w.nodes], "coords": coords, "tags": tagdict(w.tags, WAY_KEYS)}

    def area(self, a):
        if a.tags.get("highway") not in SA_TAGS:
            return
        try:
            ring = next(iter(a.outer_rings()))
            geom = [{"lat": nd.location.lat, "lon": nd.location.lon} for nd in ring]
        except Exception:
            return
        typ = "way" if a.from_way() else "relation"
        self.sa[(typ, a.orig_id())] = {"type": typ, "id": a.orig_id(), "geometry": geom, "tags": dict(a.tags)}


class Pass2(osmium.SimpleHandler):
    """選んだ SA/PA の構内の道路（service・ランプ）を集める"""

    def __init__(self, inside):
        super().__init__()
        self.inside = inside
        self.ways = {}

    def way(self, w):
        h = w.tags.get("highway")
        if h not in ("service", "motorway_link"):
            return
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        if any(self.inside(la, lo) for la, lo in coords):
            self.ways[w.id] = {"nodes": [nd.ref for nd in w.nodes], "coords": coords, "tags": tagdict(w.tags, WAY_KEYS)}


def in_poly(poly, la, lo):
    c = False
    j = len(poly) - 1
    for i in range(len(poly)):
        yi, xi = poly[i]
        yj, xj = poly[j]
        if (yi > la) != (yj > la) and lo < (xj - xi) * (la - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def dist_m(a, b):
    k = math.cos(math.radians(a[0]))
    return math.hypot((a[0] - b[0]) * 111320, (a[1] - b[1]) * 111320 * k)


class Cached:
    def __init__(self, d):
        self.__dict__.update(d)


def run(files, handler_factory):
    out = []
    for f in files:
        h = handler_factory()
        # 1 回目の結果はファイルごとに保存して使い回す（読み込みに数分かかるため）
        cache = Path(f + ".pass1.pickle") if isinstance(h, Pass1) else None
        if cache and cache.exists() and cache.stat().st_mtime > Path(f).stat().st_mtime:
            out.append(Cached(pickle.loads(cache.read_bytes())))
            print(f"  {Path(f).name}: 保存済みの結果を使用")
            continue
        t0 = time.time()
        h.apply_file(f, locations=True, idx="flex_mem")
        print(f"  {Path(f).name}: {time.time() - t0:.0f} 秒")
        if cache:
            cache.write_bytes(pickle.dumps({"ways": h.ways, "points": h.points, "sa": h.sa}))
        out.append(h)
    return out


def build_roads(name, names, files):
    print("1 回目：本線・ランプ・SA/PA・地点を読み込み中")
    p1s = run(files, Pass1)
    ways, points, sas = {}, {}, {}
    for h in p1s:
        ways.update(h.ways)
        points.update(h.points)
        sas.update(h.sa)

    rx = re.compile("|".join(re.escape(x) for x in names))
    main = {i for i, w in ways.items() if w["tags"].get("highway") == "motorway" and rx.search(w["tags"].get("name", ""))}
    if not main:
        raise SystemExit("指定の路線名に一致する本線が見つかりません")
    sel = set(main)
    frontier = {n for i in main for n in ways[i]["nodes"]}
    node_ways = {}
    for i, w in ways.items():
        if w["tags"].get("highway") in LINKS:
            for n in w["nodes"]:
                node_ways.setdefault(n, []).append(i)
    for _ in range(3):  # IC・JCT のランプを 3 段までたどる
        nxt = set()
        for n in frontier:
            for i in node_ways.get(n, ()):
                if i not in sel:
                    sel.add(i)
                    nxt.update(ways[i]["nodes"])
        frontier = nxt

    # 本線から 400 m 以内の SA/PA
    G = 0.004
    grid = {}
    for i in main:
        for la, lo in ways[i]["coords"]:
            grid.setdefault((int(la / G), int(lo / G)), []).append((la, lo))

    def near_main(la, lo):
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for p in grid.get((int(la / G) + dx, int(lo / G) + dy), ()):
                    if dist_m((la, lo), p) < 400:
                        return True
        return False

    chosen = {}
    for k, el in sas.items():
        if "geometry" in el:
            g = el["geometry"]
            c = (sum(p["lat"] for p in g) / len(g), sum(p["lon"] for p in g) / len(g))
        else:
            c = (el["lat"], el["lon"])
        if near_main(*c):
            chosen[k] = el
    polys = []
    for el in chosen.values():
        if "geometry" in el:
            poly = [(p["lat"], p["lon"]) for p in el["geometry"]]
            polys.append((min(p[0] for p in poly), max(p[0] for p in poly), min(p[1] for p in poly), max(p[1] for p in poly), poly, None))
        else:
            c = (el["lat"], el["lon"])
            polys.append((c[0] - 0.0015, c[0] + 0.0015, c[1] - 0.002, c[1] + 0.002, None, c))

    def inside(la, lo):
        for s, n, w, e, poly, c in polys:
            if s <= la <= n and w <= lo <= e:
                if poly and in_poly(poly, la, lo):
                    return True
                if c and dist_m((la, lo), c) <= 150:
                    return True
        return False

    print(f"2 回目：SA/PA {len(chosen)} か所の構内の道路を読み込み中")
    for h in run(files, lambda: Pass2(inside)):
        for i, w in h.ways.items():
            ways.setdefault(i, w)
            sel.add(i)

    col = Collector()
    for i in sel:
        w = ways[i]
        col.ways[i] = {"id": i, "nodes": w["nodes"], "tags": w["tags"]}
        for nid, (la, lo) in zip(w["nodes"], w["coords"]):
            if nid not in col.nodes:
                col.nodes[nid] = {"lat": la, "lon": lo, "tags": points.get(nid, {}).get("tags", {})}
    col.sa = chosen
    lats = [n["lat"] for n in col.nodes.values()]
    lons = [n["lon"] for n in col.nodes.values()]
    bbox = (round(min(lats), 3), round(min(lons), 3), round(max(lats), 3), round(max(lons), 3))
    found = {}
    for i in main:
        nm = ways[i]["tags"].get("name", "")
        found[nm] = found.get(nm, 0) + 1
    print("本線:", ", ".join(f"{k} {v}本" for k, v in sorted(found.items(), key=lambda x: -x[1])[:12]))
    save(name, bbox, col, "expressway")


def build_ic(name, bbox, files):
    s, w, n, e = bbox
    print("IC・JCT を読み込み中")
    pts = {}
    for h in run(files, Pass1):
        for nid, p in h.points.items():
            if p["tags"].get("highway") == "motorway_junction" and s <= p["lat"] <= n and w <= p["lon"] <= e:
                pts[nid] = p
    import json
    flat, out = [], []
    for p in pts.values():
        i = len(flat) // 2
        flat += [round(p["lat"], 6), round(p["lon"], 6)]
        r = {"i": i, "t": "ic"}
        if p["tags"].get("name"):
            r["name"] = p["tags"]["name"]
        if p["tags"].get("ref"):
            r["ref"] = p["tags"]["ref"]
        out.append(r)
    d = {"version": 2, "name": name, "kind": "ic", "bbox": list(bbox), "created": time.strftime("%Y-%m-%d %H:%M"),
         "source": "© OpenStreetMap contributors (ODbL)", "nodes": flat, "ways": [], "pts": out, "sa": []}
    path = DATA_DIR / f"{name}.json"
    path.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    index_path = DATA_DIR / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8"))
    index = [x for x in index if x["file"] != path.name] + [{"file": path.name, "name": name, "kind": "ic", "bbox": list(bbox)}]
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"保存しました: {path}  IC・JCT {len(out)} か所（名前あり {sum(1 for r in out if 'name' in r)}）")


AREA_HW = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link", "secondary", "secondary_link",
           "tertiary", "tertiary_link", "unclassified"}


class PrefPass(osmium.SimpleHandler):
    """都道府県の境界と、その周りの一般道・地点・SA/PA を集める"""

    def __init__(self, pref, box):
        super().__init__()
        self.pref = pref
        self.box = box  # 県のおおよその範囲（読み込む道路を絞るため。境界で最終的に切る）
        self.ways, self.points, self.sa, self.rings = {}, {}, {}, []

    def node(self, n):
        t = n.tags
        if t.get("highway") in SA_TAGS:
            self.sa[("node", n.id)] = {"type": "node", "id": n.id, "lat": n.location.lat, "lon": n.location.lon, "tags": dict(t)}
        if interesting(t):
            self.points[n.id] = {"lat": n.location.lat, "lon": n.location.lon, "tags": dict(t)}

    def way(self, w):
        if w.tags.get("highway") not in AREA_HW:
            return
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        s, w0, n, e = self.box
        if not any(s <= la <= n and w0 <= lo <= e for la, lo in coords):
            return
        self.ways[w.id] = {"nodes": [nd.ref for nd in w.nodes], "coords": coords, "tags": tagdict(w.tags, WAY_KEYS)}

    def area(self, a):
        t = a.tags
        if t.get("highway") in SA_TAGS:
            try:
                ring = next(iter(a.outer_rings()))
                geom = [{"lat": nd.location.lat, "lon": nd.location.lon} for nd in ring]
            except Exception:
                return
            typ = "way" if a.from_way() else "relation"
            self.sa[(typ, a.orig_id())] = {"type": typ, "id": a.orig_id(), "geometry": geom, "tags": dict(t)}
        elif t.get("boundary") == "administrative" and t.get("admin_level") == "4" and t.get("name") == self.pref:
            for ring in a.outer_rings():
                self.rings.append([(nd.location.lat, nd.location.lon) for nd in ring])


def pref_mask(rings, cell=0.01):
    """県境の内側（と境界にかかるセル）を 0.01 度（約 1 km）のセルで表す"""
    cells = set()
    for ring in rings:
        k = max(1, len(ring) // 800)
        poly = ring[::k]
        for la, lo in ring:
            cells.add((int(la // cell), int(lo // cell)))
        lats = [p[0] for p in poly]
        lons = [p[1] for p in poly]
        for i in range(int(min(lats) // cell), int(max(lats) // cell) + 1):
            for j in range(int(min(lons) // cell), int(max(lons) // cell) + 1):
                if (i, j) not in cells and in_poly(poly, (i + 0.5) * cell, (j + 0.5) * cell):
                    cells.add((i, j))
    return lambda la, lo: (int(la // cell), int(lo // cell)) in cells


def build_pref(name, pref, box, files):
    print(f"1 回目：{pref}の境界・道路・地点・SA/PA を読み込み中")
    ways, points, sas, rings = {}, {}, {}, []
    for f in files:
        t0 = time.time()
        h = PrefPass(pref, box)
        h.apply_file(f, locations=True, idx="flex_mem")
        print(f"  {Path(f).name}: {time.time() - t0:.0f} 秒（道路 {len(h.ways)} 本）")
        ways.update(h.ways)
        points.update(h.points)
        sas.update(h.sa)
        rings += h.rings
    if not rings:
        raise SystemExit(f"{pref} の境界が見つかりません")
    inside_pref = pref_mask(rings)
    sel = {i for i, w in ways.items() if any(inside_pref(la, lo) for la, lo in w["coords"])}

    chosen = {}
    for k, el in sas.items():
        g = el.get("geometry")
        c = (sum(p["lat"] for p in g) / len(g), sum(p["lon"] for p in g) / len(g)) if g else (el["lat"], el["lon"])
        if inside_pref(*c):
            chosen[k] = el
    polys = []
    for el in chosen.values():
        if "geometry" in el:
            poly = [(p["lat"], p["lon"]) for p in el["geometry"]]
            polys.append((min(p[0] for p in poly), max(p[0] for p in poly), min(p[1] for p in poly), max(p[1] for p in poly), poly, None))
        else:
            c = (el["lat"], el["lon"])
            polys.append((c[0] - 0.0015, c[0] + 0.0015, c[1] - 0.002, c[1] + 0.002, None, c))

    def inside_sa(la, lo):
        for s, n, w, e, poly, c in polys:
            if s <= la <= n and w <= lo <= e:
                if poly and in_poly(poly, la, lo):
                    return True
                if c and dist_m((la, lo), c) <= 150:
                    return True
        return False

    print(f"2 回目：SA/PA {len(chosen)} か所の構内の道路を読み込み中")
    for h in run(files, lambda: Pass2(inside_sa)):
        for i, w in h.ways.items():
            ways.setdefault(i, w)
            sel.add(i)

    col = Collector()
    for i in sel:
        w = ways[i]
        col.ways[i] = {"id": i, "nodes": w["nodes"], "tags": w["tags"]}
        for nid, (la, lo) in zip(w["nodes"], w["coords"]):
            if nid not in col.nodes:
                col.nodes[nid] = {"lat": la, "lon": lo, "tags": points.get(nid, {}).get("tags", {})}
    col.sa = chosen
    lats = [n["lat"] for n in col.nodes.values()]
    lons = [n["lon"] for n in col.nodes.values()]
    bbox = (round(min(lats), 3), round(min(lons), 3), round(max(lats), 3), round(max(lons), 3))
    save(name, bbox, col, "area")


def main():
    a = sys.argv[1:]
    if len(a) < 3:
        print(__doc__)
        sys.exit(1)
    name = re.sub(r"[^\w\-]", "_", a[0])
    if a[1] == "--roads":
        build_roads(name, [x.strip() for x in a[2].split(",") if x.strip()], a[3:])
    elif a[1] == "--pref":
        build_pref(name, a[2], tuple(map(float, a[3:7])), a[7:])
    elif a[1] == "--ic-only":
        build_ic(name, tuple(map(float, a[2:6])), a[6:])
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
