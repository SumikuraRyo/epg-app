# 広告なし番組表アプリ プロトタイプ

個人利用専用。チューナーなしで、公開XMLTVフィードから番組表データを作り、
広告なしで見るためのプロトタイプ一式です。

## 全体構成

```
XMLTVフィード（epg.pw 主 / japanterebi 補完）
        ↓  scripts/convert.py（Python標準ライブラリのみ）
data/channels.json + data/programs/YYYY-MM-DD.json
        ↓
app/index.html（単一HTMLのWebアプリ）→ スマホで表示
        ↓ 録画したい番組は
「LINEで予約」ボタン → REGZA 55Z875R の「LINEから録画予約」へ半自動で渡す
```

定期更新は GitHub Actions（`.github/workflows/epg.yml`）が1日3回行い、
GitHub Pages へ公開する設計です（導入は `docs/github-actions-guide.md`）。

## フォルダ構成

| パス | 内容 |
|---|---|
| `app/index.html` | Webプロトタイプ本体（単一HTML。タレントタブ付き） |
| `scripts/convert.py` | XMLTV→JSON変換（正規チャンネルマスタによる名寄せ・重複排除・地デジ/BS/CS/ラジオ分類付き） |
| `talents.txt` | 収録タレントの設定ファイル（1行1名。ここに名前を足すだけでタレント追加。`名前 #ID` でID固定指定も可） |
| `scripts/fetch_all_talents.py` | `talents.txt` を読んで名前→ID解決＋全タレントの番組取得を一括実行（Actions の1日1回更新用） |
| `scripts/fetch_talents.py` | bangumi.org タレントページから出演番組を取得する本体（`--resolve 名前` でID検索、`--all` で index.json 掲載分の再取得） |
| `data/` | 生成済みJSON（実データ入り。channels.json / index.json / programs/日付別 / talents/タレント別） |
| `cache/` | ダウンロードしたXMLTVのキャッシュ（再生成用） |
| `docs/feed-report.md` | フィード3種の実測比較レポートと採用理由 |
| `docs/github-actions-guide.md` | GitHub Actions導入手順書（やること最小化版） |
| `.github/workflows/epg.yml` | 定期変換＋Pages公開のワークフロー |

## 明日の朝、最初に触る手順

1. ターミナルでこのフォルダに移動して、ローカルサーバーを起動:
   ```bash
   cd ~/workspace/epg-app-prototype
   python3 -m http.server 8000
   ```
2. スマホ（同じWi-Fi）またはPCのブラウザで開く:
   - PC: `http://localhost:8000/app/`
   - スマホ: `http://＜PCのIPアドレス＞:8000/app/`
   - ※ `file://` で直接開くとJSONが読めないので、必ずサーバー経由で開いてください。
3. 触れる機能:
   - 日付切替（今日〜7日先）、地デジ/BS/CS/その他タブ、チャンネル切替
   - 「放送中」バッジと自動スクロール
   - 検索（表示中の日・全局横断）
   - キーワード登録（★マーク。登録すると一致番組がハイライト＋件数表示。端末内に保存）
   - タレントタブ：推しタレントを登録すると、そのタレントの出演番組だけを日時順に一覧表示（タレント名タップで個人別一覧も可。登録は端末内に保存。タレントタブを開いたときにだけ data/talents/ を読み込む）
   - 番組タップ → 詳細 →「LINEで録画予約する」（文面「M/Dの（番組名）を予約」をLINEへ渡す。送信後、候補から「録画予約する」をタップして完了）

データを最新化したいとき:
```
python3 scripts/convert.py   # フィードを再ダウンロードして変換
python3 scripts/fetch_all_talents.py   # タレント番組データも更新したいとき（talents.txt の全員分。1日1回で十分）
```

## 実測サマリー（2026-11-28 時刻オフセット修正後の再生成データ）

- チャンネル 173（地デジ14 / BS20 / CS139）＋ラジオ13局（category=radio として分離。ラジオは radiko 由来）
- 番組 30,403件（TV）＋ラジオ 3,408件＝33,811件、2026-11-26〜12-05 の10日分（うちジャンル色分け用の genre 付与は69.6%。詳細は `docs/feed-report.md` の「ジャンル付与の改善」）
- タレント 20名・出演番組 228件（TV 206件＋ラジオ 22件）。bangumi.org タレントページ由来で、GitHub Actions では1日1回（01:07 JST実行時）だけ更新する。収録タレントは `talents.txt` で管理し、名前を1行足すだけで追加できる（手順は `docs/github-actions-guide.md` の「タレントの追加方法」）。詳細は `docs/talent-fetch-prototype.md`
- 時刻はフィード別に補正してJSTへ統一している（epg.pw +1時間、japanterebi +9時間、radiko 補正なし）。当初は無補正で統合していたため番組が二重・三重に重なっていた（詳細は `docs/feed-report.md` の「時刻オフセット問題」）
- 名寄せ前は287チャンネル・55,760件あったが、同一局の別名義（SD/HD/4K版、末尾の「1」、説明文付き、途切れ名）を統合し、番組の重複を排除した結果が上記（詳細は `docs/feed-report.md` の「チャンネル名寄せ」）
- 主フィード epg.pw＋補完 japanterebi。jp-iptv-epg merged は2026年8月で更新停止のため不採用（詳細は `docs/feed-report.md`）

## Android化の選択肢（短縮版）

この環境には Android SDK / Gradle が無かったため、ネイティブ骨格は作っていません。Webプロトタイプが本命です。

1. **PWAのまま使う（推奨・追加作業ゼロ）**: GitHub Pages 公開後、ホーム画面に追加すればアプリ風に使える。
2. **Capacitor で包む**: `app/` を Capacitor プロジェクトに入れれば Android アプリ（APK）化できる。WebView 前提なので表示・検索・キーワード機能はそのまま動く。LINE共有リンクもそのまま使える。
3. **Kotlin ネイティブで作り直す**: 通知（キーワード一致のプッシュ通知）を本格実装したくなったら検討。データ形式（channels.json / 日付別JSON）はそのまま流用できる設計にしてある。

## 残課題

- キーワード一致のプッシュ通知（現状はハイライト表示のみ。通知にはサーバー側 or ネイティブ化が必要）
- 日別JSONの軽量化（1日約2.5MB。チャンネル別分割 or gzip配信）
- ジャンル付与率の向上（現状は補完フィードと一致した番組のみ）
- スポーツ延長など当日編成変更への追従（Web番組表の限界。過度な期待はしない）
- 主フィード（epg.pw）が停止した場合の代替ソース開拓
