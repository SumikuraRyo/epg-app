#!/usr/bin/env python3
"""
bangumi.org タレントページ取得プロトタイプ（標準ライブラリのみ）

GガイドのWeb版 bangumi.org のタレント別ページ
  https://bangumi.org/talents/<ID>
から、そのタレントの今後8日間の出演番組（テレビ＋ラジオ）を取得し、
JSONに抽出する。公式APIは無いためページHTMLからの抽出になる。

ページ構造（2026-11-28 実測）:
- 本体ページ /talents/<ID> には番組リストが直接は無く、ページ内スクリプトが
  /talents/<ID>/programs を fetch して #programlist に差し込む構造。
  そのため本スクリプトは /programs の方を直接取得する。
- /programs の #programlist 内に、テレビ用 (#tv-programs) と
  ラジオ用 (#radio-programs) のセクションがあり、各番組は
  <a href="/tv_events/<eventId>" data-content="{...}"> の形。
  data-content の JSON に title と programDate (YYYYMMDD) が入っている。
  ジャンルは .tag p、時刻とチャンネル名は .program_supplement
  （「11月28日　土曜　18:30　テレビ朝日」形式）から取る。

使い方:
  python3 fetch_talents.py 1488 1173 [--out DIR]
      指定IDのタレント情報を取得し、<out>/<ID>.json に保存する。
  python3 fetch_talents.py --all [--out DIR]
      <out>/index.json に載っている全タレントの番組を再取得し、
      各 <ID>.json と index.json の件数・fetched_at を更新する。
      GitHub Actions の1日1回更新用（約20名×2リクエスト）。
  python3 fetch_talents.py --resolve おぎやはぎ
      名前からタレントID候補を検索する（/search?q= の結果から抽出）。

アクセス方針（個人利用・低頻度）:
- User-Agent は自作ツールであることが分かる文字列にする。
- リクエスト間隔は最低1.5秒空ける。
- 写真（タレント画像・番組画像）は取得・保存しない。テキスト情報のみ。
"""
import argparse
import html as html_mod
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
DEFAULT_OUT = os.path.join(ROOT, "data", "talents")

BANGUMI = "https://bangumi.org"
USER_AGENT = ("epg-app-prototype/fetch_talents 0.1 "
              "(personal use, non-commercial, low-frequency fetch)")
REQUEST_INTERVAL = 1.5  # 秒。これより短い間隔では連続アクセスしない

_last_request_at = 0.0


def fetch(url):
    """間隔を空けて1ページ取得する（テキストのみ）"""
    global _last_request_at
    wait = REQUEST_INTERVAL - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", errors="replace")
    _last_request_at = time.monotonic()
    return body


def clean(text):
    """タグ除去＋空白整形"""
    text = re.sub(r"<[^>]+>", "", text or "")
    text = html_mod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_talent_info(page_html, talent_id):
    """本体ページからタレント名・読み・所属グループを取る"""
    m = re.search(r"<h1>(.*?)の出演番組</h1>", page_html, re.S)
    name = clean(m.group(1)) if m else ""
    m = re.search(r"<title>(.*?)の出演番組一覧", page_html, re.S)
    reading = ""
    if m:
        t = clean(m.group(1))  # 例: 上田 晋也（ウエダ シンヤ）
        rm = re.search(r"（(.+?)）", t)
        if rm:
            reading = rm.group(1)
    group = ""
    m = re.search(r'id="所属グループ">\s*(.*?)\s*</p>', page_html, re.S)
    if m:
        group = clean(m.group(1))
    return {"talent_id": str(talent_id), "name": name,
            "reading": reading, "group": group}


