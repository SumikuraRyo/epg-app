#!/usr/bin/env python3
"""
XMLTVフィード -> アプリ用JSON 変換スクリプト（標準ライブラリのみ）

主フィード: epg.pw 日本版XMLTV（地デジ/BS/CS/有料を網羅、概要あり）
補完フィード: japanterebi-xmltv（J:COM出典。ジャンル情報を主フィードへ補完し、
              主フィードに無いチャンネルを追加する）
第3フィード: radiko 局別週間番組表XML（ラジオ専用。テレビ用フィードには
              ラジオ番組が含まれないため、ラジオは radiko から取得する。
              category=radio のまま番組JSONに含め、テレビの集計には含めない）

注意（実測で判明した仕様）:
- 時刻オフセットはフィードごとに異なり、いずれも "+0000" 表記が実態と違う
  （2026-11-28 に bangumi.org タレントページ・既知の番組アンカーで実測。
  詳細は docs/feed-report.md「時刻オフセット問題」）:
  - epg.pw: 実放送より1時間早い（UTC+8の壁時計時刻とみられる）→ +1時間補正
  - japanterebi: UTCの壁時計時刻 → +9時間補正
  - radiko: JSTの壁時計時刻で正確 → 補正なし
  補正は FEED_TIME_OFFSET_HOURS でフィード単位に適用する。かつて「両フィード
  ともJSTの壁時計時刻」と誤認して無補正で扱っていたため、統合データでは
  同一局に最大で3系統の番組表が重なっていた（補正前の同一チャンネル内
  重なり 7,902 件 → 補正後は激減することを検証済み）。
- japanterebi は title/desc が半角版・全角版で重複する番組があるため、
  最も長いものを採用して重複を除く。
- epg.pw には同一チャンネルの別名義が多数混在する（SD/HD/4K版、末尾の「1」、
  説明文付きの長い名前、4文字程度に途切れた名前）。正規チャンネルマスタ
  （CANONICAL）で名寄せし、(チャンネル, 開始時刻) で番組を重複排除する。
  途切れ名は名前だけでは判別できないものがあり、番組内容の重なりで
  実証したものは ID_OVERRIDES で個別に寄せる。
- japanterebi の一部チャンネル（WOWOWシネマ等）は全番組の時刻が +29 秒
  ずれている（例 21:30:29）。放送番組は分単位が実態のため、パース時に
  秒を切り捨てて分精度に揃える。これをしないと同一番組が重複排除の
  キー（秒を含む）で一致せず、二重に残ってしまう。
- ジャンル（category）は japanterebi 側にしか無い（epg.pw は 0%）。
  重複排除は「フィールドマージ」方式：title/desc は概要の長い方を採用
  しつつ、category は重複エントリのどれかにあれば必ず引き継ぐ。
  さらに色分け用に genre（大分類バケット）を付与する。出典の内訳は
  genre_source に記録する（feed=フィードのジャンル / title=同一タイトル
  からの推定 / channel=専門チャンネルの既定値 / ""=不明で genre=その他）。
- 出演者（cast）はフィードに構造化クレジットがほぼ無いため、desc 中の
  「出演：〜」「【出演】〜」「主演：〜」等の表記から抽出して付与する
  （extract_cast）。将来「好きなタレントの出演番組だけを並べる画面」を
  作る準備として、名前単位で照合しやすい形（区切りは「、」に統一し、
  （役名）等の注記は除去）に寄せている。詳細は feed-report.md 参照。

使い方:
  python3 convert.py [--out DIR] [--skip-download]
  通常はフィードをダウンロードしてから変換する。
  --skip-download の場合は cache/ 配下の既存XMLを使う。
"""
import argparse
import json
import os
import re
import sys
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
CACHE = os.path.join(ROOT, "cache")

FEEDS = [
    # (名前, URL, 優先度) 優先度が小さい方を主とする
    ("epgpw", "https://epg.pw/xmltv/epg_JP.xml", 0),
    ("japanterebi", "https://animenosekai.github.io/japanterebi-xmltv/guide.xml", 1),
]

# フィード別の時刻補正（時間）。いずれのフィードも "+0000" 表記だが実態は
# フィードごとに異なる（2026-11-28 実測。根拠は docs/feed-report.md
# 「時刻オフセット問題」参照）:
# - epgpw: 実放送より1時間早い（UTC+8の壁時計）。アンカー: Nスタ 14:49→15:49、
#   Going! 22:55→23:55、5時に夢中! 16:00→17:00 等、全チャンネルで一貫。
# - japanterebi: UTCの壁時計。アンカー: 愛車遍歴（BS日テレ土曜）12:00→21:00、
#   ５時に夢中！（TOKYO MX金曜）08:00→17:00。epg.pw補正後とのクロス照合でも
#   96/99チャンネルで +9h が支配的だった。
FEED_TIME_OFFSET_HOURS = {"epgpw": 1, "japanterebi": 9}


def normalize(name: str) -> str:
    """照合用に名前を正規化（全角半角・空白・大小を吸収）"""
    n = unicodedata.normalize("NFKC", name or "")
    n = re.sub(r"\s+", "", n)
    return n.lower()


