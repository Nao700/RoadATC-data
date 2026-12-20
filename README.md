# RoadATC-data

Road ATC（DS-ATC / ATC-NS / C-ATS 風の速度照査アプリ）用の道路データの配布場所です。
アプリの「データ」画面から、県ごと・高速道路の路線ごとにダウンロードして使います。

- 最新のデータ：[Releases](../../releases/latest)（`catalog.json` が一覧）
- 県のデータ（`pref-XX.json.gz`、XX は都道府県コード）：その県の一般道（県道以上と主な市町村道）・高速道路・SA/PA。県境の近くは隣の県の道路も約 5 km 分入っています
- 地図の背景（`base-XX.json.gz`）：海岸線・水面・県境
- 高速道路の路線（`hw-xxxxxxxx.json.gz`）：本線・IC/JCT のランプ・SA/PA。都市高速（首都高速・阪神高速など）は会社ごとに 1 つ

## 作り方

GitHub Actions の「Build road data (全国)」を手動で実行すると、Geofabrik の全国データ（japan-latest.osm.pbf）から作り直して新しい Release を出します（古い版は 2 つだけ残す）。
`tools/` は RoadATC 本体の `tools/` の写しです（直すときは本体で直して、こちらにコピーする）。

## ライセンス・出典

- 道路・地図の背景：© [OpenStreetMap contributors](https://www.openstreetmap.org/copyright)。データは [Open Database License (ODbL) 1.0](LICENSE) で提供します
- 標高（`eleI` / `eleV`）：[国土地理院 標高タイル](https://maps.gsi.go.jp/development/ichiran.html)を加工して作成