def parse_programs(programs_html):
    """ /talents/<ID>/programs の #programlist から番組リストを抽出する"""
    m = re.search(r'id="programlist">(.*?)</main>', programs_html, re.S)
    body = m.group(1) if m else programs_html

    # セクション（テレビ／ラジオ）の開始位置
    sections = []  # (medium, start_index)
    for medium, sec_id in (("tv", "tv-programs"), ("radio", "radio-programs")):
        idx = body.find(f'id="{sec_id}"')
        if idx >= 0:
            sections.append((medium, idx))
    sections.sort(key=lambda x: x[1])

    programs = []
    for i, (medium, start) in enumerate(sections):
        end = sections[i + 1][1] if i + 1 < len(sections) else len(body)
        chunk = body[start:end]
        # 属性の並び順はテレビ/ラジオで異なるため、a要素全体を拾ってから
        # 属性を個別に読む（ラジオは href が data-content の後ろに来る）
        for a in re.finditer(r"<a\b([^>]*)>(.*?)</a>", chunk, re.S):
            attrs, inner = a.groups()
            hm = re.search(r'href="(/(?:tv|radio)_events/[^"]+)"', attrs)
            dm = re.search(r'data-content="([^"]*)"', attrs)
            if not hm or not dm:
                continue  # 広告枠など番組でない li を除外
            event_path, data_content = hm.group(1), dm.group(1)
            meta = {}
            try:
                meta = json.loads(html_mod.unescape(data_content))
            except json.JSONDecodeError:
                pass
            title = meta.get("title") or clean(
                (re.search(r'class="program_title">(.*?)</p>', inner, re.S)
                 or re.search(r"()", "")).group(1))
            date = ""
            pd = str(meta.get("programDate", ""))
            if re.fullmatch(r"\d{8}", pd):
                date = f"{pd[:4]}-{pd[4:6]}-{pd[6:]}"
            genre = ""
            gm = re.search(r'class="tag">\s*<p[^>]*>(.*?)</p>', inner, re.S)
            if gm:
                genre = clean(gm.group(1))
            start_time, channel = "", ""
            sm = re.search(r'class="program_supplement">(.*?)</p>',
                           inner, re.S)
            if sm:
                sup = clean(sm.group(1))
                # 「11月28日　土曜　18:30　テレビ朝日」形式
                tm = re.search(r"(\d{1,2}:\d{2})\s*(.*)$", sup)
                if tm:
                    start_time = tm.group(1).zfill(5)
                    channel = tm.group(2).strip()
                if not date:
                    dm = re.search(r"(\d{1,2})月(\d{1,2})日", sup)
                    if dm:
                        now = datetime.now()
                        month, day = int(dm.group(1)), int(dm.group(2))
                        year = now.year
                        # 未来8日間が対象なので、年跨ぎだけ翌年に寄せる
                        if (month, day) < (now.month, now.day) and \
                                now.month == 12 and month == 1:
                            year += 1
                        date = f"{year:04d}-{month:02d}-{day:02d}"
            programs.append({
                "title": title,
                "date": date,
                "start": start_time,
                "channel": channel,  # bangumi.org 表記のまま（正規化は突合側）
                "genre": genre,
                "medium": medium,
                "event_url": BANGUMI + event_path,
                "program_id": meta.get("programId"),
            })
    return programs


def fetch_talent(talent_id):
    info_html = fetch(f"{BANGUMI}/talents/{talent_id}")
    info = parse_talent_info(info_html, talent_id)
    programs_html = fetch(f"{BANGUMI}/talents/{talent_id}/programs")
    programs = parse_programs(programs_html)
    info["source_url"] = f"{BANGUMI}/talents/{talent_id}"
    info["fetched_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S+09:00")
    info["tv_count"] = sum(1 for p in programs if p["medium"] == "tv")
    info["radio_count"] = sum(1 for p in programs if p["medium"] == "radio")
    info["programs"] = programs
    return info


