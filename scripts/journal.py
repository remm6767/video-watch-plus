#!/usr/bin/env python3
"""日记生命周期：全量日记 -> 简记档（看过的只留一行，没看的到点提醒、到点清理）。

规则（主人 2026-12-09 定）：
  - 看过的条目：从全量日记里删，简记档留一行（状态 seen）
  - 没看过的条目：满 --days 天清掉，清之前**时不时提醒**主人（每次跑都报一句，
    不单独刷屏：--quiet 只报该删的，--remind 才逐条列）
  - 不管哪种，删掉的都在简记档留一行（状态 expired）
简记档是唯一进仓库的东西：journal/lean.jsonl（跟 video-watch-plus 一起同步）。

简记档一行：
  {"date":"2026-12-09","bvid":"BV1xx","url":"https://www.bilibili.com/video/BV1xx","title":"...",
   "up":"...","desc":"简介摘要，看得懂讲了啥","biz":"一句话套路","status":"推荐|seen|expired",
   "note":"为什么推","seen_at":"2026-12-10"}  ← seen_at 仅 seen 行有
  url = 视频地址（恒等于 bvid 的官方链接），desc = 说明/简介摘要
  （主人 2026-12-09 定：可以留视频地址和说明）

用法：
  python journal.py --journal D:/自动化/video-watch-plus/journal --mark BV1xx [--desc "说明"]  标记看过
  python journal.py --journal ... --list-seen                                         列出简记档
  python journal.py --journal ... --days 5 [--apply] [--remind]                       巡查/清理
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import sys

LEAN_NAME = "lean.jsonl"


def read_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def write_jsonl(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def lean_path(jdir: str) -> str:
    return os.path.join(os.path.abspath(jdir), LEAN_NAME)


def load_lean(jdir: str) -> list[dict]:
    return read_jsonl(lean_path(jdir))


def upsert_lean(jdir: str, row: dict) -> None:
    """按 bvid 去重；已有同 bvid 就保留最早那条推荐信息、只更新状态。"""
    rows = load_lean(jdir)
    for r in rows:
        if r.get("bvid") == row.get("bvid"):
            r.update({k: v for k, v in row.items() if v is not None})
            write_jsonl(lean_path(jdir), rows)
            return
    rows.append(row)
    write_jsonl(lean_path(jdir), rows)


def video_url(bvid: str) -> str:
    return f"https://www.bilibili.com/video/{bvid}" if bvid else ""


def desc_of(row: dict, n: int = 140) -> str:
    """简介摘要：优先日记里的 desc，退回简介开头，压成一行。"""
    s = (row.get("desc") or row.get("description") or row.get("intro") or "").strip()
    s = " ".join(s.split())
    if len(s) > n:
        s = s[: n - 1] + "…"
    return s


def lean_row(row: dict, path: str, status: str, *, seen_at: str | None = None,
             desc: str | None = None, note: str | None = None) -> dict:
    """把全量日记一行压成简记档一行：地址 + 说明都留。"""
    bvid = row.get("bvid")
    return {
        "date": row.get("date") or os.path.basename(path)[:10],
        "bvid": bvid,
        "url": video_url(bvid),
        "title": row.get("title"),
        "up": row.get("up"),
        "desc": desc_of(row) if desc is None else desc,
        "biz": row.get("reason") or "",
        "status": status,
        "note": (row.get("note") or "") if note is None else note,
        "seen_at": seen_at,
    }


def journal_files(jdir: str) -> list[str]:
    """全量日记按日期命名 YYYY-MM-DD.jsonl，升序。"""
    return sorted(glob.glob(os.path.join(os.path.abspath(jdir), "20*.jsonl")))


def short(s: str, n: int = 34) -> str:
    s = (s or "").replace("\n", " ")
    return s if len(s) <= n else s[: n - 1] + "…"


def cmd_mark(args) -> int:
    bvid = (args.mark or "").strip()
    hit = None
    for f in journal_files(args.journal):
        for row in read_jsonl(f):
            if row.get("bvid") == bvid:
                hit = (f, row)
                break
        if hit:
            break
    if not hit:
        print(f"没找到 {bvid}，先确认 bvid 拼写，或它早已被清理")
        return 1
    path, row = hit
    desc = args.desc.strip() if getattr(args, "desc", None) else None
    upsert_lean(args.journal, lean_row(row, path, "seen", seen_at=dt.date.today().isoformat(), desc=desc))
    # 看过的条目从全量日记里删
    rows = [r for r in read_jsonl(path) if r.get("bvid") != bvid]
    write_jsonl(path, rows)
    print(f"已标记看过：{bvid} {short(row.get('title'))}")
    return 0


def cmd_list_seen(args) -> int:
    rows = [r for r in load_lean(args.journal) if r.get("status") == "seen"]
    if not rows:
        print("简记档里还没有「看过」的记录")
        return 0
    for r in rows:
        bvid = r.get("bvid")
        print(f"  {r.get('seen_at') or r.get('date')}  {bvid}  {short(r.get('title'), 30)}  ｜ {short(r.get('biz'), 20)}")
        print(f"      地址：{r.get('url') or video_url(bvid)}")
        if r.get("desc"):
            print(f"      说明：{short(r.get('desc'), 60)}")
    return 0


def cmd_sweep(args) -> int:
    today = dt.date.today()
    kept_lean_bvids = {r.get("bvid") for r in load_lean(args.journal)}
    expired, reminding, total = [], [], 0
    for f in journal_files(args.journal):
        rows = read_jsonl(f)
        total += len(rows)
        stay = []
        for row in rows:
            bvid = row.get("bvid")
            if not bvid or row.get("seen"):
                # 看过的应该早被 mark 掉了；这里兜底不留
                if bvid and bvid not in kept_lean_bvids:
                    upsert_lean(args.journal, lean_row(row, f, "seen", seen_at=today.isoformat()))
                continue
            try:
                age = (today - dt.date.fromisoformat(os.path.basename(f)[:10])).days
            except ValueError:
                age = 0
            if age >= args.days:
                expired.append((row, age))
            else:
                stay.append(row)
                reminding.append((row, age))
        if args.apply:
            write_jsonl(f, stay)
    for row, age in expired:
        print(f"  [该删 {age} 天] {row.get('bvid')}  {short(row.get('title'))}")
    for row, _age in expired:
        upsert_lean(args.journal, lean_row(row, "", "expired"))
    if args.remind and reminding:
        print("-- 还没看的（删前提醒）：")
        for row, age in reminding:
            print(f"  {age} 天  {row.get('bvid')}  {short(row.get('title'), 40)}")
    verb = "已删" if args.apply else "待删（加 --apply 才真删）"
    print(f"全量 {total} 条 → {verb} {len(expired)} 条 · 留着 {len(reminding)} 条（清理期 {args.days} 天）")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="日记生命周期：看过留简记、没看的到期提醒后清理")
    ap.add_argument("--journal", default="D:/自动化/video-watch-plus/journal", help="日记目录")
    ap.add_argument("--mark", metavar="BVID", help="标记某条看过，转简记（带地址与说明）")
    ap.add_argument("--desc", help="顺手补/覆盖这条的简介摘要（说明）")
    ap.add_argument("--list-seen", action="store_true", help="列出简记档里的「看过」条目")
    ap.add_argument("--days", type=int, default=5, help="没看过的条目保留天数（默认 5）")
    ap.add_argument("--apply", action="store_true", help="真删；不给只是巡查")
    ap.add_argument("--remind", action="store_true", help="把还没看的也列出来（删前提醒）")
    args = ap.parse_args(argv)
    if args.mark:
        return cmd_mark(args)
    if args.list_seen:
        return cmd_list_seen(args)
    return cmd_sweep(args)


if __name__ == "__main__":
    sys.exit(main())
