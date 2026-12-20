"""地図の背景（海岸線・湖や川の水面・県境）を OSM データファイル (.osm.pbf) から作る。
道路データ（app/data/index.json）の範囲だけを切り出して app/data/basemap.json に保存する。

使い方:
  python tools/build_basemap.py <ファイル.osm.pbf> [...]
  例: python tools/build_basemap.py tools/.cache/pbf/*.osm.pbf
  海の塗り分けだけ作り直す（保存済みの海岸線から）: python tools/build_basemap.py --sea

海の塗り分け：海岸線（左が陸）を範囲の枠でつないで陸の多角形を作り、格子（タイル）ごとに切り分けて
「全部海」「陸と海が混ざる（陸の多角形つき）」のタイルだけを保存する（全部陸のタイルは保存しない）。
必要なライブラリ: pip install osmium
"""
import json
import math
import sys
import time
from pathlib import Path

import osmium

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "app" / "data"
MIN_WATER = 0.2e6   # これより狭い水面は描かない [m²]
TOL_FINE = 8.0      # 線を間引く許容誤差 [m]（拡大時）
TOL_COARSE = 120.0  # 縮小時


def data_bbox():
    idx = json.loads((DATA / "index.json").read_text(encoding="utf-8"))
    b = [r["bbox"] for r in idx if r.get("bbox")]
    m = 0.3
    return (min(x[0] for x in b) - m, min(x[1] for x in b) - m, max(x[2] for x in b) + m, max(x[3] for x in b) + m)


class Borders(osmium.SimpleHandler):
    """県境（admin_level=4）の関係に入っている道（線）の ID"""

    def __init__(self):
        super().__init__()
        self.ids = set()

    def relation(self, r):
        t = r.tags
        if t.get("boundary") == "administrative" and t.get("admin_level") == "4":
            for m in r.members:
                if m.type == "w":
                    self.ids.add(m.ref)


class Geo(osmium.SimpleHandler):
    def __init__(self, border_ids, box):
        super().__init__()
        self.border_ids = border_ids
        self.box = box
        self.coast, self.border, self.water = {}, {}, {}

    def inbox(self, pts):
        s, w, n, e = self.box
        return any(s <= la <= n and w <= lo <= e for la, lo in pts)

    def way(self, w):
        t = w.tags
        coast = t.get("natural") == "coastline"
        border = w.id in self.border_ids and not coast and t.get("maritime") != "yes"
        if not (coast or border):
            return
        try:
            pts = [(nd.location.lat, nd.location.lon) for nd in w.nodes]
        except osmium.InvalidLocationError:
            return
        if len(pts) < 2 or not self.inbox(pts):
            return
        (self.coast if coast else self.border)[w.id] = pts

    def area(self, a):
        t = a.tags
        if not (t.get("natural") == "water" or t.get("waterway") == "riverbank" or t.get("landuse") == "reservoir"):
            return
        try:
            rings = []
            for outer in a.outer_rings():
                rings.append([(nd.location.lat, nd.location.lon) for nd in outer])
                for inner in a.inner_rings(outer):
                    rings.append([(nd.location.lat, nd.location.lon) for nd in inner])
        except Exception:
            return
        if not rings or not self.inbox(rings[0]):
            return
        if area_m2(rings[0]) < MIN_WATER:
            return
        self.water[(a.from_way(), a.orig_id())] = rings


def to_m(pts):
    la0 = pts[0][0]
    k = 111320.0
    c = math.cos(math.radians(la0))
    return [((lo * c) * k, la * k) for la, lo in pts]


def area_m2(ring):
    p = to_m(ring)
    s = 0.0
    for i in range(len(p) - 1):
        s += p[i][0] * p[i + 1][1] - p[i + 1][0] * p[i][1]
    return abs(s) / 2


