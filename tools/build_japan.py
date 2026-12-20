"""全国版の道路データ（県ごと・高速道路の路線ごと）を作る。GitHub Actions（RoadATC-data の build-data）で動かす。

前もって Geofabrik の japan-latest.osm.pbf を osmium で絞っておく（ワークフローを参照）:
  roads.pbf  道路（service 以外）・地点・県境の関係
  sa.pbf     SA/PA と、その構内の道路（service・motorway_link）
  base.pbf   海岸線・水面・県境

使い方:
  python tools/build_japan.py prepare roads.pbf sa.pbf base.pbf work/        県境と SA/PA を work/ に保存
  python tools/build_japan.py prefs   roads.pbf base.pbf work/ out/ 13 14 …  県ごと（番号は JIS の都道府県コード）
  python tools/build_japan.py routes  roads.pbf work/ out/                    高速道路の路線ごと
  python tools/build_japan.py catalog out/ <版>                               out/catalog.json を作る

出力（out/）: pref-13.json.gz（道路）・base-13.json.gz（地図の背景）・hw-xxxxxxxx.json.gz・*.meta.json（一覧用）
県境の近くは隣の県の道路も BUF_CELLS セル（約 1 km/セル）分入れる（県境をまたいで走っても途切れないように）。
"""
import gzip
import hashlib
import json
import math
import os
import pickle
import re
import sys
import time
from pathlib import Path

import osmium

sys.path.insert(0, str(Path(__file__).resolve().parent))
from osmlib import Collector, save  # noqa: E402
from build_from_pbf import AREA_HW, LINKS, SA_TAGS, interesting, tagdict, WAY_KEYS, in_poly, dist_m  # noqa: E402

CELL = 0.01
BUF_CELLS = 5
DATA_FORMAT = 2

PREFS = [
    (1, "北海道", "北海道"), (2, "青森県", "東北"), (3, "岩手県", "東北"), (4, "宮城県", "東北"), (5, "秋田県", "東北"),
    (6, "山形県", "東北"), (7, "福島県", "東北"), (8, "茨城県", "関東"), (9, "栃木県", "関東"), (10, "群馬県", "関東"),
    (11, "埼玉県", "関東"), (12, "千葉県", "関東"), (13, "東京都", "関東"), (14, "神奈川県", "関東"), (15, "新潟県", "中部"),
    (16, "富山県", "中部"), (17, "石川県", "中部"), (18, "福井県", "中部"), (19, "山梨県", "中部"), (20, "長野県", "中部"),
    (21, "岐阜県", "中部"), (22, "静岡県", "中部"), (23, "愛知県", "中部"), (24, "三重県", "近畿"), (25, "滋賀県", "近畿"),
    (26, "京都府", "近畿"), (27, "大阪府", "近畿"), (28, "兵庫県", "近畿"), (29, "奈良県", "近畿"), (30, "和歌山県", "近畿"),
    (31, "鳥取県", "中国"), (32, "島根県", "中国"), (33, "岡山県", "中国"), (34, "広島県", "中国"), (35, "山口県", "中国"),
    (36, "徳島県", "四国"), (37, "香川県", "四国"), (38, "愛媛県", "四国"), (39, "高知県", "四国"), (40, "福岡県", "九州・沖縄"),
    (41, "佐賀県", "九州・沖縄"), (42, "長崎県", "九州・沖縄"), (43, "熊本県", "九州・沖縄"), (44, "大分県", "九州・沖縄"),
    (45, "宮崎県", "九州・沖縄"), (46, "鹿児島県", "九州・沖縄"), (47, "沖縄県", "九州・沖縄"),
]
# 都市高速は路線（号線）が多いので会社ごとに 1 つにまとめる
URBAN = ["首都高速", "阪神高速", "名古屋高速", "福岡高速", "北九州高速", "広島高速"]


