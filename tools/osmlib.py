"""fetch_osm.py / fetch_expressway.py 共通：Overpass API の呼び出しと Road ATC 用 JSON への変換。"""
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

# 本家が混んでいるときは公開ミラーも順に使う
ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


class OverpassError(Exception):
    pass
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "app" / "data"

# SA/PA（highway=services / rest_area）と、その構内・取付ランプの道路を取る Overpass 文
# 前提: .sa に SA/PA の要素が入っていること。結果は .saw（道路）
SA_WAYS = """
way.sa->.saw0;
.saw0 map_to_area->.saa;
rel.sa->.sar0;
.sar0 map_to_area->.saa2;
(
  way["highway"~"^(service|motorway_link)$"](area.saa);
  way["highway"~"^(service|motorway_link)$"](area.saa2);
  way["highway"~"^(service|motorway_link)$"](around.sa:150);
)->.saw;
"""


def overpass(q, tries=6, fatal=True):
    body = urllib.parse.urlencode({"data": q}).encode()
    for attempt in range(tries):
        url = ENDPOINTS[attempt % len(ENDPOINTS)]
        req = urllib.request.Request(url, data=body, headers={"User-Agent": "road-atc-fetch/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=400) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as ex:  # 混雑時 (429/502/504) は待って再試行
            wait = 10 * (attempt // len(ENDPOINTS) + 1)
            print(f"  取得失敗 ({url.split('/')[2]}: {ex})。{wait} 秒後に再試行します")
            time.sleep(wait)
    if fatal:
        raise SystemExit("Overpass API からの取得に失敗しました")
    raise OverpassError()


class Collector:
    """複数回の取得結果をまとめる"""

    def __init__(self):
        self.nodes, self.ways, self.sa = {}, {}, {}

    def add(self, res):
        for el in res["elements"]:
            tg = el.get("tags", {})
            if tg.get("highway") in ("services", "rest_area"):
                self.sa[(el["type"], el["id"])] = el
                if el["type"] != "node":
                    continue
            if el["type"] == "node":
                self.nodes[el["id"]] = el
            elif el["type"] == "way":
                self.ways[el["id"]] = el


def speed(v):
    if not v:
        return None
    m = re.match(r"\s*(\d+)", v)
    return int(m.group(1)) if m else None


def oneway(tags):
    ow = tags.get("oneway")
    if ow in ("yes", "true", "1"):
        return 1
    if ow == "-1":
        return -1
    if ow == "no":
        return 0
    if tags.get("highway") in ("motorway",) or tags.get("junction") in ("roundabout", "circular"):
        return 1
    return 0


def sa_record(el):
    """SA/PA 1 件。polygon は [lat, lon, ...] の平坦な配列"""
    tg = el.get("tags", {})
    name = tg.get("name") or tg.get("name:ja") or ""
    kind = "sa" if tg.get("highway") == "services" else "pa"
    if "パーキングエリア" in name:
        kind = "pa"
    elif "サービスエリア" in name:
        kind = "sa"
    rec = {"name": name, "k": kind}
    poly = None
    if el["type"] == "node":
        rec["lat"], rec["lon"] = round(el["lat"], 6), round(el["lon"], 6)
    elif el.get("geometry"):
        g = el["geometry"]
        poly = [v for p in g for v in (round(p["lat"], 6), round(p["lon"], 6))]
    elif el.get("bounds"):
        b = el["bounds"]
        poly = [b["minlat"], b["minlon"], b["minlat"], b["maxlon"], b["maxlat"], b["maxlon"], b["maxlat"], b["minlon"]]
    if poly:
        rec["poly"] = poly
        lats, lons = poly[0::2], poly[1::2]
        rec["lat"], rec["lon"] = round(sum(lats) / len(lats), 6), round(sum(lons) / len(lons), 6)
    if "lat" not in rec:
        return None
    for key in ("operator", "brand"):
        if tg.get(key):
            rec[key[:2]] = tg[key]
    return rec


def convert(col):
    """Collector → (flat nodes, ways, pts, sa)"""
    idx, flat = {}, []
    ways, pts = [], []
    for wy in col.ways.values():
        tg = wy.get("tags", {})
        ns = []
        for nid in wy["nodes"]:
            if nid not in col.nodes:
                continue
            if nid not in idx:
                nd = col.nodes[nid]
                idx[nid] = len(flat) // 2
                flat += [round(nd["lat"], 6), round(nd["lon"], 6)]
            ns.append(idx[nid])
        if len(ns) < 2:
            continue
        rec = {"id": wy["id"], "n": ns, "h": tg.get("highway")}
        for key, src in (("ms", "maxspeed"), ("msf", "maxspeed:forward"), ("msb", "maxspeed:backward")):
            v = speed(tg.get(src))
            if v:
                rec[key] = v
        if tg.get("motorroad") == "yes":
            rec["mr"] = 1
        ow = oneway(tg)
        if ow:
            rec["ow"] = ow
        for key, src in (("ref", "ref"), ("name", "name")):
            if tg.get(src):
                rec[key] = tg[src]
        if tg.get("tunnel") in ("yes", "building_passage"):
            rec["tn"] = 1
        if tg.get("bridge") and tg.get("bridge") != "no":
            rec["br"] = 1
        if tg.get("toll") == "yes":
            rec["tl"] = 1
        if tg.get("service"):
            rec["sv"] = tg["service"]
        ways.append(rec)

    for nid, i in idx.items():
        tg = col.nodes[nid].get("tags", {})
        t = None
        if tg.get("railway") in ("level_crossing", "crossing"):
            t = "lc"
        elif tg.get("highway") == "stop":
            t = "stop"
        elif tg.get("highway") == "traffic_signals":
            t = "sig"
        elif tg.get("barrier") == "toll_booth":
            t = "toll"
        elif tg.get("highway") == "motorway_junction":
            t = "ic"
        if not t:
            continue
        p = {"i": i, "t": t}
        if t == "ic":  # IC・JCT の名前と番号
            if tg.get("name"):
                p["name"] = tg["name"]
            if tg.get("ref"):
                p["ref"] = tg["ref"]
        d = tg.get("direction") or tg.get("traffic_signals:direction")
        if d in ("forward", "backward"):
            p["d"] = d[0]
        pts.append(p)

    sa = [r for r in (sa_record(el) for el in col.sa.values()) if r]
    return flat, ways, pts, sa


def save(name, bbox, col, kind="area", path=None, extra=None):
    """path を指定すると、そこに書いて app/data/index.json は変えない（全国版の配布用）"""
    flat, ways, pts, sa = convert(col)
    out = {
        "version": 2,
        "name": name,
        "kind": kind,
        "bbox": list(bbox),
        "created": time.strftime("%Y-%m-%d %H:%M"),
        "source": "© OpenStreetMap contributors (ODbL)",
        "nodes": flat,
        "ways": ways,
        "pts": pts,
        "sa": sa,
    }
    out.update(extra or {})
    if path is not None:
        Path(path).write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"保存しました: {path}  ({Path(path).stat().st_size / 1e6:.1f} MB)  道路 {len(ways)} 本 / SA・PA {len(sa)} 件")
        return out
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    path = DATA_DIR / f"{name}.json"
    path.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    index_path = DATA_DIR / "index.json"
    index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else []
    index = [x for x in index if x["file"] != path.name]
    index.append({"file": path.name, "name": name, "kind": kind, "bbox": list(bbox)})
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")

    kinds = {}
    for p in pts:
        kinds[p["t"]] = kinds.get(p["t"], 0) + 1
    print(f"保存しました: {path}  ({path.stat().st_size / 1e6:.1f} MB)")
    print(f"  道路 {len(ways)} 本 / ノード {len(flat)//2} / 地点 {kinds} / SA・PA {len(sa)} 件")


def tiles(s, w, n, e, dlat, dlon):
    out = []
    lat = s
    while lat < n - 1e-9:
        lon = w
        while lon < e - 1e-9:
            out.append((lat, lon, min(lat + dlat, n), min(lon + dlon, e)))
            lon += dlon
        lat += dlat
    return out
