#!/usr/bin/env python3
"""
talents.txt 駆動のタレント番組一括取得ランナー（GitHub Actions 用）

リポジトリ直下の talents.txt（1行1タレント名）を読み、各タレントについて
  1. 行末に「 #ID」があればそのIDを使う（ID固定指定）
  2. なければ fetch_talents.resolve_name() で名前→IDを解決する
  3. fetch_talents.fetch_talent() で出演番組を取得する
を行い、data/talents/<ID>.json と data/talents/index.json を出力する。
アプリ（app/index.html）は data/talents/index.json を読むだけなので、
talents.txt に名前を足すだけでアプリの収録一覧・登録候補に増える。

名前解決のルール（2026-11-28 の手作業での判断実績に合わせたもの）:
- 候補のうち、名前が完全一致するものを最優先する
  （コンビ名ならコンビ名ページが選ばれ、メンバー個人ページは落ちる）。
- 完全一致が複数ある場合は、各候補の番組を取得して
  「タイトルにそのタレント名を含む番組（＝冠番組）の数」が多い方を本命とし、
  同点なら所属グループ表記がある方を優先する。
  それでも決められない場合は、そのタレントをスキップして警告を出す
  （talents.txt に「名前 #ID」と書けば固定指定できる）。
- 完全一致が無く候補が1件だけなら、その候補を採用する。
  完全一致が無く候補が複数ならスキップして警告を出す。

その他:
- 1名の失敗（解決できない・取得エラー）で全体は止めない。
- 既存の index.json にある表示情報（name / bangumi_name / note / group /
  reading）は人手で整えたものなので、IDが一致する分は引き継ぐ。
- talents.txt から外れたタレントの <ID>.json は出力先から削除する
  （index.json は毎回 talents.txt の内容で作り直す）。
- アクセス方針は fetch_talents.py と同じ（間隔1.5秒以上、写真は取らない）。

使い方:
  python3 scripts/fetch_all_talents.py
      talents.txt の全タレントを取得し data/talents/ へ出力する。
  python3 scripts/fetch_all_talents.py --only 千鳥,かまいたち
      指定した名前だけ処理する（動作確認用）。
  python3 scripts/fetch_all_talents.py --parse-only
      talents.txt の解釈結果だけを表示する（ネットワークアクセスなし）。
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_talents as ft  # noqa: E402

BASE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(BASE)
DEFAULT_LIST = os.path.join(ROOT, "talents.txt")
DEFAULT_OUT = os.path.join(ROOT, "data", "talents")


def parse_talents_txt(path):
    """talents.txt を [{name, fixed_id, line_no}, ...] に解釈する。

    - 先頭が # の行と空行はコメントとして無視する。
    - 「名前 #123456」のように行末の #数字 はID固定指定として扱う。
    - 「名前 #メモ」のように # の後ろが数字でない場合は行末コメントとして無視する。
    """
    entries = []
    with open(path, encoding="utf-8") as f:
        for line_no, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            name, fixed_id = line, None
            if "#" in line:
                head, _, tail = line.partition("#")
                tail = tail.strip()
                if tail.isdigit():
                    fixed_id = tail
                name = head.strip()
            if name:
                entries.append({"name": name, "fixed_id": fixed_id,
                                "line_no": line_no})
    return entries


def norm(text):
    """名前照合用に空白（半角/全角）を除いて正規化する"""
    return re.sub(r"[\s　]+", "", text or "")


def title_score(info, name):
    """タイトルにタレント名を含む番組数（冠番組の多さ）"""
    n = norm(name)
    return sum(1 for p in info.get("programs", []) if n in norm(p["title"]))


def choose_candidate(name, candidates):
    """候補リストから本命を1件選ぶ。

    戻り値: (talent_id, info_or_None, how, warning_or_None)
      info は番組取得まで済んだ場合のみ入る（再取得を避けるため）。
      warning が返った場合は呼び出し側でスキップする。
    """
    if not candidates:
        return None, None, "", f"候補が見つかりませんでした"
    exact = [c for c in candidates
             if norm(c.get("name")) == norm(name)
             or norm(c.get("label")) == norm(name)]
    if len(exact) == 1:
        return exact[0]["talent_id"], None, "名称完全一致", None
    if len(exact) > 1:
        # 同名の別エントリ同士: 冠番組の数 → 所属グループ表記の有無 で決める
        scored = []
        for c in exact:
            info = ft.fetch_talent(c["talent_id"])
            scored.append((title_score(info, name),
                           1 if info.get("group") else 0,
                           c["talent_id"], info))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        top, second = scored[0], scored[1]
        if (top[0], top[1]) > (second[0], second[1]):
            return top[2], top[3], \
                f"同名候補{len(exact)}件中、冠番組数で本命を選択", None
        ids = " / ".join(c["talent_id"] for c in exact)
        return None, None, "", \
            f"同名候補が複数あり自動では決められません（候補ID: {ids}）。" \
            f"talents.txt に「{name} #ID」と書いて固定指定してください"
    if len(candidates) == 1:
        return candidates[0]["talent_id"], None, "候補1件のみ", None
    return None, None, "", \
        f"名称が完全一致する候補が無く、候補が{len(candidates)}件あります。" \
        f"talents.txt に「{name} #ID」と書いて固定指定してください"


def build_index_entry(req_name, info, how, old):
    """index.json の1件分を作る。old（既存エントリ）があれば表示情報を引き継ぐ。"""
    tid = str(info["talent_id"])
    entry = {
        "talent_id": tid,
        # 表示名は talents.txt に書かれた名前を正とする（既存があればそちら）
        "name": (old or {}).get("name") or req_name,
        "bangumi_name": info.get("name", ""),
        "reading": (old or {}).get("reading") or info.get("reading", ""),
        "group": (old or {}).get("group") or info.get("group", ""),
        "tv_count": info["tv_count"],
        "radio_count": info["radio_count"],
        "program_count": info["tv_count"] + info["radio_count"],
        "fetched_at": info["fetched_at"],
        "source_url": info["source_url"],
        "file": f"{tid}.json",
        "note": (old or {}).get("note") or f"talents.txt から自動登録（{how}）。",
    }
    return entry


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--file", default=DEFAULT_LIST,
                    help="タレント一覧ファイル（既定: リポジトリ直下の talents.txt）")
    ap.add_argument("--out", default=DEFAULT_OUT, help="出力ディレクトリ")
    ap.add_argument("--only", default="",
                    help="カンマ区切りの名前で対象を絞る（動作確認用）")
    ap.add_argument("--parse-only", action="store_true",
                    help="talents.txt の解釈結果だけ表示して終わる")
    args = ap.parse_args()

    if not os.path.exists(args.file):
        print(f"[error] {args.file} がありません", file=sys.stderr)
        sys.exit(1)
    entries = parse_talents_txt(args.file)
    if args.only:
        wants = [w.strip() for w in args.only.split(",") if w.strip()]
        entries = [e for e in entries
                   if any(w in e["name"] for w in wants)]
    print(f"[list] {args.file}: {len(entries)} 名")
    for e in entries:
        fixed = f" #ID固定={e['fixed_id']}" if e['fixed_id'] else ""
        print(f"  - {e['name']}{fixed}")
    if args.parse_only:
        return

    # 既存 index.json（表示情報の引き継ぎ元）
    old_by_id = {}
    index_path = os.path.join(args.out, "index.json")
    if os.path.exists(index_path):
        try:
            with open(index_path, encoding="utf-8") as f:
                old_index = json.load(f)
            old_by_id = {str(t.get("talent_id")): t
                         for t in old_index.get("talents", [])}
        except (json.JSONDecodeError, OSError) as e:
            print(f"[warn] 既存 index.json が読めませんでした: {e}",
                  file=sys.stderr)

    os.makedirs(args.out, exist_ok=True)
    new_entries = []
    seen_ids = set()
    total_tv = total_radio = 0
    failures = 0
    for e in entries:
        name = e["name"]
        try:
            if e["fixed_id"]:
                tid, info, how = e["fixed_id"], None, "ID固定指定"
            else:
                cands = ft.resolve_name(name)
                tid, info, how, warn = choose_candidate(name, cands)
                if warn:
                    failures += 1
                    print(f"[skip] {name}: {warn}", file=sys.stderr)
                    continue
            if tid in seen_ids:
                print(f"[warn] {name}: ID {tid} は重複のためスキップ",
                      file=sys.stderr)
                continue
            if info is None:
                info = ft.fetch_talent(tid)
        except Exception as ex:  # 1名の失敗で全体を止めない
            failures += 1
            print(f"[fail] {name}: {ex}", file=sys.stderr)
            continue
        seen_ids.add(tid)
        path = os.path.join(args.out, f"{tid}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=1)
        new_entries.append(build_index_entry(name, info, how,
                                             old_by_id.get(tid)))
        total_tv += info["tv_count"]
        total_radio += info["radio_count"]
        print(f"[ok] {name} (ID {tid}, {how}): TV {info['tv_count']} 件 / "
              f"ラジオ {info['radio_count']} 件 -> {path}")

    # talents.txt から外れたタレントの番組ファイルを掃除する
    for fn in os.listdir(args.out):
        m = re.fullmatch(r"(\d+)\.json", fn)
        if m and m.group(1) not in seen_ids:
            os.remove(os.path.join(args.out, fn))
            print(f"[clean] {fn} を削除（talents.txt に無いため）")

    index = {
        "generated_at": datetime.now().strftime("%Y-%m-%dT%H:%M:%S+09:00"),
        "source": "bangumi.org タレントページ（/talents/<ID>/programs）",
        "talent_count": len(new_entries),
        "total_tv_count": total_tv,
        "total_radio_count": total_radio,
        "total_program_count": total_tv + total_radio,
        "talents": new_entries,
    }
    with open(index_path, "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    print(f"[done] {len(new_entries)} 名: TV {total_tv} 件 / "
          f"ラジオ {total_radio} 件 -> {index_path}")
    if entries and not new_entries:
        print("[error] 1名も取得できませんでした", file=sys.stderr)
        sys.exit(1)
    if failures:
        print(f"[warn] {failures} 名はスキップ/失敗しました"
              f"（詳細は上記の [skip]/[fail] 行を確認）", file=sys.stderr)


if __name__ == "__main__":
    main()