# ---------- 県境と SA/PA（最初に 1 回） ----------
class Bounds(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.rings, self.border_ids = {}, set()
        self.names = {p[1] for p in PREFS}

    def relation(self, r):
        t = r.tags
        if t.get("boundary") == "administrative" and t.get("admin_level") == "4":
            for m in r.members:
                if m.type == "w":
                    self.border_ids.add(m.ref)

    def area(self, a):
        t = a.tags
        if t.get("boundary") == "administrative" and t.get("admin_level") == "4" and t.get("name") in self.names:
            for ring in a.outer_rings():
                self.rings.setdefault(t["name"], []).append([(nd.location.lat, nd.location.lon) for nd in ring])


class SaElems(osmium.SimpleHandler):
    def __init__(self):
        super().__init__()
        self.sa = {}

    def node(self, n):
        if n.tags.get("highway") in SA_TAGS:
            self.sa[("node", n.id)] = {"type": "node", "id": n.id, "lat": n.location.lat, "lon": n.location.lon, "tags": dict(n.tags)}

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


def sa_center(el):
    g = el.get("geometry")
    return (sum(p["lat"] for p in g) / len(g), sum(p["lon"] for p in g) / len(g)) if g else (el["lat"], el["lon"])


class SaWays(osmium.SimpleHandler):
    """SA/PA の構内の道路（service・motorway_link）。which(lat, lon) は SA/PA のキーか None"""

    def __init__(self, which):
        super().__init__()
        self.which = which
        self.ways, self.by_sa = {}, {}

    def way(self, w):
        if w.tags.get("highway") not in ("service", "motorway_link"):
            return
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        keys = {k for k in (self.which(la, lo) for la, lo in coords) if k}
        if keys:
            self.ways[w.id] = {"nodes": [nd.ref for nd in w.nodes], "coords": coords, "tags": tagdict(w.tags, WAY_KEYS)}
            for k in keys:
                self.by_sa.setdefault(k, []).append(w.id)


def prepare(roads, sa_pbf, base, work):
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    b = Bounds()
    b.apply_file(base, locations=True, idx="flex_mem")
    print(f"県境: {len(b.rings)} 都道府県（{time.time() - t0:.0f} 秒）")
    missing = [p[1] for p in PREFS if p[1] not in b.rings]
    if missing:
        print("  見つからない:", missing)
    (work / "bounds.pickle").write_bytes(pickle.dumps({"rings": b.rings, "border_ids": b.border_ids}))

    t0 = time.time()
    h = SaElems()
    h.apply_file(sa_pbf, locations=True, idx="flex_mem")
    print(f"SA/PA: {len(h.sa)} 件（{time.time() - t0:.0f} 秒）")
    G = 0.01
    grid = {}
    for k, el in h.sa.items():
        if "geometry" in el:
            poly = [(p["lat"], p["lon"]) for p in el["geometry"]]
            box = (min(p[0] for p in poly), max(p[0] for p in poly), min(p[1] for p in poly), max(p[1] for p in poly))
            ent = (box, poly, None, k)
        else:
            c = (el["lat"], el["lon"])
            box = (c[0] - 0.0015, c[0] + 0.0015, c[1] - 0.002, c[1] + 0.002)
            ent = (box, None, c, k)
        for i in range(int(box[0] // G), int(box[1] // G) + 1):
            for j in range(int(box[2] // G), int(box[3] // G) + 1):
                grid.setdefault((i, j), []).append(ent)

    def which(la, lo):
        for (s, n, w, e), poly, c, k in grid.get((int(la // G), int(lo // G)), ()):
            if s <= la <= n and w <= lo <= e:
                if poly and in_poly(poly, la, lo):
                    return k
                if c and dist_m((la, lo), c) <= 150:
                    return k
        return None

    t0 = time.time()
    sw = SaWays(which)
    sw.apply_file(sa_pbf, locations=True, idx="flex_mem")
    print(f"SA/PA の構内の道路: {len(sw.ways)} 本（{time.time() - t0:.0f} 秒）")
    (work / "sa.pickle").write_bytes(pickle.dumps({"sa": h.sa, "ways": sw.ways, "by_sa": sw.by_sa}))


# ---------- 県ごと ----------
def pref_cells(rings):
    """県境の内側（と境界にかかるセル）"""
    cells = set()
    for ring in rings:
        k = max(1, len(ring) // 2000)
        poly = ring[::k]
        for la, lo in ring:
            cells.add((int(la // CELL), int(lo // CELL)))
        lats = [p[0] for p in poly]
        lons = [p[1] for p in poly]
        for i in range(int(min(lats) // CELL), int(max(lats) // CELL) + 1):
            # 行ごとに多角形と交わる経度を求めて、その間を埋める（セルごとの判定より速い）
            la = (i + 0.5) * CELL
            xs = []
            for a in range(len(poly)):
                y1, x1 = poly[a - 1]
                y2, x2 = poly[a]
                if (y1 > la) != (y2 > la):
                    xs.append(x1 + (la - y1) * (x2 - x1) / (y2 - y1))
            xs.sort()
            for a in range(0, len(xs) - 1, 2):
                for j in range(int(xs[a] // CELL), int(xs[a + 1] // CELL) + 1):
                    cells.add((i, j))
    return cells


def dilate(cells, r):
    out = set(cells)
    for (i, j) in cells:
        for di in range(-r, r + 1):
            for dj in range(-r, r + 1):
                out.add((i + di, j + dj))
    return out


class RoadPass(osmium.SimpleHandler):
    """セルの集合 cells にかかる道路（AREA_HW）と、その範囲の地点"""

    def __init__(self, cells, box, hw=AREA_HW):
        super().__init__()
        self.cells, self.box, self.hw = cells, box, hw
        self.ways, self.points = {}, {}

    def inside(self, la, lo):
        s, w, n, e = self.box
        return s <= la <= n and w <= lo <= e and (int(la // CELL), int(lo // CELL)) in self.cells

    def node(self, n):
        if interesting(n.tags):
            la, lo = n.location.lat, n.location.lon
            s, w, nn, e = self.box
            if s <= la <= nn and w <= lo <= e:
                self.points[n.id] = dict(n.tags)

    def way(self, w):
        if w.tags.get("highway") not in self.hw:
            return
        try:
            coords = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        if any(self.inside(la, lo) for la, lo in coords):
            self.ways[w.id] = {"nodes": [nd.ref for nd in w.nodes], "coords": coords, "tags": tagdict(w.tags, WAY_KEYS)}


class AllMotorways(RoadPass):
    """全国の高速道路の本線・ランプと、全国の地点"""

    def __init__(self):
        super().__init__(None, (-90, -180, 90, 180), hw={"motorway"} | LINKS)

    def inside(self, la, lo):
        return True


def collect(ways, points, sa_data, chosen):
    """道路と SA/PA から Collector を作る"""
    col = Collector()
    allw = dict(ways)
    for k in chosen:
        for wid in sa_data["by_sa"].get(k, ()):
            allw.setdefault(wid, sa_data["ways"][wid])
    for i, w in allw.items():
        col.ways[i] = {"id": i, "nodes": w["nodes"], "tags": w["tags"]}
        for nid, (la, lo) in zip(w["nodes"], w["coords"]):
            if nid not in col.nodes:
                col.nodes[nid] = {"lat": la, "lon": lo, "tags": points.get(nid, {})}
    col.sa = {k: sa_data["sa"][k] for k in chosen}
    lats = [n["lat"] for n in col.nodes.values()]
    lons = [n["lon"] for n in col.nodes.values()]
    bbox = (round(min(lats), 3), round(min(lons), 3), round(max(lats), 3), round(max(lons), 3))
    return col, bbox


def finish(d, out, stem, meta, elevation=True):
    """標高を付けて .json.gz と一覧用の .meta.json を書く"""
    if elevation and not os.environ.get("NO_ELEVATION"):
        from fetch_elevation import add_elevation
        try:
            add_elevation(d, stem, threads=int(os.environ.get("DEM_THREADS", "2")), pbf=True)
        except Exception as e:  # 標高が取れなくても道路データは出す
            print(f"  標高を付けられません: {e}")
    raw = json.dumps(d, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    gz = gzip.compress(raw, 9)
    (out / f"{stem}.json.gz").write_bytes(gz)
    meta.update({"file": f"{stem}.json.gz", "size": len(gz), "raw": len(raw), "bbox": d["bbox"]})
    (out / f"{stem}.meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    print(f"  {stem}: {len(raw) / 1e6:.1f} MB → {len(gz) / 1e6:.1f} MB")
    return meta


def build_prefs(roads, base, work, out, codes):
    work, out = Path(work), Path(out)
    out.mkdir(parents=True, exist_ok=True)
    bounds = pickle.loads((work / "bounds.pickle").read_bytes())
    sa_data = pickle.loads((work / "sa.pickle").read_bytes())
    from build_basemap import build as build_base
    for code in codes:
        _, name, region = next(p for p in PREFS if p[0] == code)
        rings = bounds["rings"].get(name)
        if not rings:
            print(f"{name}: 県境が無いので飛ばします")
            continue
        t0 = time.time()
        core = pref_cells(rings)
        cells = dilate(core, BUF_CELLS)
        lat = [c[0] for c in cells]
        lon = [c[1] for c in cells]
        box = (min(lat) * CELL, min(lon) * CELL, (max(lat) + 1) * CELL, (max(lon) + 1) * CELL)
        h = RoadPass(cells, box)
        h.apply_file(roads, locations=True, idx="flex_mem")
        chosen = [k for k, el in sa_data["sa"].items() if (lambda c: (int(c[0] // CELL), int(c[1] // CELL)) in cells)(sa_center(el))]
        print(f"{name}: 道路 {len(h.ways)} 本・SA/PA {len(chosen)}（{time.time() - t0:.0f} 秒）")
        col, bbox = collect(h.ways, h.points, sa_data, chosen)
        stem = f"pref-{code:02d}"
        d = save(name, bbox, col, "area", path=out / f"{stem}.json")
        (out / f"{stem}.json").unlink()
        meta = finish(d, out, stem, {"id": stem, "kind": "pref", "name": name, "region": region, "code": code})
        # 地図の背景（道路のある範囲 + 少し）
        m = 0.05
        bbx = (bbox[0] - m, bbox[1] - m, bbox[2] + m, bbox[3] + m)
        t0 = time.time()
        bm = build_base([base], bbx, border_ids=bounds["border_ids"])
        raw = json.dumps(bm, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        gz = gzip.compress(raw, 9)
        (out / f"base-{code:02d}.json.gz").write_bytes(gz)
        meta["base"] = {"file": f"base-{code:02d}.json.gz", "size": len(gz), "raw": len(raw)}
        (out / f"{stem}.meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        print(f"  背景: {len(raw) / 1e6:.1f} MB → {len(gz) / 1e6:.1f} MB（{time.time() - t0:.0f} 秒）")
        del h, col, d


# ---------- 高速道路の路線ごと ----------
def route_key(name):
    name = name.split(";")[0].strip()
    for u in URBAN:
        if name.startswith(u):
            return u + "（全線）"
    return name


def way_len_km(coords):
    return sum(dist_m(a, b) for a, b in zip(coords, coords[1:])) / 1000


def build_routes(roads, work, out):
    work, out = Path(work), Path(out)
    out.mkdir(parents=True, exist_ok=True)
    sa_data = pickle.loads((work / "sa.pickle").read_bytes())
    t0 = time.time()
    h = AllMotorways()
    h.apply_file(roads, locations=True, idx="flex_mem")
    ways, points = h.ways, h.points
    print(f"高速道路: 本線・ランプ {len(ways)} 本（{time.time() - t0:.0f} 秒）")

    groups = {}
    for i, w in ways.items():
        if w["tags"].get("highway") == "motorway" and w["tags"].get("name"):
            groups.setdefault(route_key(w["tags"]["name"]), []).append(i)
    node_ways = {}
    for i, w in ways.items():
        if w["tags"].get("highway") in LINKS:
            for n in w["nodes"]:
                node_ways.setdefault(n, []).append(i)
    # SA/PA の格子（本線から 400 m 以内を探す）
    G = 0.004
    sa_grid = {}
    for k, el in sa_data["sa"].items():
        c = sa_center(el)
        sa_grid.setdefault((int(c[0] / G), int(c[1] / G)), []).append((c, k))

    for name, main in sorted(groups.items(), key=lambda x: -len(x[1])):
        km = sum(way_len_km(ways[i]["coords"]) for i in main) / 2  # 上下線で 2 倍になるので半分
        if km < 1:
            continue
        sel = set(main)
        frontier = {n for i in main for n in ways[i]["nodes"]}
        for _ in range(3):  # IC・JCT のランプを 3 段までたどる
            nxt = set()
            for n in frontier:
                for i in node_ways.get(n, ()):
                    if i not in sel:
                        sel.add(i)
                        nxt.update(ways[i]["nodes"])
            frontier = nxt
        chosen = set()
        for i in main:
            for la, lo in ways[i]["coords"]:
                gi, gj = int(la / G), int(lo / G)
                for dx in (-1, 0, 1):
                    for dy in (-1, 0, 1):
                        for c, k in sa_grid.get((gi + dx, gj + dy), ()):
                            if k not in chosen and dist_m((la, lo), c) < 400:
                                chosen.add(k)
        col, bbox = collect({i: ways[i] for i in sel}, points, sa_data, chosen)
        hid = "hw-" + hashlib.md5(name.encode("utf-8")).hexdigest()[:8]
        d = save(name, bbox, col, "expressway", path=out / f"{hid}.json")
        (out / f"{hid}.json").unlink()
        finish(d, out, hid, {"id": hid, "kind": "hw", "name": name, "km": round(km), "note": f"約 {round(km)} km"})


# ---------- 一覧 ----------
def catalog(out, version):
    out = Path(out)
    metas = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(out.glob("*.meta.json"))]
    prefs = sorted([m for m in metas if m["kind"] == "pref"], key=lambda m: m["code"])
    hws = sorted([m for m in metas if m["kind"] == "hw"], key=lambda m: -m.get("km", 0))
    cat = {"format": DATA_FORMAT, "version": version, "created": time.strftime("%Y-%m-%d %H:%M"),
           "source": "© OpenStreetMap contributors (ODbL)", "elevation": "国土地理院 標高タイルを加工して作成",
           "packs": prefs + hws}
    (out / "catalog.json").write_text(json.dumps(cat, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tot = sum(m["size"] + m.get("base", {}).get("size", 0) for m in metas)
    print(f"catalog.json: 県 {len(prefs)}・路線 {len(hws)}・合計 {tot / 1e6:.0f} MB")


def main():
    a = sys.argv[1:]
    if not a:
        print(__doc__)
        sys.exit(1)
    if a[0] == "prepare":
        prepare(*a[1:5])
    elif a[0] == "prefs":
        build_prefs(a[1], a[2], a[3], a[4], [int(x) for x in a[5:]])
    elif a[0] == "routes":
        build_routes(a[1], a[2], a[3])
    elif a[0] == "catalog":
        catalog(a[1], a[2])
    else:
        print(__doc__)
        sys.exit(1)


if __name__ == "__main__":
    main()