def resolve_name(name):
    """名前 -> タレントID候補。

    /search?q= の結果はJSで読み込まれるため、結果本体は
    /fetch_search_content/?q=<名前>&type=talent から取得する
    （2026-11-28 実測で動作確認済み）。各候補のアンカーには
    data-content に talentId と talentName が入っている。
    コンビ名ではメンバー個人のページも候補に出る。
    """
    url = (f"{BANGUMI}/fetch_search_content/"
           f"?q={urllib.parse.quote(name)}&type=talent")
    page = fetch(url)
    found = []
    seen = set()
    for m in re.finditer(r"<a\b([^>]*)>(.*?)</a>", page, re.S):
        attrs, inner = m.groups()
        hm = re.search(r'href="/talents/(\d+)"', attrs)
        dm = re.search(r'data-content="([^"]*)"', attrs)
        if not hm or not dm:
            continue
        tid = hm.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        meta = {}
        try:
            meta = json.loads(html_mod.unescape(dm.group(1)))
        except json.JSONDecodeError:
            pass
        found.append({
            "talent_id": tid,
            "name": meta.get("talentName", ""),
            "label": clean(inner),
            "url": f"{BANGUMI}/talents/{tid}",
        })
    return found


def refresh_all(out_dir):
    """index.json 載の全タレントを再取得し、各 <ID>.json と index.json を更新する。

    index.json の name/note 等は人手で整えた表示情報なので上書きせず、
    件数・fetched_at（と source_url/file）のみ更新する。
    """
    index_path = os.path.join(out_dir, "index.json")
    if not os.path.exists(index_path):
        print(f"[error] {index_path} がありません", file=sys.stderr)
        sys.exit(1)
    with open(index_path, encoding="utf-8") as f:
        index = json.load(f)
    entries = index.get("talents", [])
    os.makedirs(out_dir, exist_ok=True)
    total_tv = total_radio = 0
    for entry in entries:
        tid = str(entry.get("talent_id", ""))
        if not tid.isdigit():
            print(f"[skip] {tid}: IDは数値のみ", file=sys.stderr)
            continue
        try:
            info = fetch_talent(tid)
        except Exception as e:  # 1名の失敗で全体を止めない
            print(f"[fail] {tid} {entry.get('name', '')}: {e}",
                  file=sys.stderr)
            continue
        path = os.path.join(out_dir, f"{tid}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        entry["tv_count"] = info["tv_count"]
        entry["radio_count"] = info["radio_count"]
        entry["program_count"] = info["tv_count"] + info["radio_count"]
        entry["fetched_at"] = info["fetched_at"]
        entry["source_url"] = info["source_url"]
        entry["file"] = f"{tid}.json"
        total_tv += info["tv_count"]
        total_radio += info["radio_count"]
        print(f"[ok] {tid} {info['name']}: TV {info['tv_count']} 件 / "
              f"ラジオ {info['radio_count']} 件 -> {path}")
    index["generated_at"] = datetime.now().strftime("%Y-%m-%dT%H:%M:%S+09:00")
    index["talent_count"] = len(entries)
    index["total_tv_count"] = total_tv
    index["total_radio_count"] = total_radio
    index["total_program_count"] = total_tv + total_radio
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    print(f"[done] {len(entries)} 名: TV {total_tv} 件 / "
          f"ラジオ {total_radio} 件 -> {index_path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("talent_ids", nargs="*", help="タレントID（数値）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="出力ディレクトリ")
    ap.add_argument("--all", dest="all_talents", action="store_true",
                    help="index.json 載の全タレントを再取得する")
    ap.add_argument("--resolve", metavar="NAME",
                    help="名前からタレントID候補を検索して表示する")
    args = ap.parse_args()

    if args.resolve:
        cands = resolve_name(args.resolve)
        print(f"[resolve] {args.resolve}: {len(cands)} 件のID候補")
        for c in cands:
            print(f"  {c['talent_id']}: {c['name']}  {c['url']}")
        return

    if args.all_talents:
        refresh_all(args.out)
        return

    if not args.talent_ids:
        ap.error("タレントIDを指定してください（または --resolve 名前）")

    os.makedirs(args.out, exist_ok=True)
    for tid in args.talent_ids:
        if not tid.isdigit():
            print(f"[skip] {tid}: IDは数値のみ", file=sys.stderr)
            continue
        info = fetch_talent(tid)
        path = os.path.join(args.out, f"{tid}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        print(f"[ok] {tid} {info['name']}: TV {info['tv_count']} 件 / "
              f"ラジオ {info['radio_count']} 件 -> {path}")


if __name__ == "__main__":
    main()