# --- 正規チャンネルマスタ -------------------------------------------------
# (正規名, カテゴリ, エイリアス[表示名の表記ゆれ])
# エイリアスは normalize() した形で照合する。末尾 HD/4K の有無と、
# 説明文サフィックス（DESCRIPTORS）の有無は lookup() 側で吸収するので、
# ここには代表的な表記を挙げればよい。
CANONICAL = [
    # ---- 地デジ（関東） ----
    ("NHK総合", "terrestrial", ["NHK総合1", "NHK東京総合", "NHK東京・総合"]),
    ("NHK Eテレ", "terrestrial", ["NHKEテレ", "Eテレ", "NHK東京教育", "NHK東京・教育"]),
    ("日本テレビ", "terrestrial", ["日テレ", "日テレ1"]),
    ("テレビ朝日", "terrestrial", []),
    ("TBS", "terrestrial", ["TBS1"]),
    ("テレビ東京", "terrestrial", ["テレビ東京1", "テレ東"]),
    ("フジテレビ", "terrestrial", []),
    ("TOKYO MX", "terrestrial", ["Tokyo MX1", "TOKYO MX1"]),
    ("TOKYO MX2", "terrestrial", ["Tokyo MX2", "TOKYO MX2"]),
    ("tvk", "terrestrial", ["tvk1", "テレビ神奈川"]),
    ("テレ玉", "terrestrial", ["テレ玉1", "テレビ埼玉"]),
    ("チバテレ", "terrestrial", ["チバテレ1", "千葉テレビ"]),
    ("放送大学", "terrestrial", ["放送大学テレビ"]),
    # 他地域の地デジ（フィードに含まれるもの）
    ("TSS", "terrestrial", ["テレビ新広島"]),
    # ---- BS ----
    ("NHK BS", "bs", ["NHKBS1", "ＮＨＫＢＳ１"]),
    ("NHK BSプレミアム", "bs", ["NHKBSプレミアム"]),
    ("NHK BS4K", "bs", []),
    ("BS日テレ", "bs", ["BS日テレ 4K"]),
    ("BS朝日", "bs", ["BS朝日1", "BS朝日 4K"]),
    ("BS-TBS", "bs", ["ＢＳ－ＴＢＳ", "BS-TBS 4K"]),
    ("BSテレ東", "bs", ["ＢＳテレ東", "BSテレ東 4K"]),
    ("BSフジ", "bs", ["BSフジ・181", "BSフジ 4K"]),
    ("BS11", "bs", ["BS11 イレブン", "BS11イ"]),
    ("BS12 トゥエルビ", "bs", ["BS12トゥエルビ", "BS12ト"]),
    # epg.pw の「スターチャ」(365933) は番組内容が BS10 本体と一致することを
    # 実測で確認したため BS10 に寄せる（本物のスターチャンネルは BS10スターチャンネル側）
    ("BS10", "bs", ["ＢＳ１０", "スターチャ"]),
    ("BS10スターチャンネル", "bs", ["ＢＳ１０ス"]),
    ("BS10プレミアム", "bs", ["ＢＳ１０プレミアム"]),
    # BS松竹東急は2025年に J:COM BS へ改称。旧名義も同じチャンネルとして寄せる
    ("J:COM BS", "bs", ["BS松竹東急", "ＢＳ松竹東急"]),
    ("BSよしもと", "bs", ["ＢＳよしもと"]),
    ("WOWOWプライム", "bs", ["WOWOWプ"]),
    ("WOWOWライブ", "bs", []),
    ("WOWOWシネマ", "bs", []),
    ("WOWOWプラス", "bs", []),
    ("BSアニマックス", "bs", []),
    # ---- CS ----
    ("J SPORTS 1", "cs", ["J SPORTS 1 HD", "SPORTS 1"]),
    ("J SPORTS 2", "cs", ["J SPORTS 2 HD", "SPORTS 2"]),
    ("J SPORTS 3", "cs", ["J SPORTS 3 HD", "SPORTS 3"]),
    ("J SPORTS 4", "cs", ["J SPORTS 4 HD", "SPORTS 4"]),
    ("日テレジータス", "cs", ["日テレジータス HD", "日テレジ"]),
    ("日テレNEWS24", "cs", ["日テレNEWS24 HD", "日テレN"]),
    ("日テレプラス", "cs", ["日テレプ"]),
    ("TBSチャンネル1", "cs", []),
    ("TBSチャンネル2", "cs", []),
    ("TBS NEWS", "cs", ["ＴＢＳ ＮＥＷＳ"]),
    ("テレ朝チャンネル1", "cs", ["テレ朝チャンネル１"]),
    ("テレ朝チャンネル2", "cs", ["テレ朝チャンネル２"]),
    ("フジテレビONE", "cs", ["フジテレビＯＮＥ"]),
    ("フジテレビTWO", "cs", ["フジテレビＴＷＯ"]),
    ("フジテレビNEXT", "cs", ["フジテレビＮＥＸＴ"]),
    ("スカイA", "cs", []),
    ("GAORA SPORTS", "cs", ["GAORA SPORTS HD", "GAOR"]),
    ("ゴルフネットワーク", "cs", ["ゴルフネ"]),
    ("スポーツライブ+", "cs", ["スポーツライブ＋", "スポーツ"]),
    ("スポーツライブ+2", "cs", ["スポーツライブ＋ ２"]),
    ("FIGHTING TV サムライ", "cs", []),
    ("MONDO TV", "cs", ["MONDOTV HD", "MOND"]),
    ("スペースシャワーTV", "cs", ["音楽・ライブ！　スペースシャワーＴＶ", "音楽・ライブ！ スペースシャワーTV HD", "音楽・ラ"]),
    ("スペースシャワーTVプラス", "cs", ["100％ヒッツ！スペースシャワーTV プラス", "100%"]),
    ("MUSIC ON! TV（エムオン!）", "cs", ["MUSI"]),
    ("MTV", "cs", ["MTV HD"]),
    ("ミュージック・エア", "cs", ["ミュージ"]),
    ("ミュージック・グラフィティTV", "cs", ["ミュージック・グラフィティＴＶ"]),
    ("ミュージック・ジャパンTV", "cs", []),
    ("歌謡ポップスチャンネル", "cs", ["歌謡ポッ"]),
    ("映画・チャンネルNECO", "cs", ["映画・チャンネルNECO-HD", "映画・チ", "映画･チャンネルNECO"]),
    ("日本映画専門チャンネル", "cs", ["日本映画専門ch"]),
    ("日本映画+時代劇 4K", "cs", ["日本映画＋時代劇 4K"]),
    ("時代劇専門チャンネル", "cs", ["時代劇専"]),
    ("衛星劇場", "cs", ["衛星劇場HD"]),
    ("東映チャンネル", "cs", ["東映チャ"]),
    ("ザ・シネマ", "cs", ["ザ･シネマ"]),
    ("ムービープラス", "cs", ["ムービー"]),
    ("V☆パラダイス", "cs", ["Ｖ☆パラダイス"]),
    # フィード側では「スーパー」の番組内容が V☆パラダイスと同一になる不整合を
    # 実測で確認済み。チャンネル自体は実在するため名前ベースで寄せる（レポート参照）
    ("スーパー!ドラマTV", "cs", ["スーパー！ドラマＴＶ", "スーパー"]),
    ("アクションチャンネル", "cs", ["AXN", "AXN HD　海外ドラマ", "アクショ"]),
    ("AXNミステリー", "cs", ["AXNミステリー HD"]),
    ("ミステリーチャンネル", "cs", []),
    ("FOX", "cs", ["FOX HD"]),
    ("Dlife", "cs", []),
    ("ディズニー・チャンネル", "cs", ["ディズニー･チャンネル", "ディズニ", "ディズニーch"]),
    ("ディズニージュニア", "cs", []),
    ("カートゥーンネットワーク", "cs", ["カートゥーン ネットワーク", "カートゥ"]),
    ("キッズステーション", "cs", ["キッズス"]),
    ("アニマックス", "cs", ["アニマックスＨＤ"]),
    ("アニメシアターX（AT-X）", "cs", ["アニメシアターX(AT-X)", "アニメシ"]),
    ("アニマルプラネット", "cs", ["アニマル"]),
    ("ディスカバリーチャンネル", "cs", ["ディスカ"]),
    ("ナショナル ジオグラフィック", "cs", ["ナショナ"]),
    ("ヒストリーチャンネル", "cs", ["ヒストリ"]),
    ("チャンネル銀河", "cs", ["チャンネ"]),
    ("ホームドラマチャンネル", "cs", ["ホームド"]),
    ("ファミリー劇場", "cs", ["ファミリ"]),
    ("エンタメ～テレ", "cs", ["エンタメ～テレ☆シネドラバラエティ", "エンタメ～テレＨＤ☆", "エンタメ"]),
    ("ダンスチャンネル", "cs", ["ダンスチャンネル by エンタメ～テレ"]),
    ("LaLa TV", "cs", ["女性チャンネル♪LaLa TV", "LaLaTV"]),
    ("KNTV", "cs", ["ＫＮＴＶ"]),
    ("KBS WORLD", "cs", ["KBS WORLD HD", "KBS World　韓流専門チャンネル", "KBS"]),
    ("Mnet", "cs", ["Mnet HD", "Ｍｎｅｔ"]),
    ("アジアドラマチックTV（アジドラ）", "cs", ["アジアドラマチックTV(アジドラ)"]),
    ("中国テレビ★大富チャンネル", "cs", []),
    ("フェニックステレビ（鳳凰衛視）", "cs", ["フェニックステレビ(鳳凰衛視)"]),
    ("TV5MONDE", "cs", ["ＴＶ５ＭＯＮＤＥ"]),
    ("BBCニュース", "cs", ["ＢＢＣニュース", "BBCニ"]),
    ("CNNj", "cs", ["CNNｊ"]),
    ("CNN U.S.", "cs", []),
    ("日経CNBC", "cs", []),
    ("NHKワールド JAPAN", "cs", ["NHK World-Japan", "NHKワールドJAPAN"]),
    ("NHK World Premium", "cs", []),
    ("囲碁・将棋チャンネル", "cs", ["囲碁･将"]),
    ("釣りビジョン", "cs", ["釣りビジョンHD", "BS釣りビジョン"]),
    ("グリーンチャンネル", "cs", ["グリーンチャンネルHD"]),
    ("グリーンチャンネル2", "cs", ["グリーンチャンネル２", "グリーンチャンネル2HD"]),
    ("レジャーチャンネル", "cs", []),
    ("SPEEDチャンネル", "cs", []),
    ("SPEEDチャンネル 690", "cs", ["ＳＰＥＥＤチャンネル（競輪ライブ）　６９０"]),
    ("SPEEDチャンネル 691", "cs", ["ＳＰＥＥＤチャンネル（競輪ライブ）　６９１"]),
    ("SPEEDチャンネル 692", "cs", ["ＳＰＥＥＤチャンネル（競輪ライブ）　６９２"]),
    ("SPEEDチャンネル 693", "cs", ["ＳＰＥＥＤチャンネル（競輪ライブ）　６９３"]),
    ("SPEEDチャンネル 694", "cs", ["ＳＰＥＥＤチャンネル（競輪ライブ）　６９４"]),
    ("スピードプラスワン 695", "cs", ["スピードプラスワン６９５"]),
    ("JLC 680", "cs", ["ＪＬＣ６８０"]),
    ("JLC 681", "cs", ["ＪＬＣ６８１"]),
    ("JLC 682", "cs", ["ＪＬＣ６８２"]),
    ("JLC 683", "cs", ["ＪＬＣ６８３"]),
    ("JLC 684", "cs", ["ＪＬＣ６８４"]),
    ("地方競馬ナイン 701", "cs", ["地方競馬ナイン　７０１"]),
    ("地方競馬ナイン 702", "cs", ["地方競馬ナイン　７０２"]),
    ("地方競馬ナイン 703", "cs", ["地方競馬ナイン　７０３"]),
    ("南関東地方競馬チャンネル", "cs", []),
    ("スカチャン1", "cs", []),
    ("スカチャン5", "cs", []),
    ("スカチャン6", "cs", []),
    ("スカチャン7", "cs", []),
    ("スカチャン12", "cs", []),
    ("タカラヅカ・スカイ・ステージ", "cs", ["TAKARAZUKA SKY STAGE", "TAKA"]),
    ("旅チャンネル", "cs", []),
    ("寄席チャンネル", "cs", []),
    ("鉄道チャンネル", "cs", []),
    ("SORA―お天気チャンネル―", "cs", ["ＳＯＲＡ―お天気チャンネル―"]),
    ("ショップチャンネル", "cs", ["ショップチ"]),
    ("ショップチャンネル プラス", "cs", []),
    ("QVC", "cs", ["ＱＶＣ（キューヴィーシー）", "4K QVC", "4Ｋ QVC"]),
    ("ジュエリー☆GSTV", "cs", ["ジュエリー☆ＧＳＴＶ"]),
    ("セレクトショッピング", "cs", []),
    ("ご案内チャンネル", "cs", []),
    ("J:COMチャンネル東京", "cs", []),
    ("J:COMプレミアチャンネル", "cs", []),
    ("J:テレ", "cs", []),
    ("オンデマンドチャンネル290", "cs", []),
    ("オンデマンドチャンネル440", "cs", []),
    ("スカパー!プロモ599", "cs", ["スカパー！プロモ599"]),
    ("パチンコ★パチスロTV!", "cs", ["パチンコ★パチスロＴＶ！"]),
    ("パチ・スロ サイトセブンTV", "cs", ["パチ・スロ　サイトセブンＴＶ"]),
    ("アイドル専門チャンネルPigoo", "cs", ["アイドル専門チャンネルＰｉｇｏｏ"]),
    ("エンタ!959", "cs", ["エンタ！９５９"]),
    ("エキサイティング・グランプリ", "cs", []),
    ("刺激ストロングチャンネル", "cs", []),
    ("ベターライフチャンネル", "cs", []),
    ("バニラスカイチャンネル", "cs", []),
    ("フラミンゴ", "cs", []),
    ("Splash", "cs", []),
    ("Zaptv", "cs", []),
    ("VENUS", "cs", ["ＶＥＮＵＳ"]),
    ("チェリーボム", "cs", []),
    ("レインボーチャンネル", "cs", []),
    ("プレイボーイチャンネル", "cs", ["プレイボーイ チャンネル"]),
    ("パラダイステレビ", "cs", []),
    ("ミッドナイト・ブルー", "cs", []),
    ("レッドチェリー", "cs", []),
    ("ダイナマイトTV", "cs", []),
    ("AV王", "cs", []),
    ("kmpチャンネル", "cs", ["ｋｍｐチャンネル"]),
    ("satonoka 4K", "cs", []),
    # ---- ラジオ（テレビ番組表からは分離する） ----
    ("TBSラジオ", "radio", []),
    ("文化放送", "radio", []),
    ("ニッポン放送", "radio", []),
    ("ラジオNIKKEI", "radio", ["ラジオNIKKE"]),
    ("ラジオNIKKEI第2", "radio", []),
    ("ラジオ日本", "radio", []),
    ("J-WAVE", "radio", []),
    ("interfm", "radio", []),
    ("bayfm", "radio", ["bayfm78"]),
    ("NACK5", "radio", []),
    ("FMヨコハマ", "radio", ["ＦＭヨコハマ"]),
    ("IBS茨城放送", "radio", ["IBS茨城放送"]),
    # 旧「FM（局名不明）」は TOKYO FM と同定した（根拠は feed-report.md の
    # radiko 統合の節を参照）。epg.pw の表示名「FM」はこの局に寄せる。
    ("TOKYO FM", "radio", ["FM"]),
]

