"""道路データに標高を付ける（勾配の案内用）。国土地理院の標高タイル (DEM10B, dem_png) を使う。

使い方:
  python tools/fetch_elevation.py [データ名 ...]     省略すると app/data/index.json の全データ

- 高速道路・国道・主要地方道とそのランプだけに付ける（細い道は対象外）
- 橋・トンネルの上のノードは地面の標高と違うので付けない（アプリ側で前後から補間する）
- 橋の判定のため、OSM の bridge タグを Overpass API で問い合わせる
- 取得したタイルは tools/.cache/dem/ に保存して再利用する（消しても問題ない）

出典: 国土地理院 標高タイル（https://maps.gsi.go.jp/development/ichiran.html）
"""
import concurrent.futures as cf
import json
import math
import os
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from pathlib import Path

from osmlib import DATA_DIR, overpass, tiles

Z = 14
URL = "https://cyberjapandata.gsi.go.jp/xyz/dem_png/{z}/{x}/{y}.png"
CACHE = Path(os.environ.get("DEM_CACHE") or Path(__file__).resolve().parent / ".cache" / "dem")
TARGET = {"motorway", "motorway_link", "trunk", "trunk_link", "primary", "primary_link"}


def decode_png(data):
    """RGB 8bit の PNG を [256*256] の標高 [m]（無効値は None）にする"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos, idat, w, h, ctype = 8, b"", 0, 0, 0
    palette = None
    while pos < len(data):
        n, typ = struct.unpack(">I4s", data[pos:pos + 8])
        body = data[pos + 8:pos + 8 + n]
        if typ == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", body[:10])
            assert depth == 8 and ctype in (2, 3), (depth, ctype)
        elif typ == b"PLTE":
            palette = body
        elif typ == b"IDAT":
            idat += body
        pos += 12 + n
    bpp = 3 if ctype == 2 else 1
    raw = zlib.decompress(idat)
    stride = w * bpp
    out = bytearray(h * stride)
    prev = bytearray(stride)
    i = 0
    for y in range(h):
        f = raw[i]
        line = bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        if f == 1:
            for x in range(bpp, stride):
                line[x] = (line[x] + line[x - bpp]) & 255
        elif f == 2:
            for x in range(stride):
                line[x] = (line[x] + prev[x]) & 255
        elif f == 3:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                line[x] = (line[x] + ((a + prev[x]) >> 1)) & 255
        elif f == 4:
            for x in range(stride):
                a = line[x - bpp] if x >= bpp else 0
                b = prev[x]
                c = prev[x - bpp] if x >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                line[x] = (line[x] + pr) & 255
        out[y * stride:(y + 1) * stride] = line
        prev = line
    ele = [None] * (w * h)
    for k in range(w * h):
        if bpp == 3:
            r, g, b = out[3 * k], out[3 * k + 1], out[3 * k + 2]
        else:
            j = out[k] * 3
            r, g, b = palette[j], palette[j + 1], palette[j + 2]
        v = (r << 16) | (g << 8) | b
        if v == 1 << 23:
            continue
        ele[k] = (v - (1 << 24) if v > 1 << 23 else v) * 0.01
    return ele


def tile_xy(lat, lon):
    n = 2 ** Z
    x = (lon + 180) / 360 * n
    y = (1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def get_tile(t):
    x, y = t
    f = CACHE / f"{Z}_{x}_{y}.png"
    if f.exists():
        data = f.read_bytes()
    else:
        req = urllib.request.Request(URL.format(z=Z, x=x, y=y), headers={"User-Agent": "road-atc-fetch/1.0"})
        data = b""
        for attempt in range(4):
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                break
            except urllib.error.HTTPError as ex:
                if ex.code == 404:  # 海など、タイルが無い所
                    break
                time.sleep(3 * (attempt + 1))
            except Exception:
                time.sleep(3 * (attempt + 1))
        f.write_bytes(data)
    return decode_png(data) if data else None


def bridges(ids, bbox, types):
    """way ID のうち橋 (bridge=*) のもの。範囲を 0.5 度ごとに区切り、データにある道路種別だけ問い合わせる"""
    out = set()
    hw = "|".join(sorted(types))
    for t in tiles(*bbox, 0.5, 0.5):
        s, w, n, e = t
        q = f'[out:json][timeout:300];way["highway"~"^({hw})$"]["bridge"]["bridge"!="no"]({s},{w},{n},{e});out ids;'
        res = overpass(q, tries=12)
        out |= {el["id"] for el in res["elements"]}
        time.sleep(2)
    return out & ids


def other_bridges(name):
    """他のデータ（橋の印つき）にある way ID 全部と、そのうち橋のもの"""
    known, br = set(), set()
    for x in json.loads((DATA_DIR / "index.json").read_text(encoding="utf-8")):
        if Path(x["file"]).stem == name:
            continue
        d = json.loads((DATA_DIR / x["file"]).read_text(encoding="utf-8"))
        if not any("br" in w for w in d["ways"]):
            continue
        for w in d["ways"]:
            known.add(w["id"])
            if w.get("br"):
                br.add(w["id"])
    return known, br


def process(name):
    path = DATA_DIR / f"{name}.json"
    d = json.loads(path.read_text(encoding="utf-8"))
    if add_elevation(d, name):
        path.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"  保存しました: {path.name}  標高 {len(d['eleI'])} 点")


def add_elevation(d, name="", threads=4, pbf=False):
    """道路データ（dict）に標高を付ける。付けたら True。pbf=True は .osm.pbf から作ったデータ（橋の印が必ずある）"""
    CACHE.mkdir(parents=True, exist_ok=True)
    nodes = d["nodes"]
    ways = [w for w in d["ways"] if w.get("h") in TARGET]
    print(f"{name}: 対象の道路 {len(ways)} 本。橋を問い合わせ中…")
    if pbf or any("br" in w for w in d["ways"]):  # 取得時に橋の印を保存してあるデータ
        br = {w["id"] for w in ways if w.get("br")}
    elif "--overpass" in sys.argv:
        br = bridges({w["id"] for w in ways}, d["bbox"], {w["h"] for w in ways})
    else:
        # 橋の印が無い古いデータ：同じ道路を含む他のデータの印を使う。どこにも無い道路は標高を付けない
        known, br = other_bridges(name)
        before = len(ways)
        ways = [w for w in ways if w["id"] in known]
        print(f"  橋の情報がある道路 {len(ways)}/{before} 本だけに付けます")
    ground = set()
    for w in ways:
        if w.get("tn") or w["id"] in br:
            continue
        ground.update(w["n"])
    print(f"  橋 {len(br)} 本 / 標高を付けるノード {len(ground)}")

    need = {}
    for i in ground:
        x, y = tile_xy(nodes[2 * i], nodes[2 * i + 1])
        need.setdefault((int(x), int(y)), []).append((i, x, y))
    todo = [t for t in need if not (CACHE / f"{Z}_{t[0]}_{t[1]}.png").exists()]
    print(f"  標高タイル {len(need)} 枚（うち新規取得 {len(todo)} 枚）")

    eleI, eleV = [], []
    done = 0
    with cf.ThreadPoolExecutor(threads) as ex:
        for t, tile in zip(need, ex.map(get_tile, need)):
            done += 1
            if done % 100 == 0:
                print(f"  {done}/{len(need)}")
            if not tile:
                continue
            for i, x, y in need[t]:
                px, py = (x - t[0]) * 256 - 0.5, (y - t[1]) * 256 - 0.5
                x0, y0 = max(0, min(254, int(math.floor(px)))), max(0, min(254, int(math.floor(py))))
                fx, fy = min(1, max(0, px - x0)), min(1, max(0, py - y0))
                vs = [tile[(y0 + dy) * 256 + x0 + dx] for dy in (0, 1) for dx in (0, 1)]
                if any(v is None for v in vs):
                    v = next((v for v in vs if v is not None), None)
                    if v is None:
                        continue
                else:
                    v = (vs[0] * (1 - fx) + vs[1] * fx) * (1 - fy) + (vs[2] * (1 - fx) + vs[3] * fx) * fy
                eleI.append(i)
                eleV.append(round(v * 10))
    order = sorted(range(len(eleI)), key=lambda k: eleI[k])
    d["eleI"] = [eleI[k] for k in order]
    d["eleV"] = [eleV[k] for k in order]  # 0.1 m 単位
    d["eleSrc"] = "国土地理院 標高タイル (DEM10B)"
    return True


def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    names = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not names:
        names = [Path(x["file"]).stem for x in json.loads((DATA_DIR / "index.json").read_text(encoding="utf-8"))]
    for n in names:
        process(n)


if __name__ == "__main__":
    main()