def simplify(pts, tol):
    """Douglas-Peucker（メートル換算）"""
    if len(pts) < 3:
        return pts
    m = to_m(pts)
    keep = [False] * len(pts)
    keep[0] = keep[-1] = True
    stack = [(0, len(pts) - 1)]
    while stack:
        i, j = stack.pop()
        ax, ay = m[i]
        bx, by = m[j]
        dx, dy = bx - ax, by - ay
        L = math.hypot(dx, dy)
        best, bi = -1.0, -1
        for k in range(i + 1, j):
            px, py = m[k]
            d = abs(dy * (px - ax) - dx * (py - ay)) / L if L > 0 else math.hypot(px - ax, py - ay)
            if d > best:
                best, bi = d, k
        if best > tol:
            keep[bi] = True
            stack += [(i, bi), (bi, j)]
    return [p for p, k in zip(pts, keep) if k]


def join_lines(lines):
    """端点が一致する線をつなげる（描く本数と重複点を減らす）。前に続く線の無い線から順にたどる"""
    lines = [list(l) for l in lines if len(l) >= 2]
    by_start, ends = {}, set()
    for i, l in enumerate(lines):
        by_start.setdefault(l[0], []).append(i)
        ends.add(l[-1])
    used = [False] * len(lines)
    out = []
    order = [i for i, l in enumerate(lines) if l[0] not in ends] + list(range(len(lines)))
    for i in order:
        if used[i]:
            continue
        used[i] = True
        cur = list(lines[i])
        while cur[-1] != cur[0]:
            nxt = next((j for j in by_start.get(cur[-1], []) if not used[j]), None)
            if nxt is None:
                break
            used[nxt] = True
            cur += lines[nxt][1:]
        out.append(cur)
    return out


def flat(pts):
    return [round(v, 5) for p in pts for v in p]


# ---- 海の塗り分け ----
def _t(x, y, box):
    """枠の周上の位置（反時計回り、0〜4）"""
    s, w, n, e = box
    eps = 1e-9
    if abs(y - s) < eps:
        return (x - w) / (e - w)
    if abs(x - e) < eps:
        return 1 + (y - s) / (n - s)
    if abs(y - n) < eps:
        return 2 + (e - x) / (e - w)
    return 3 + (n - y) / (n - s)


def _snap(x, y, box):
    """枠の内側で途切れた海岸線の端を、いちばん近い枠の辺へ寄せる"""
    s, w, n, e = box
    d = [(y - s, (x, s)), (e - x, (e, y)), (n - y, (x, n)), (x - w, (w, y))]
    return min(d)[1]


def _inside(x, y, box):
    s, w, n, e = box
    return w < x < e and s < y < n


def _clip_seg(a, b, box):
    """線分 a-b の枠内の部分（Liang-Barsky）。無ければ None"""
    s, w, n, e = box
    x0, y0 = a
    dx, dy = b[0] - x0, b[1] - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - w), (dx, e - x0), (-dy, y0 - s), (dy, n - y0)):
        if p == 0:
            if q < 0:
                return None
        else:
            r = q / p
            if p < 0:
                if r > t1:
                    return None
                t0 = max(t0, r)
            else:
                if r < t0:
                    return None
                t1 = min(t1, r)
    return (x0 + t0 * dx, y0 + t0 * dy), (x0 + t1 * dx, y0 + t1 * dy), t0, t1