# 説明文サフィックス（正規名の後ろに付く編成説明）。照合時に切り落として再照合する
DESCRIPTORS = [
    "最新ドラマ・音楽・映画", "名作ドラマ・スポーツ・アニメ",
    "映画・ドラマ・スポーツ・音楽", "海外アニメ国内アニメ",
    "テレビアニメ・劇場版・ova", "韓流・時代劇・国内ドラマ",
    "歴史ドラマ・サスペンス・日本のうた", "日本・世界の歴史&エンタメ",
    "ドラマ・アニメ・音楽ライブ", "スポーツ・バラエティ",
    "ライブ・プレミアム", "ドラマ・アニメ", "#海外ドラマ☆エンタメ",
    "韓流専門チャンネル", "海外ドラマ",
]

# 名前だけでは判別できないチャンネルへの個別指定（番組内容の重なりで実証済み）
ID_OVERRIDES = {
    ("epgpw", "365918"): "TOKYO MX",      # 表示名「TOKYO」。番組が MX1 と一致
    ("epgpw", "365919"): "TOKYO MX2",     # 表示名「TOKYO」。番組が MX2 と一致
    ("epgpw", "365965"): "TBSチャンネル1",  # 表示名「TBSチ」。番組一致率89%
    ("epgpw", "365966"): "TBSチャンネル2",  # 表示名「TBSチ」。番組一致率87%
    ("epgpw", "365967"): "テレ朝チャンネル1",  # 表示名「テレ朝チ」。番組一致率99%
    ("epgpw", "365968"): "テレ朝チャンネル2",  # 表示名「テレ朝チ」。番組一致率100%
    ("epgpw", "365972"): "フジテレビONE",   # 表示名「フジテレ」。番組一致率100%
    ("epgpw", "365973"): "フジテレビTWO",   # 表示名「フジテレ」。番組一致率100%
    ("epgpw", "365974"): "フジテレビNEXT",  # 表示名「フジテレ」。番組一致率100%
    ("epgpw", "365997"): "TBS NEWS",      # 表示名「TBS」。番組が TBS NEWS と完全一致
    ("epgpw", "365933"): "BS10",          # 表示名「スターチャ」。番組が BS10 と一致
    ("epgpw", "369865"): "AXNミステリー",   # 表示名「ミステリ」。番組一致率32%（次点4%）
    ("epgpw", "366008"): "ラジオNIKKEI第2",  # 表示名「ラジオNIKKE」。366007（第1）と
                                             # 同名のためIDで振り分ける。番組が
                                             # radiko RN2 と 54/54 完全一致で実証

}

# 並び順（地デジ=関東の標準順、BS=放送順の通例、
# CS=スポーツ専門局を先頭にまとめ、それ以外は名称順、ラジオ=名称順）
TERRESTRIAL_ORDER = ["NHK総合", "NHK Eテレ", "日本テレビ", "テレビ朝日", "TBS",
                     "テレビ東京", "フジテレビ", "TOKYO MX", "TOKYO MX2", "tvk",
                     "テレ玉", "チバテレ", "放送大学"]
BS_ORDER = ["NHK BS", "NHK BSプレミアム", "NHK BS4K", "BS日テレ", "BS朝日",
            "BS-TBS", "BSテレ東", "BSフジ", "BS11", "BS12 トゥエルビ", "BS10",
            "BS10スターチャンネル", "BS10プレミアム", "J:COM BS", "BSよしもと",
            "WOWOWプライム", "WOWOWライブ", "WOWOWシネマ", "WOWOWプラス",
            "BSアニマックス"]

# CSのスポーツ専門局（この順で先頭にまとめる）。実データの正規名で定義する。
# 競輪・競艇系（SPEEDチャンネル、JLC等）は含めない。レジャーチャンネルは含める。
CS_SPORTS_ORDER = [
    "J SPORTS 1", "J SPORTS 2", "J SPORTS 3", "J SPORTS 4",
    "GAORA SPORTS", "スカイA", "日テレジータス", "ゴルフネットワーク",
    "スポーツライブ+", "スポーツライブ+2",
    "FIGHTING TV サムライ",
    "グリーンチャンネル", "グリーンチャンネル2",
    "レジャーチャンネル",
]
# 名称に含めばスポーツ専門局とみなすパターン（CS_SPORTS_ORDER に無い局は
# スポーツ群の末尾に回す。将来フィードに同系局が増えても効くように）
CS_SPORTS_PATTERNS = ["スポーツライブ"]


def cs_sports_rank(name: str):
    """CSスポーツ専門局なら先頭群での順位、そうでなければ None を返す"""
    if name in CS_SPORTS_ORDER:
        return CS_SPORTS_ORDER.index(name)
    if any(p in name for p in CS_SPORTS_PATTERNS):
        return len(CS_SPORTS_ORDER)
    return None

CANON_BY_NAME = {}
ALIAS_TO_CANON = {}
for _name, _cat, _aliases in CANONICAL:
    CANON_BY_NAME[_name] = {"id": normalize(_name), "name": _name, "category": _cat}
    for _a in [_name] + _aliases:
        ALIAS_TO_CANON[normalize(_a)] = _name


def _strip_hd4k(k: str) -> str:
    while True:
        if k.endswith("hd"):
            k = k[:-2]
        elif k.endswith("4k"):
            k = k[:-2]
        elif k.endswith("☆"):
            k = k[:-1]
        else:
            return k


def lookup_canonical(disp_name: str):
    """表示名 -> 正規チャンネル名（見つからなければ None）"""
    k = normalize(disp_name)
    cands = [k, _strip_hd4k(k)]
    for d in DESCRIPTORS:
        nd = normalize(d)
        if nd in k:
            head = k.split(nd)[0]
            cands += [head, _strip_hd4k(head)]
    for c in cands:
        if c in ALIAS_TO_CANON:
            return ALIAS_TO_CANON[c]
    return None


# --- 分類フォールバック（マスタに無いチャンネル用） -------------------------
TERRESTRIAL_EXACT = {
    "NHK総合", "NHKEテレ", "Eテレ", "日テレ", "日本テレビ", "テレビ朝日", "TBS",
    "テレビ東京", "テレ東", "フジテレビ", "TOKYOMX", "tvk", "テレビ神奈川",
    "テレ玉", "チバテレ", "千葉テレビ", "放送大学",
}
RADIO_KEYWORDS = ["ラジオ", "RADIO", "Radio"]


def classify(name: str) -> str:
    n = unicodedata.normalize("NFKC", name or "")
    n_clean = re.sub(r"\s+", "", n)
    if any(k in n for k in RADIO_KEYWORDS) and "テレビ" not in n:
        return "radio"
    if n_clean in {unicodedata.normalize("NFKC", x).replace(" ", "") for x in TERRESTRIAL_EXACT}:
        return "terrestrial"
    if any(k in n_clean for k in ["BS", "WOWOW", "スターチャンネル"]):
        return "bs"
    return "cs"


def clean_display(name: str) -> str:
    """フォールバック用の表示名整形（末尾の HD/4K 表記を落とす）"""
    n = unicodedata.normalize("NFKC", name or "").strip()
    n = re.sub(r"[\s　]*(HD|4K)$", "", n)
    return n