def land_polygons(chains, box):
    """海岸線（[(x=経度, y=緯度)]、左が陸）から陸の多角形（反時計回り）を作る"""
    polys, pieces, dangling = [], [], 0
    for c in chains:
        if len(c) < 2:
            continue
        if c[0] != c[-1] and _inside(*c[0], box) and _inside(*c[-1], box):
            # 両端とも枠の内側で途切れている（島の一部が欠けたデータ・範囲外の地方の一部など）
            if math.hypot(c[0][0] - c[-1][0], c[0][1] - c[-1][1]) < 0.03:
                c = c + [c[0]]  # 端どうしが近ければ閉じる
            else:
                dangling += 1  # 塗りには使わない（線は描く）
                continue
        if c[0] == c[-1]:
            if len(c) >= 4 and any(_inside(x, y, box) for x, y in c):
                polys.append(c)
            continue
        cur = None
        for a, b in zip(c, c[1:]):
            r = _clip_seg(a, b, box)
            if r is None:
                if cur:
                    pieces.append(cur)
                    cur = None
                continue
            pa, pb, t0, t1 = r
            if cur is None:
                cur = [pa]
            cur.append(pb)
            if t1 < 1:  # 枠の外へ出た
                pieces.append(cur)
                cur = None
        if cur:
            pieces.append(cur)
    # 枠の内側で途切れた端は枠へ寄せる
    fixed = []
    for pc in pieces:
        if len(pc) < 2:
            continue
        if _inside(*pc[0], box):
            pc = [_snap(*pc[0], box)] + pc
            dangling += 1
        if _inside(*pc[-1], box):
            pc = pc + [_snap(*pc[-1], box)]
            dangling += 1
        fixed.append({"pts": pc, "ts": _t(*pc[0], box), "te": _t(*pc[-1], box)})
    s, w, n, e = box
    corners = [(1.0, (e, s)), (2.0, (e, n)), (3.0, (w, n)), (4.0, (w, s))]
    used = [False] * len(fixed)
    for i0 in range(len(fixed)):
        if used[i0]:
            continue
        poly, i = [], i0
        for _ in range(len(fixed) + 1):
            used[i] = True
            poly += fixed[i]["pts"]
            te = fixed[i]["te"]
            # 反時計回りに進んで最初に来る入口
            best, bd = None, 9.0
            for j, f in enumerate(fixed):
                if used[j] and j != i0:
                    continue
                d = (f["ts"] - te) % 4.0
                if d < bd:
                    best, bd = j, d
            cs = sorted(((ct - te) % 4.0, cp) for ct, cp in corners if 0 < (ct - te) % 4.0 < bd)
            poly += [cp for _, cp in cs]
            if best is None or best == i0:
                break
            i = best
        polys.append(poly)
    return polys, dangling


def _clip_poly(poly, x0, y0, x1, y1):
    """多角形を長方形で切る（Sutherland-Hodgman。凹でも塗りは正しい）"""
    def clip(pts, inside, inter):
        out = []
        if not pts:
            return out
        prev = pts[-1]
        pin = inside(prev)
        for cur in pts:
            cin = inside(cur)
            if cin:
                if not pin:
                    out.append(inter(prev, cur))
                out.append(cur)
            elif pin:
                out.append(inter(prev, cur))
            prev, pin = cur, cin
        return out

    def ix(xc):
        return lambda a, b: (xc, a[1] + (b[1] - a[1]) * (xc - a[0]) / (b[0] - a[0]))

    def iy(yc):
        return lambda a, b: (a[0] + (b[0] - a[0]) * (yc - a[1]) / (b[1] - a[1]), yc)

    p = clip(poly, lambda q: q[0] >= x0, ix(x0))
    p = clip(p, lambda q: q[0] <= x1, ix(x1))
    p = clip(p, lambda q: q[1] >= y0, iy(y0))
    p = clip(p, lambda q: q[1] <= y1, iy(y1))
    return p


def _bbox(p):
    xs = [q[0] for q in p]
    ys = [q[1] for q in p]
    return min(xs), min(ys), max(xs), max(ys)


def _area(p):
    a = 0.0
    for i in range(len(p)):
        x0, y0 = p[i - 1]
        x1, y1 = p[i]
        a += x0 * y1 - x1 * y0
    return abs(a) / 2


def _pip(x, y, poly):
    c = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c