def parse_xmltv_time(s: str):
    """XMLTV時刻文字列 -> naive datetime（秒は切り捨てる）

    ここではフィード表記の数値をそのまま取り出すだけ。JSTへの換算は
    フィードごとに実態が違うため、呼び出し側で FEED_TIME_OFFSET_HOURS
    による補正を行う（parse_xmltv_time 自体は補正しない）。

    秒は切り捨てて分精度に揃える。japanterebi の一部チャンネルは全番組が
    +29 秒ずれており、秒を含むと同一番組が重複排除で一致しないため。
    """
    if not s or len(s) < 14:
        return None
    try:
        dt = datetime.strptime(s[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    if dt.year < 2025 or dt.year > 2030:  # 異常値（1970年等）を除外
        return None
    return dt.replace(second=0, microsecond=0)


def longest_text(elem, tag):
    best = ""
    for child in elem.findall(tag):
        t = (child.text or "").strip()
        if len(t) > len(best):
            best = t
    return best


def parse_feed(path):
    """XMLTVをパースして (channels, programmes) を返す"""
    channels = {}
    programmes = []
    for _ev, el in ET.iterparse(path, events=("end",)):
        if el.tag == "channel":
            cid = el.get("id")
            names = [(d.text or "").strip() for d in el.findall("display-name")]
            names = [n for n in names if n]
            if cid and names:
                channels[cid] = max(names, key=len)  # 最も長い表示名を採用
            el.clear()
        elif el.tag == "programme":
            cid = el.get("channel")
            start = parse_xmltv_time(el.get("start", ""))
            stop = parse_xmltv_time(el.get("stop", ""))
            title = longest_text(el, "title")
            if cid and start and title:
                programmes.append({
                    "channel_id": cid,
                    "start": start,
                    "stop": stop,
                    "title": title,
                    "desc": longest_text(el, "desc"),
                    "category": longest_text(el, "category"),
                })
            el.clear()
    return channels, programmes


def download(url, dest):
    req = urllib.request.Request(url, headers={"User-Agent": "epg-app-prototype/0.1 (personal use)"})
    with urllib.request.urlopen(req, timeout=300) as r, open(dest, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    return os.path.getsize(dest)


# --- radiko（ラジオ第3フィード） -------------------------------------------
# 局別週間番組表XML: https://radiko.jp/v3/program/station/weekly/<局ID>.xml
# 公式APIではないが公開されている。時刻（ft/to）はJSTの壁時計時刻。
# (radiko局ID, 正規チャンネル名) — 関東の主な局。
# ラジオNIKKEIは第1（RN1）と第2（RN2）で別編成のため別チャンネルにする。
RADIKO_URL = "https://radiko.jp/v3/program/station/weekly/{}.xml"
RADIKO_STATIONS = [
    ("TBS", "TBSラジオ"),
    ("QRR", "文化放送"),
    ("LFR", "ニッポン放送"),
    ("JORF", "ラジオ日本"),
    ("RN1", "ラジオNIKKEI"),
    ("RN2", "ラジオNIKKEI第2"),
    ("INT", "interfm"),
    ("FMT", "TOKYO FM"),
    ("FMJ", "J-WAVE"),
    ("YFM", "FMヨコハマ"),
    ("BAYFM78", "bayfm"),
    ("NACK5", "NACK5"),
    ("IBS", "IBS茨城放送"),
]


def clean_radiko_text(s):
    """radiko の desc/info に含まれる <br> 等のHTMLタグを取り除く"""
    s = s or ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    return s.strip()


def parse_radiko(path):
    """radiko週間番組表XML -> 番組レコードのリスト（生データ）

    概要は desc と info の長い方を採用し、出演者（pfm）があれば末尾に付ける。
    ジャンルは genre/program/name を category として取り込む。
    """
    records = []
    for _ev, el in ET.iterparse(path, events=("end",)):
        if el.tag == "prog":
            start = parse_xmltv_time(el.get("ft", ""))
            stop = parse_xmltv_time(el.get("to", ""))
            title = (el.findtext("title") or "").strip()
            if start and title:
                desc = clean_radiko_text(el.findtext("desc"))
                info = clean_radiko_text(el.findtext("info"))
                body = info if len(info) > len(desc) else desc
                pfm = (el.findtext("pfm") or "").strip()
                if pfm:
                    body = (body + "\n" if body else "") + f"出演：{pfm}"
                genre_el = el.find("genre/program/name")
                category = (genre_el.text or "").strip() if genre_el is not None else ""
                records.append({
                    "start": start, "stop": stop, "title": title,
                    "desc": body, "category": category,
                })
            el.clear()
    return records


def prog_score(rec):
    """フィールドマージで土台にする番組の優先度（概要が長い > タイトルが長い）"""
    return (len(rec.get("desc") or ""), len(rec.get("title") or ""))


def merge_programme(cur, rec):
    """同一番組の重複エントリをフィールド単位でマージする。

    title/desc/stop は概要の長い方（prog_score の勝者）を土台にし、
    category はどちらかにあれば必ず引き継ぐ。desc は土台に無い場合に
    もう一方から補完する（土台選択時点で長い方が土台になるため通常は
    発生しないが、欠けた場合の保険）。
    """
    if prog_score(rec) > prog_score(cur):
        cur, rec = rec, cur  # 以降 cur=土台, rec=もう一方
    if not cur.get("category") and rec.get("category"):
        cur["category"] = rec["category"]
    if not cur.get("desc") and rec.get("desc"):
        cur["desc"] = rec["desc"]
    if not cur.get("stop") and rec.get("stop"):
        cur["stop"] = rec["stop"]
    return cur


# --- 出演者（cast）抽出 ------------------------------------------------------
# フィードのXMLに構造化された出演者クレジット（<actor>等）はほぼ無いため、
# desc 中の「出演：〜」「【出演】〜」等の表記から抽出する。抽出は保守的に：
# ラベルに続く範囲だけを対象にし、文（。や改行、次のフィールドの「：」等）
# で必ず切る。対象ラベルは実データの desc をサンプリングして決めた
# （頻出順：出演： 約3,700件、ゲスト： 約440件、出演者： 約190件、
# 【出演】約80件、声の出演／【声】／声： 合計約130件、主演： 約20件。
# キャスト： は実データでは 0 件だったが形式として対応する）。
# 解説：／実況／ナレーター等は「出演者」とは別枠の役割なので対象にしない。
#
# 将来「好きなタレントの出演番組だけを並べる画面」を作る前提で、cast は
# タレント名単位で照合しやすい形に寄せる：
# - 区切りは「、」に統一する（元の 、／・全角空白・／・＆ 等はすべて分解）
# - （役名）や [現・〜] のような注記、末尾の (所属グループ) 注記は除去する
#   （ただし (G)I-DLE のように先頭が "(" のグループ名はそのまま残す）
# - 「〜役」だけのトークン（役名）や、ラベル語・「ほか」「他」等の
#   付随トークンは落とす
# - 肩書きが名前と一体になった表記（例「プロアドベンチャーレーサー…田中陽希」
#   の肩書き部分）は分離しきれない場合があり、そのまま残ることがある
CAST_LABELS = r"(?:出演者|声の出演|出演|主演|キャスト|ゲスト|声)"
CAST_RE = re.compile(
    r"【" + CAST_LABELS + r"】[：:]?\s*([^\n。！？＜【※■▼▽：:]*)"
    r"|(?<![ぁ-んァ-ヶ一-龥A-Za-z0-9])" + CAST_LABELS +
    r"[：:]\s*([^\n。！？＜【※■▼▽：:]*)"
)
# 名前として扱わないトークン（フィールド名・役割語・付随語）
CAST_STOP_TOKENS = {
    "出演", "出演者", "主演", "キャスト", "声", "ゲスト", "原作", "監督",
    "脚本", "演出", "構成", "音楽", "制作", "製作", "ナレーション",
    "ナレーター", "語り", "朗読", "解説", "実況", "司会", "ほか", "他",
    "など", "出演者ほか",
}
# 文の断片とみなしてトークンごと落とす目印
CAST_BAD_SUBSTR = ["http", "番組", "放送", "お届け", "コーナー", "サイト",
                   "メッセージ", "募集", "紹介", "登場", "っていう"]
CAST_VERB_END = re.compile(r"(です|ます|でした|します|する|した|される|ている|てくる|ない)$")
# 年・話数・分数だけのトークン（名前の後ろに付いたメタ情報）
CAST_META_TOKEN = re.compile(r"^(\d{4}年|\d+分|全?\d+話)")


def _strip_segment_notes(seg: str) -> str:
    """セグメント内の注記を、名前を割る前に取り除く。

    - [現・〜] のような角括弧注記は丸ごと除去
    - 括弧注記は、中身に空白か日本語を含むものだけ除去する
      （（役名）、(MONSTA X) は除去、(G)I-DLE の "(G)" は名前の一部として残す）
    """
    seg = re.sub(r"\[[^\]]*\]", "", seg)

    def _paren(m):
        inner = m.group(1)
        if re.search(r"[\s　ぁ-んァ-ヶ一-龥]", inner):
            return ""
        return m.group(0)

    return re.sub(r"[（(]([^）()]*)[）)]", _paren, seg)


def _clean_cast_token(tok: str) -> str:
    tok = tok.strip(" 　・")
    tok = re.sub(r"（[^）)]*[）)]", "", tok)       # 残った（役名）等の注記
    if not tok.startswith("("):
        tok = re.sub(r"\([^()]*\)$", "", tok)      # 末尾の (所属) 注記
    return tok.strip(" 　・")


def extract_cast(desc: str) -> str:
    """desc から出演者名の並びを抽出し、「、」区切りの文字列で返す。

    抽出できなければ空文字列。1番組あたり最大30名・120字で打ち切る。
    """
    if not desc:
        return ""
    names = []
    seen = set()
    for m in CAST_RE.finditer(desc):
        seg = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        if not seg or len(seg) > 120:
            continue  # 長すぎる範囲は文の可能性が高いので丸ごと捨てる
        seg = _strip_segment_notes(seg)
        for raw in re.split(r"[、,，/／\s　＆&…]+", seg):
            tok = _clean_cast_token(raw)
            if not tok or len(tok) > 20:
                continue
            if tok in CAST_STOP_TOKENS or tok.endswith("役"):
                continue  # ラベル語・付随語・役名トークン
            if CAST_META_TOKEN.match(tok):
                continue  # 年・話数・分数のメタ情報
            if any(q in tok for q in "「」『』") or tok.startswith(("あの", "この", "その")):
                continue  # 引用文・指示語で始まる文の断片
            if any(b in tok for b in CAST_BAD_SUBSTR) or CAST_VERB_END.search(tok):
                continue  # 文の断片
            if tok not in seen:
                seen.add(tok)
                names.append(tok)
    return "、".join(names[:30])[:120]


# --- ジャンル（色分け用バケット） -------------------------------------------
# フィードの category 表記ゆれを大分類バケットへ寄せる。上から順に照合する。
GENRE_BUCKETS = ["ニュース／報道", "スポーツ", "ドラマ", "映画", "アニメ／特撮",
                 "バラエティ", "音楽", "ドキュメンタリー／教養", "情報／ワイドショー",
                 "趣味／教育", "劇場／公演", "ショッピング", "その他"]
GENRE_RULES = [
    (["ニュース", "報道"], "ニュース／報道"),
    (["スポーツ"], "スポーツ"),
    (["映画"], "映画"),
    (["アニメ", "特撮", "キッズ"], "アニメ／特撮"),
    (["ドラマ"], "ドラマ"),
    (["バラエティ"], "バラエティ"),
    (["音楽"], "音楽"),
    (["趣味", "教育"], "趣味／教育"),
    (["ドキュメンタリー", "教養"], "ドキュメンタリー／教養"),
    (["情報", "ワイドショー"], "情報／ワイドショー"),
    (["劇場", "公演", "舞台"], "劇場／公演"),
    (["ショッピング", "通販"], "ショッピング"),
]


def genre_bucket(category: str) -> str:
    """フィードの category 文字列 -> 大分類バケット（照合できなければ その他）"""
    c = unicodedata.normalize("NFKC", category or "")
    for keys, bucket in GENRE_RULES:
        if any(k in c for k in keys):
            return bucket
    return "その他"


def main_title_key(title: str) -> str:
    """タイトルから主タイトル部分だけを取り出して照合用キーにする。

    アプリ側の mainTitle と同じ考え方：[字] 等の角括弧記号と【 】を落とし、
    空白・記号以降のサブタイトルを切る。シリーズ番組の同一判定に使う。
    """
    s = re.sub(r"\[[^\]]*\]", "", title or "")
    s = re.sub(r"【[^】]*】", "", s).strip()
    head = re.split(r"[\s　▽▼◆●]", s)[0]
    if len(head) < 2:
        head = s
    return normalize(head)


# 専門チャンネルの既定ジャンル（正規チャンネル名 -> バケット）。
# 編成が単一ジャンルとみなせる局だけに限定する。総合編成の局（NHK総合、
# WOWOWプライム等）や混成の強い局（ファミリー劇場、LaLa TV 等）は入れない。
CHANNEL_GENRE_DEFAULTS = {}
for _b, _names in {
    "ニュース／報道": ["日テレNEWS24", "TBS NEWS", "日経CNBC", "BBCニュース",
                       "CNNj", "CNN U.S.", "NHKワールド JAPAN", "NHK World Premium"],
    "スポーツ": ["J SPORTS 1", "J SPORTS 2", "J SPORTS 3", "J SPORTS 4",
                 "GAORA SPORTS", "スカイA", "日テレジータス", "ゴルフネットワーク",
                 "スポーツライブ+", "スポーツライブ+2", "FIGHTING TV サムライ",
                 "釣りビジョン", "グリーンチャンネル", "グリーンチャンネル2",
                 "レジャーチャンネル", "SPEEDチャンネル", "SPEEDチャンネル 690",
                 "SPEEDチャンネル 691", "SPEEDチャンネル 692", "SPEEDチャンネル 693",
                 "SPEEDチャンネル 694", "スピードプラスワン 695", "JLC 680",
                 "JLC 681", "JLC 682", "JLC 683", "JLC 684",
                 "地方競馬ナイン 701", "地方競馬ナイン 702", "地方競馬ナイン 703",
                 "南関東地方競馬チャンネル"],
    "映画": ["映画・チャンネルNECO", "日本映画専門チャンネル", "日本映画+時代劇 4K",
             "衛星劇場", "東映チャンネル", "ザ・シネマ", "ムービープラス", "WOWOWシネマ"],
    "ドラマ": ["時代劇専門チャンネル", "ホームドラマチャンネル", "アクションチャンネル",
               "AXNミステリー", "ミステリーチャンネル", "スーパー!ドラマTV",
               "FOX", "Dlife"],
    "アニメ／特撮": ["アニマックス", "BSアニマックス", "アニメシアターX（AT-X）",
                      "カートゥーンネットワーク", "キッズステーション",
                      "ディズニー・チャンネル", "ディズニージュニア"],
    "音楽": ["スペースシャワーTV", "スペースシャワーTVプラス", "MUSIC ON! TV（エムオン!）",
             "MTV", "ミュージック・エア", "ミュージック・グラフィティTV",
             "ミュージック・ジャパンTV", "歌謡ポップスチャンネル"],
    "ドキュメンタリー／教養": ["アニマルプラネット", "ディスカバリーチャンネル",
                               "ナショナル ジオグラフィック", "ヒストリーチャンネル",
                               "旅チャンネル", "鉄道チャンネル"],
    "趣味／教育": ["囲碁・将棋チャンネル", "放送大学"],
    "情報／ワイドショー": ["SORA―お天気チャンネル―"],
    "劇場／公演": ["タカラヅカ・スカイ・ステージ"],
    "ショッピング": ["ショップチャンネル", "ショップチャンネル プラス", "QVC",
                     "ジュエリー☆GSTV", "セレクトショッピング", "ベターライフチャンネル"],
}.items():
    for _n in _names:
        CHANNEL_GENRE_DEFAULTS[_n] = _b


def assign_genres(records, channel_name_by_id):
    """TV番組レコード群に genre / genre_source を付与する。

    優先順位: フィードの category（feed）> 同一チャンネルの同一主タイトル
    実績（title）> 全チャンネル共通の主タイトル実績（title、2件以上で
    全件一致した場合のみ）> 専門チャンネルの既定値（channel）。
    どれにも当たらなければ genre=その他 / genre_source=""。
    """
    for r in records:
        if r.get("category"):
            r["genre"] = genre_bucket(r["category"])
            r["genre_source"] = "feed"
    # 主タイトル辞書（フィード実績のみから作る）
    ch_votes = defaultdict(set)
    gl_votes = defaultdict(Counter)
    for r in records:
        if r.get("genre_source") == "feed":
            k = main_title_key(r["title"])
            if k:
                ch_votes[(r["channel"], k)].add(r["genre"])
                gl_votes[k][r["genre"]] += 1
    ch_dict = {k: next(iter(v)) for k, v in ch_votes.items() if len(v) == 1}
    gl_dict = {k: c.most_common(1)[0][0] for k, c in gl_votes.items()
               if sum(c.values()) >= 2 and len(c) == 1}
    for r in records:
        if r.get("genre_source"):
            continue
        k = main_title_key(r["title"])
        g = ch_dict.get((r["channel"], k)) or gl_dict.get(k)
        if g:
            r["genre"] = g
            r["genre_source"] = "title"
            continue
        g = CHANNEL_GENRE_DEFAULTS.get(channel_name_by_id.get(r["channel"], ""))
        if g:
            r["genre"] = g
            r["genre_source"] = "channel"
            continue
        r["genre"] = "その他"
        r["genre_source"] = ""
    return records


def channel_sort_key(c):
    cat_rank = {"terrestrial": 0, "bs": 1, "cs": 2, "other": 3, "radio": 4}
    rank = cat_rank.get(c["category"], 3)
    name = c["name"]
    if c["category"] == "terrestrial":
        sub = TERRESTRIAL_ORDER.index(name) if name in TERRESTRIAL_ORDER else len(TERRESTRIAL_ORDER)
        return (rank, 0, sub, name)
    if c["category"] == "bs":
        sub = BS_ORDER.index(name) if name in BS_ORDER else len(BS_ORDER)
        return (rank, 0, sub, name)
    if c["category"] == "cs":
        srank = cs_sports_rank(name)
        if srank is not None:
            return (rank, 0, srank, name)  # スポーツ専門局を先頭にまとめる
        return (rank, 1, 0, name)           # それ以外は名称順
    return (rank, 0, 0, name)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(ROOT, "data"))
    ap.add_argument("--skip-download", action="store_true")
    args = ap.parse_args()

    os.makedirs(CACHE, exist_ok=True)
    os.makedirs(args.out, exist_ok=True)

    merged_channels = {}   # canonical_id -> channel dict
    merged_programmes = {}  # (canonical_id, start_iso) -> programme dict
    feed_stats = []
    fallback_names = []

    def register_channel(canon_name):
        info = CANON_BY_NAME.get(canon_name)
        if info is None:
            info = {"id": normalize(canon_name), "name": canon_name,
                    "category": classify(canon_name)}
        merged_channels.setdefault(info["id"], dict(info))
        return info["id"]

    for name, url, _prio in FEEDS:
        path = os.path.join(CACHE, f"{name}.xml")
        if not args.skip_download:
            try:
                size = download(url, path)
                print(f"[dl] {name}: {size/1e6:.1f} MB")
            except Exception as e:
                print(f"[warn] {name} のダウンロード失敗: {e}", file=sys.stderr)
                if not os.path.exists(path):
                    continue
        if not os.path.exists(path):
            print(f"[warn] {name} のキャッシュなし、スキップ", file=sys.stderr)
            continue
        chans, progs = parse_feed(path)
        # フィード別の時刻補正を適用してJSTに揃える（FEED_TIME_OFFSET_HOURS）
        offset_h = FEED_TIME_OFFSET_HOURS.get(name, 0)
        if offset_h:
            delta = timedelta(hours=offset_h)
            for p in progs:
                p["start"] += delta
                if p["stop"]:
                    p["stop"] += delta
            print(f"[time] {name}: 時刻を +{offset_h}h 補正してJSTに統一")
        feed_stats.append({"feed": name, "channels": len(chans), "programmes": len(progs)})
        print(f"[parse] {name}: {len(chans)} ch / {len(progs)} programmes")

        id_to_canon = {}
        for cid, disp in chans.items():
            canon = ID_OVERRIDES.get((name, cid)) or lookup_canonical(disp)
            if canon is None:
                canon = clean_display(disp)
                fallback_names.append(f"{name}:{disp}")
            id_to_canon[cid] = register_channel(canon)
        for p in progs:
            key = id_to_canon.get(p["channel_id"])
            if not key:
                continue
            pk = (key, p["start"].isoformat())
            rec = {
                "channel": key,
                "start": p["start"].strftime("%Y-%m-%dT%H:%M"),
                "stop": p["stop"].strftime("%Y-%m-%dT%H:%M") if p["stop"] else None,
                "title": p["title"],
                "desc": p["desc"],
                "category": p["category"],
            }
            cur = merged_programmes.get(pk)
            if cur is None:
                merged_programmes[pk] = rec
            else:
                merged_programmes[pk] = merge_programme(cur, rec)

    if fallback_names:
        print(f"[info] マスタ未登録で個別チャンネルとして残した表示名: {len(fallback_names)} 件")
        for fn in sorted(set(fallback_names)):
            print(f"       - {fn}")

    # 日付別に振り分け（放送日は開始日で判定）。ラジオはテレビ番組表から分離する
    radio_ids = {cid for cid, c in merged_channels.items() if c["category"] == "radio"}
    tv_records = [rec for rec in merged_programmes.values()
                  if rec["channel"] not in radio_ids]
    # テレビフィード（epg.pw）にも一部のラジオ局の番組が含まれる。
    # radiko は日本国外IPからは取得できない（GitHub Actions が該当）ため、
    # フィード由来のラジオ番組も土台として保持し、radiko が取れた局は
    # radiko 側（情報が詳しい）で上書きする。
    feed_radio = {}
    for rec in merged_programmes.values():
        if rec["channel"] in radio_ids:
            feed_radio[(rec["channel"], rec["start"])] = rec
    for rec in feed_radio.values():
        if rec.get("category"):
            rec["genre"] = genre_bucket(rec["category"])
            rec["genre_source"] = "feed"
        else:
            rec["genre"] = "その他"
            rec["genre_source"] = ""
        rec["cast"] = extract_cast(rec.get("desc"))

    # ジャンル（色分け用バケット）を付与する
    channel_name_by_id = {cid: c["name"] for cid, c in merged_channels.items()}
    assign_genres(tv_records, channel_name_by_id)

    # 出演者（cast）を desc から抽出して付与する
    for rec in tv_records:
        rec["cast"] = extract_cast(rec.get("desc"))

    by_date = defaultdict(list)
    for rec in tv_records:
        by_date[rec["start"][:10]].append(rec)
    for d in by_date:
        by_date[d].sort(key=lambda r: (r["start"], r["channel"]))
    dates = sorted(by_date.keys())
    tv_programme_count = sum(len(v) for v in by_date.values())

    # --- radiko（ラジオ）: テレビの日付範囲に揃えて同じ日別JSONへマージする。
    # テレビ側の集計（programme_count 等）には含めない。
    radio_by_channel = Counter()
    radio_feed_stats = []
    radio_final = dict(feed_radio)  # (channel, start) -> rec。radiko が上書きする
    for rid, cname in RADIKO_STATIONS:
        cid = register_channel(cname)
        path = os.path.join(CACHE, f"radiko_{rid}.xml")
        if not args.skip_download:
            try:
                size = download(RADIKO_URL.format(rid), path)
                print(f"[dl] radiko {rid}: {size/1e3:.0f} KB")
            except Exception as e:
                print(f"[warn] radiko {rid} のダウンロード失敗: {e}", file=sys.stderr)
                if not os.path.exists(path):
                    continue
        if not os.path.exists(path):
            print(f"[warn] radiko {rid} のキャッシュなし、スキップ", file=sys.stderr)
            continue
        try:
            raws = parse_radiko(path)
        except Exception as e:
            # radiko が時々XMLでない応答（エラーページ等）を返すことがある。
            # 1局のパース失敗で全体を落とさず、その局だけスキップして続行する
            print(f"[warn] radiko {rid} のパース失敗、スキップ: {e}", file=sys.stderr)
            continue
        radio_feed_stats.append({"feed": f"radiko:{rid}", "channel": cname,
                                 "programmes": len(raws)})
        print(f"[parse] radiko {rid} ({cname}): {len(raws)} programmes")
        for r in raws:
            rec = {
                "channel": cid,
                "start": r["start"].strftime("%Y-%m-%dT%H:%M"),
                "stop": r["stop"].strftime("%Y-%m-%dT%H:%M") if r["stop"] else None,
                "title": r["title"],
                "desc": r["desc"],
                "category": r["category"],
            }
            if rec["category"]:
                rec["genre"] = genre_bucket(rec["category"])
                rec["genre_source"] = "feed"
            else:
                rec["genre"] = "その他"
                rec["genre_source"] = ""
            # ラジオは parse_radiko が desc 末尾に「出演：pfm」を付けており、
            # テレビと同じ抽出器で cast 化できる
            rec["cast"] = extract_cast(rec["desc"])
            radio_final[(cid, rec["start"])] = rec
    for rec in radio_final.values():
        d = rec["start"][:10]
        if d in by_date:
            by_date[d].append(rec)
            radio_by_channel[channel_name_by_id[rec["channel"]]] += 1
    for d in dates:
        by_date[d].sort(key=lambda r: (r["start"], r["channel"]))
    radio_programme_count = sum(radio_by_channel.values())
    print(f"[radio] 出力に含めたラジオ番組: {radio_programme_count} 件 "
          f"({len(radio_by_channel)} 局)")

    channels_list = sorted(merged_channels.values(), key=channel_sort_key)
    with open(os.path.join(args.out, "channels.json"), "w", encoding="utf-8") as f:
        json.dump(channels_list, f, ensure_ascii=False, indent=1)

    prog_dir = os.path.join(args.out, "programs")
    os.makedirs(prog_dir, exist_ok=True)
    for d in dates:
        with open(os.path.join(prog_dir, f"{d}.json"), "w", encoding="utf-8") as f:
            json.dump(by_date[d], f, ensure_ascii=False)

    tv_channels = [c for c in channels_list if c["category"] != "radio"]

    # ジャンル付与率の集計（category=フィード由来の生ジャンル、
    # genre=色分け用バケット。genre_source が空でないものが「付与あり」）
    def _rate(part, whole):
        return round(part / whole * 100, 1) if whole else 0.0

    genre_by_chcat = {}
    for cc in ("terrestrial", "bs", "cs", "other"):
        sub = [r for r in tv_records
               if merged_channels[r["channel"]]["category"] == cc]
        if not sub:
            continue
        genre_by_chcat[cc] = {
            "total": len(sub),
            "with_category": sum(1 for r in sub if r.get("category")),
            "category_rate": _rate(sum(1 for r in sub if r.get("category")), len(sub)),
            "with_genre": sum(1 for r in sub if r.get("genre_source")),
            "genre_rate": _rate(sum(1 for r in sub if r.get("genre_source")), len(sub)),
        }
    genre_stats = {
        "total": len(tv_records),
        "with_category": sum(1 for r in tv_records if r.get("category")),
        "category_rate": _rate(sum(1 for r in tv_records if r.get("category")),
                               len(tv_records)),
        "with_genre": sum(1 for r in tv_records if r.get("genre_source")),
        "genre_rate": _rate(sum(1 for r in tv_records if r.get("genre_source")),
                            len(tv_records)),
        "by_source": {s: sum(1 for r in tv_records if r.get("genre_source") == s)
                      for s in ("feed", "title", "channel")},
        "by_bucket": {b: sum(1 for r in tv_records if r.get("genre") == b)
                      for b in GENRE_BUCKETS},
        "by_channel_category": genre_by_chcat,
    }

    # 出演者（cast）付与率の集計
    radio_records = [r for v in by_date.values() for r in v
                     if merged_channels[r["channel"]]["category"] == "radio"]
    cast_by_chcat = {}
    for cc in ("terrestrial", "bs", "cs", "other"):
        sub = [r for r in tv_records
               if merged_channels[r["channel"]]["category"] == cc]
        if sub:
            cast_by_chcat[cc] = {
                "total": len(sub),
                "with_cast": sum(1 for r in sub if r.get("cast")),
                "cast_rate": _rate(sum(1 for r in sub if r.get("cast")), len(sub)),
            }
    cast_stats = {
        "total": len(tv_records) + len(radio_records),
        "with_cast": sum(1 for r in tv_records + radio_records if r.get("cast")),
        "cast_rate": _rate(sum(1 for r in tv_records + radio_records if r.get("cast")),
                           len(tv_records) + len(radio_records)),
        "tv": {
            "total": len(tv_records),
            "with_cast": sum(1 for r in tv_records if r.get("cast")),
            "cast_rate": _rate(sum(1 for r in tv_records if r.get("cast")),
                               len(tv_records)),
            "by_channel_category": cast_by_chcat,
        },
        "radio": {
            "total": len(radio_records),
            "with_cast": sum(1 for r in radio_records if r.get("cast")),
            "cast_rate": _rate(sum(1 for r in radio_records if r.get("cast")),
                               len(radio_records)),
        },
    }

    meta = {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "timezone": "Asia/Tokyo (all feeds corrected to JST: epgpw +1h, japanterebi +9h, radiko +0h)",
        "channel_count": len(tv_channels),
        "channel_by_category": {c: sum(1 for x in channels_list if x["category"] == c)
                                for c in ("terrestrial", "bs", "cs", "other", "radio")},
        "programme_count": tv_programme_count,
        "dates": dates,
        "feeds": feed_stats,
        "radio": {
            "source": "radiko weekly program XML "
                      "(https://radiko.jp/v3/program/station/weekly/<station>.xml)",
            "programme_count": radio_programme_count,
            "by_channel": dict(radio_by_channel),
            "feeds": radio_feed_stats,
        },
        "genre": genre_stats,
        "cast": cast_stats,
    }
    with open(os.path.join(args.out, "index.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(json.dumps(meta, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