def sea_tiles(polys, box, size):
    """格子ごとの塗り分け：[[経度0, 緯度0, [陸の多角形（平坦）...]], ...]（全部陸のタイルは入れない）"""
    s, w, n, e = box
    P = [(p, _bbox(p)) for p in polys]
    nx, ny = math.ceil((e - w) / size), math.ceil((n - s) / size)
    big = max(1, int(round(1.0 / size)))  # まず 1 度ほどの大きいタイルで切ってから細かく切る
    out = []
    for BI in range(0, nx, big):
        for BJ in range(0, ny, big):
            X0, Y0 = w + BI * size, s + BJ * size
            X1, Y1 = min(e, X0 + big * size), min(n, Y0 + big * size)
            sub = []
            for p, b in P:
                if b[2] < X0 or b[0] > X1 or b[3] < Y0 or b[1] > Y1:
                    continue
                q = _clip_poly(p, X0, Y0, X1, Y1) if not (b[0] >= X0 and b[2] <= X1 and b[1] >= Y0 and b[3] <= Y1) else p
                if len(q) >= 3:
                    sub.append((q, _bbox(q)))
            for i in range(BI, min(nx, BI + big)):
                for j in range(BJ, min(ny, BJ + big)):
                    x0, y0 = w + i * size, s + j * size
                    x1, y1 = min(e, x0 + size), min(n, y0 + size)
                    land, full = [], False
                    for q, b in sub:
                        if b[2] < x0 or b[0] > x1 or b[3] < y0 or b[1] > y1:
                            continue
                        r = _clip_poly(q, x0, y0, x1, y1)
                        if len(r) < 3:
                            continue
                        land.append(r)
                    # 陸の面積がタイルとほぼ同じなら全部陸
                    if land and sum(_area(r) for r in land) > (x1 - x0) * (y1 - y0) * 0.9999:
                        full = True
                    if full:
                        continue
                    if not land:  # 陸の線が通らないタイル：中心が陸の中なら全部陸
                        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                        if any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] and _pip(cx, cy, q) for q, b in sub):
                            continue
                    out.append([round(x0, 5), round(y0, 5), [[round(v, 5) for pt in r for v in pt] for r in land]])
    return out


def build_sea(out):
    s, w, n, e = out["bbox"]
    box = (s, w, n, e)
    res = {"bbox": box}
    for name, size in (("fine", 0.05), ("coarse", 0.25)):
        chains = join_lines([[(c[i + 1], c[i]) for i in range(0, len(c), 2)] for c in out[name]["coast"]])
        out[name]["coast"] = [[v for x, y in c for v in (y, x)] for c in chains]
        t0 = time.time()
        polys, dang = land_polygons(chains, box)
        tiles = sea_tiles(polys, box, size)
        print(f"  海 {name}: 陸 {len(polys)}・途切れ {dang}・タイル {len(tiles)}（{time.time() - t0:.0f} 秒）")
        res[name] = {"size": size, "tiles": tiles}
    out["sea"] = res


def main():
    files = sys.argv[1:]
    p = DATA / "basemap.json"
    if files == ["--sea"]:
        out = json.loads(p.read_text(encoding="utf-8"))
        build_sea(out)
        p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        print(f"保存: {p}（{p.stat().st_size / 1e6:.1f} MB）")
        return
    if not files:
        print(__doc__)
        sys.exit(1)
    box = data_bbox()
    print("範囲", box)
    out = build(files, box)
    p.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"保存: {p}（{p.stat().st_size / 1e6:.1f} MB）")


def build(files, box, border_ids=None):
    """範囲 box (S, W, N, E) の背景を作って dict で返す。border_ids を渡すと県境の関係を読み直さない"""
    coast, border, water = {}, {}, {}
    for f in files:
        t0 = time.time()
        if border_ids is None:
            b = Borders()
            b.apply_file(f)
            ids = b.ids
        else:
            ids = border_ids
        g = Geo(ids, box)
        g.apply_file(f, locations=True, idx="flex_mem")
        coast.update(g.coast)
        border.update(g.border)
        water.update(g.water)
        print(f"  {Path(f).name}: 海岸線 {len(g.coast)} 本・県境 {len(g.border)} 本・水面 {len(g.water)} か所（{time.time() - t0:.0f} 秒）")

    coast_l = join_lines(coast.values())  # 向きはそのまま（左が陸・右が海）
    border_l = join_lines(border.values())
    out = {"version": 1, "bbox": box}
    for name, tol in (("fine", TOL_FINE), ("coarse", TOL_COARSE)):
        out[name] = {
            "coast": [flat(simplify(l, tol)) for l in coast_l],
            "border": [flat(simplify(l, tol)) for l in border_l],
            "water": [[flat(simplify(r, tol)) for r in rings] for rings in water.values()
                      if name == "fine" or area_m2(rings[0]) > 3e6],
        }
    build_sea(out)
    return out


if __name__ == "__main__":
    main()
