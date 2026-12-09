#!/usr/bin/env python3
"""bili_feed.py —— B 站推荐流速读：不下载视频，先把「值不值得看」读完。

为什么需要它
------------
本仓库的落盘路（probe → plan → grid → asr）能给出帧精确、可对账的证据，
代价是**必须先有视频文件**。可是「今天首页推了什么、哪条值得看、它在套路我什么」
这个问题，要的是标题 / 简介 / 热评 / 弹幕热区 / 官方字幕这几层文本，
而这几层**全都不需要下载视频**（实测：六层接口只有 playurl 才涉及流地址）。

所以本脚本只做三件与「取证」有关的事，**不做结论**：

    pull   拉首页推荐 → 去重 → 按偏好加权排序 → 写进日记，返回今天的候选队列
    read   轻读：标题、简介、热评、弹幕热区（可选字幕）。不下载、不出图、不花视觉 token
           **顺带把「链接 / 简单说明 / 推荐理由」写成卡片并回当天日记**——主人的规矩：
           看的时候就要存，问「看看」时直接发，不用现编。
    deep   重量看的前置：判断这条该走「有官方字幕」还是「必须下视频」，并打印命令

它**不认识视频**，也不该认识。脚本拿证据，agent 读证据——这是本仓库一贯的分工。

凭据与隐私
----------
凭据从 ~/.bili-ai/credentials.json 读（本脚本只读不写），只认 sessdata / bili_jct / buvid3 三个键。
**这三样等于登录态，泄露等于把账号交出去。** 所以：

    * 只在内存里拼 Cookie，不打印、不落盘、不写进日志、不写进日记
    * 日记里只存 bvid 与公开字段，不存任何 cookie
    * 缺 buvid3 时只提示，**不伪造指纹**（伪造比缺它更糟）

用法
----
    python bili_feed.py pull --pages 3 --out D:/日记/bili-feed --topic "AI:3,猎奇:2,社会:2"
    python bili_feed.py read --journal D:/日记/bili-feed --top 6 --delay 1.5
    python bili_feed.py read --journal D:/日记/bili-feed --bvid BV1Up1vzVEgT --subs
    python bili_feed.py deep --bvid BV1dpkszQEqZ --out D:/自动化/work/bili/BV1dpkszQEqZ

退出码：0 成功；1 有可恢复的告警（比如某条视频读不到）；2 致命（凭据/网络/目录写不进去）。
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import random
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.bilibili.com"
PLAYER_API = API + "/x/player"
SUB_HOST = "https://aisubtitle.hdslb.com"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
CRED_PATH = os.path.join(os.path.expanduser("~"), ".bili-ai", "credentials.json")
CRED_KEYS = ("sessdata", "bili_jct", "buvid3")

# 赞播比奖励阈值：超过它说明「看的人真的想点赞」，比绝对播放量更能反映内容质量。
LIKE_PLAY_BONUS = 0.03
BONUS_WEIGHT = 100.0          # 赞播比 1 个百分点 = 1 分，和关键词命中同量级
DM_BUCKET_SEC = 10            # 弹幕热区按 10 秒分桶
DM_SAMPLES = 3                # 每个热桶里留几条样本，够判断情绪就够


def eprint(*a):
    print(*a, file=sys.stderr)


def _force_utf8():
    """终端/管道可能被重定向成 GBK——标题里的 emoji、生僻字会当场炸掉整个 pull。

    输出流改 UTF-8 + errors=replace：编码不了就换成 '?'，**不许因为一个字打断整批**。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


# --------------------------------------------------------------------------- #
# 凭据：只在内存里拼 Cookie，绝不打印
# --------------------------------------------------------------------------- #
def _cred_from_text(text: str) -> dict:
    """从一段自由文本里抠 Cookie：认 `SESSDATA=...`、裸值、JSON 都行；没有就返回 {}。"""
    text = (text or "").strip()
    if not text:
        return {}
    d = {}
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
    if isinstance(obj, dict):
        for key in CRED_KEYS:
            for probe in (key, key.upper(), "bilibili_" + key):
                if obj.get(probe):
                    d[key] = str(obj[probe]).strip()
                    break
        return d
    pats = {key: re.compile(rf"(?:^|;\s*){key}\s*[:=]\s*([^;\s]+)", re.IGNORECASE) for key in CRED_KEYS}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for key, pat in pats.items():
            m = pat.search(line)
            if m:
                d[key] = m.group(1)
        if len(d) == len(CRED_KEYS):
            break
    if "sessdata" not in d:  # 裸值：一长串不带等号的就是 SESSDATA
        m = re.match(r"^[A-Za-z0-9%*_,\-]{20,}$", text.splitlines()[0])
        if m:
            d["sessdata"] = m.group(0)
    return d


def load_credentials(path: str = CRED_PATH) -> dict:
    """读 ~/.bili-ai/credentials.json，只取三个键；返回空 dict 表示未登录。

    另外两处兜底（主人 2026-12-09 定：登录态由主人粘贴进来，脚本只管读）：
      1. 同目录的 credentials.txt（粘整段 Cookie 或只粘 SESSDATA 都认）
      2. ai-repo\工具\bili_sessdata.txt（老位置，里面可能只是 SESSDATA 裸值）
    """
    raw = None
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except FileNotFoundError:
        raw = None
    except (OSError, ValueError) as exc:
        eprint(f"[!] 凭据文件读不了（{exc}），按未登录运行")
        raw = None
    cred = {}
    if isinstance(raw, dict):
        for key in CRED_KEYS:
            for probe in (key, key.upper(), "bilibili_" + key):
                if raw.get(probe):
                    cred[key] = str(raw[probe]).strip()
                    break
    if not cred:
        for alt in (os.path.join(os.path.dirname(path), "credentials.txt"),
                    os.path.join(os.path.expanduser("~"), "..", "自动化", "ai-repo", "工具", "bili_sessdata.txt"),
                    r"D:\自动化\ai-repo\工具\bili_sessdata.txt"):
            try:
                with open(alt, "rb") as fh:
                    blob = fh.read()
            except OSError:
                continue
            for enc in ("utf-8-sig", "utf-16", "gbk"):
                try:
                    cred = _cred_from_text(blob.decode(enc))
                    break
                except UnicodeDecodeError:
                    continue
            if cred:
                if "sessdata" not in cred:
                    cred = {}
                    continue
                eprint(f"[i] 凭据来自 {alt}（" + " + ".join(sorted(cred)) + "）")
                break
    if not cred:
        eprint(f"[!] 没有找到可用凭据（{path}），按未登录运行（推荐流会退化成「路人推荐」）")
        eprint("    主人登录方法：浏览器登录 b 站，F12 → Application → Cookies → 复制 SESSDATA / bili_jct / buvid3")
        eprint(f"    存进 {path}：{{\"sessdata\":\"...\",\"bili_jct\":\"...\",\"buvid3\":\"...\"}}")
        return {}
    missing = [k for k in CRED_KEYS if k not in cred]
    if missing:
        eprint(f"[!] 凭据缺 {'/'.join(missing)}；缺 sessdata 会退化成未登录，缺 buvid3 推荐可能偏热门")
        eprint("    不会自动伪造指纹——去 ~/.bili-ai/credentials.json 补齐即可")
    return cred


def check_login(cred: dict) -> tuple[bool, str]:
    """真的去问一次接口，别猜。返回 (是否登录, 说明)。

    **千万别用「凭据文件存在 + 有 sessdata」当登录判据**——本仓库实测过：
    凭据文件三样俱全、SESSDATA 的解码过期时间是未来的，`nav` 依然回 `-101 账号未登录`。
    那大概就是**过期时间被伪造/被服务器提前作废**，光看文件根本看不出来。
    这种事必须让用户看到，藏起来就会变成「字幕为空 → 我判断这条没字幕」的错证据。
    """
    if not cred.get("sessdata"):
        return False, "凭据里没有 sessdata"
    try:
        nav = get_json(f"{API}/x/web-interface/nav", cred, delay=0.3)
    except RuntimeError as exc:
        return False, f"nav 接口拒绝：{str(exc).splitlines()[0][:120]}"
    if nav.get("isLogin"):
        return True, f"uid {nav.get('mid')} {nav.get('uname') or ''}".strip()
    return False, "接口回 -101 账号未登录（凭据可能已失效，光看文件是看不出来的）"


def cookie_header(cred: dict) -> str:
    # Cookie 名大小写敏感：服务端只认 SESSDATA / bili_jct / buvid3，全小写会被当成未登录
    names = {"sessdata": "SESSDATA", "bili_jct": "bili_jct", "buvid3": "buvid3"}
    return "; ".join(f"{names[k]}={v}" for k, v in cred.items() if k in names and v)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
_last_call = [0.0]


def _sleep(delay: float):
    """限速：两次请求之间至少隔 delay 秒。别关掉，推荐/评论接口会 -352。"""
    gap = time.time() - _last_call[0]
    if gap < delay:
        time.sleep(delay - gap)
    _last_call[0] = time.time()


def get(url: str, cred: dict, *, delay: float = 1.0, binary: bool = False, tries: int = 3):
    """GET 一个接口，返回 (status, body)。body 是 dict（JSON）或 bytes（binary）。

    失败重试只针对网络错误与 5xx；-352（风控）不重试，直接抛出，让人看见。
    """
    headers = {
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
        "Accept": "*/*",
    }
    ck = cookie_header(cred)
    if ck:
        headers["Cookie"] = ck
    last = None
    for i in range(1, tries + 1):
        _sleep(delay)
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as rsp:
                status = rsp.status
                body = rsp.read()
            if not binary:
                return status, json.loads(body.decode("utf-8"))
            return status, body
        except urllib.error.HTTPError as exc:
            status = exc.code
            text = exc.read()[:400].decode("utf-8", "replace")
            last = RuntimeError(f"HTTP {status}: {text}")
            if status < 500:
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
        if i < tries:
            eprint(f"[!] 第 {i} 次请求失败，重试：{last}")
    raise RuntimeError(f"请求失败 {url}\n  {last}")


def get_json(url: str, cred: dict, **kw) -> dict:
    _status, data = get(url, cred, **kw)
    if not isinstance(data, dict):
        raise RuntimeError(f"返回不是 JSON 对象：{url}")
    code = data.get("code")
    if code not in (0, None):
        msg = data.get("message") or data.get("msg")
        hint = "（疑似风控，把 --delay 调大再试）" if code == -352 else ""
        raise RuntimeError(f"接口 code={code} message={msg}{hint}")
    return data.get("data") or data


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def fmt_duration(sec) -> str:
    try:
        sec = int(sec)
    except (TypeError, ValueError):
        return "?"
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def short(s, n=80) -> str:
    """截断并去掉未闭合的方括号——热评常以 [跪了][跪了] 结尾，按字数硬切会切出半个「[跪」，
    看着像乱码。"""
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if len(s) > n:
        s = s[: n - 1] + "…"
    return re.sub(r"\[[^\[\]]*$", "", s).rstrip()


def _floor(s, n=None) -> str:
    """只去空白不截断：链接、URL 之类的字段不许被中间截一刀。"""
    return re.sub(r"\s+", " ", str(s or "")).strip()


def norm_bvid(s) -> str:
    return str(s or "").strip()


# --------------------------------------------------------------------------- #
# 推荐流
# --------------------------------------------------------------------------- #
def fetch_feed(cred: dict, pages: int, delay: float) -> tuple[list[dict], int]:
    """拉 N 页首页推荐，返回 (条目列表, 去重前条数)。

    登录态不在这里判：rcmd 实测**根本不返回 isLogin 字段**，判断交给 check_login() 去问 nav。
    """
    seen, out = set(), []
    before = 0
    # fresh_idx 不递增：实测递增会让第 2 页开始大量重复（40 条里去重掉 4 条），
    # 而 brush 随机数已经能逼出不同的推荐批次。宁可多刷几页，也别拿重复凑数。
    for _pg in range(1, pages + 1):
        url = (f"{API}/x/web-interface/index/top/feed/rcmd"
               f"?ps=20&fresh_idx=1&fresh_type=4&feed_version=V8&brush={random.randint(1, 10**6)}")
        data = get_json(url, cred, delay=delay)
        items = data.get("item") or []
        before += len(items)
        for it in items:
            bv = norm_bvid(it.get("bvid"))
            if not bv or bv in seen:
                continue
            seen.add(bv)
            owner = (it.get("owner") or {}).get("name") or ""
            stat = it.get("stat") or {}
            reason = ((it.get("rcmd_reason") or {}).get("content")) or ""
            out.append({
                "bvid": bv,
                "title": it.get("title") or "",
                "up": owner,
                "duration": it.get("duration"),
                "view": stat.get("view"),
                "like": stat.get("like"),
                "danmaku": stat.get("danmaku"),
                "reason": reason,
                "desc": it.get("desc") or "",
                "pic": it.get("pic") or "",
            })
    return out, before


def parse_topics(spec: str) -> dict[str, float]:
    """'AI:3,猎奇:2' → {'AI':3.0,'猎奇':2.0}；没写权重的默认 1。"""
    topics = {}
    for chunk in (spec or "").split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, _, weight = chunk.partition(":")
        try:
            w = float(weight) if weight.strip() else 1.0
        except ValueError:
            w = 1.0
        topics[name.strip()] = w
    return topics


def score_item(it: dict, topics: dict[str, float]) -> tuple[list[str], float]:
    """偏好分 = 关键词命中加权 + 赞播比奖励。返回 (命中词列表, 分数)。

    分数**只用来排序**，不许当结论：脚本把命中词打出来，是为了让读的人能自己反驳它。
    """
    hay = " ".join([it.get("title") or "", it.get("desc") or "", it.get("up") or ""])
    hits, score = [], 0.0
    for word, w in topics.items():
        n = hay.count(word)
        if n:
            hits.append(f"{word}:{n}")
            score += n * w
    try:
        v, l = int(it.get("view") or 0), int(it.get("like") or 0)
        ratio = (l / v) if v > 0 else 0.0
        if ratio > LIKE_PLAY_BONUS:
            score += (ratio - LIKE_PLAY_BONUS) * BONUS_WEIGHT
            hits.append(f"赞播比:{ratio * 100:.1f}%")
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return hits, round(score, 2)


def journal_dir(path: str) -> str:
    path = os.path.abspath(path)
    os.makedirs(path, exist_ok=True)
    return path


def read_jsonl(path: str) -> list[dict]:
    rows = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return rows


def seen_bvids(jdir: str) -> set[str]:
    """已经「发过链接+说明」的条目才算看过（主人 2026-12-09 定：只报队列＝没看）。
    查所有日记文件，不只是今天这份——昨天发过的也算发过。"""
    seen = set()
    for path in glob.glob(os.path.join(jdir, "*.jsonl")):
        for row in read_jsonl(path):
            bv = norm_bvid(row.get("bvid"))
            if bv and row.get("watched"):
                seen.add(bv)
    return seen


def mark_watched(journal: str, bvids) -> int:
    """把条目标成「已发链接+说明给主人看」：查所有日记文件，返回标了几条。"""
    want = {norm_bvid(b) for b in bvids if norm_bvid(b)}
    hit = 0
    for path in glob.glob(os.path.join(journal_dir(journal), "*.jsonl")):
        rows = read_jsonl(path)
        changed = False
        for row in rows:
            if norm_bvid(row.get("bvid")) in want and not row.get("watched"):
                row["watched"] = True
                row["watched_at"] = dt.datetime.now().isoformat(timespec="seconds")
                changed = True
                hit += 1
        if changed:
            with open(path, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return hit


# --------------------------------------------------------------------------- #
# pull
# --------------------------------------------------------------------------- #
def cmd_pull(args) -> int:
    cred = load_credentials()
    logged, login_note = check_login(cred)
    if not logged and not getattr(args, "anon", False):
        # 主人 2026-12-09 定死：「只能用我账号看推荐的视频」——宁可不出货，也不拿路人流冒充。
        eprint("[X] 未登录：匿名推荐流是路人热门，不是主人的推荐，本脚本拒绝用它冒充。")
        eprint(f"    实际原因：{login_note}")
        eprint("    主人重新登录后把 Cookie 粘过来存进 ~/.bili-ai/credentials.json；")
        eprint("    真要看路人流兜底，显式加 --anon（结果会标成匿名，不许当主人的推荐用）。")
        return 2
    if not logged:
        eprint("[!] --anon：本次是匿名路人流，结论里必须写明「这不是主人的推荐」")
    topics = parse_topics(args.topic)
    items, before = fetch_feed(cred, args.pages, args.delay)

    jdir = journal_dir(args.out)
    seen = seen_bvids(jdir)
    skip_words = [w.strip() for w in (args.skip or "").split(",") if w.strip()]

    queue, dropped, skipped = [], 0, 0
    for it in items:
        if seen and norm_bvid(it["bvid"]) in seen:
            dropped += 1
            if not args.include_seen:
                continue
        hay = (it["title"] or "") + (it["desc"] or "") + (it["up"] or "")
        if any(w in hay for w in skip_words):
            skipped += 1
            continue
        hits, score = score_item(it, topics)
        it.update(score=score, hits=hits, seen=norm_bvid(it["bvid"]) in seen)
        queue.append(it)

    queue.sort(key=lambda x: x["score"], reverse=True)

    today = dt.date.today().isoformat()
    path = os.path.join(jdir, f"{today}.jsonl")
    # 今天这份文件的旧条目先读出来，再按 bvid 覆盖——重跑 pull 不会产生重复行
    new_bv = {q["bvid"] for q in queue}
    old = [r for r in read_jsonl(path) if r.get("bvid") not in new_bv]
    with open(path, "w", encoding="utf-8") as fh:
        for row in old:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        for row in queue:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    # 这一轮**新进队列**的才打上 seen=false 回写，明天 pull 才不会把人今天刚扫过的又推一遍
    final = read_jsonl(path)
    for row in final:
        row["seen"] = row.get("bvid") not in new_bv
    with open(path, "w", encoding="utf-8") as fh:
        for row in final:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    print(f"登录  {'是' if logged else '否'}  {login_note}")
    if not logged:
        print("      → 推荐会偏热门，字幕与高清流也拿不到；建议先修凭据（见 references/bilibili-feed.md）")
    print(f"拉取 {before} 条 → 去重 {len(items)} 条 → 剔除跳过 {skipped} 条 → 入队 {len(queue)} 条"
          f"（其中看过的 {dropped} 条{'，已保留' if args.include_seen else '，已剔除'}）")
    print(f"今日写盘 {path}")
    print(f"-- 前 {min(args.top, len(queue))} 条（仅排序，不代表结论）")
    for it in queue[: args.top]:
        print(f"  {it['score']:>6.1f}  {it['bvid']}  {fmt_duration(it['duration']):>7}  "
              f"[{', '.join(it['hits']) or '无命中'}]  {short(it['title'], 40)}")
    return 0


# --------------------------------------------------------------------------- #
# read（轻）
# --------------------------------------------------------------------------- #
def fetch_view(cred, bvid, delay) -> dict:
    data = get_json(f"{API}/x/web-interface/view?bvid={urllib.parse.quote(bvid)}", cred, delay=delay)
    if not data.get("aid"):
        raise RuntimeError("view 接口没返回 aid")
    return data


def fetch_replies(cred, aid, delay, ps=20) -> list[dict]:
    url = (f"{API}/x/v2/reply?type=1&pn=1&ps={ps}&sort=2&oid={int(aid)}")
    try:
        data = get_json(url, cred, delay=delay)
    except RuntimeError as exc:
        eprint(f"[!] 热评读不到：{exc}")
        return []
    return ((data.get("replies") or []))

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = val = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        val |= (b & 0x7F) << shift
        if not b & 0x80:
            return val, i
        shift += 7
    return val, i


def _fields(buf: bytes):
    """极简 protobuf：逐个 field 产出 (field_no, wire_type, value)。"""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        fno, wt = key >> 3, key & 7
        if wt == 0:
            val, i = _varint(buf, i)
        elif wt == 1:
            val, i = buf[i:i + 8], i + 8
        elif wt == 2:
            ln, i = _varint(buf, i)
            val, i = buf[i:i + ln], i + ln
        elif wt == 5:
            val, i = buf[i:i + 4], i + 4
        else:
            break
        yield fno, wt, val


def parse_danmaku_blob(blob: bytes) -> list[dict]:
    """DmSegMobileReply：外层 field1 = 每条弹幕；元素内 field2=progress(ms) field3=mode field7=content。"""
    out = []
    for fno, _wt, val in _fields(blob):
        if fno != 1 or not isinstance(val, (bytes, bytearray)):
            continue
        progress = mode = 0
        text = ""
        for ef, _ewt, ev in _fields(bytes(val)):
            if ef == 2:
                progress = ev
            elif ef == 3:
                mode = ev
            elif ef == 7:
                text = ev.decode("utf-8", "replace")
        if text and progress:
            out.append({"t": progress / 1000.0, "mode": mode, "text": text})
    return out


def fetch_danmaku(cred, aid, cid, delay, duration=0) -> list[dict]:
    """拉整条视频的弹幕：按 6 分钟一段切 seg，一次只拉第 1 段等于只读了前 6 分钟。

    （实测：4 分钟的「扎啤四驱兄弟」第 1 段只回收 579 条，热区被压在 3:50 之前；
      长视频只读第 1 段会把后面所有高能点都漏掉。）
    """
    try:
        segs = max(1, min(10, int(int(duration or 0) // 360) + 1))
    except (TypeError, ValueError):
        segs = 1
    rows: list[dict] = []
    for idx in range(1, segs + 1):
        url = (f"{API}/x/v2/dm/web/seg.so?type=1&oid={int(cid)}&pid={int(aid)}"
               f"&segment_index={idx}")
        try:
            _status, blob = get(url, cred, delay=delay, binary=True)
        except RuntimeError as exc:
            eprint(f"[!] 弹幕第 {idx} 段读不到：{exc}")
            break
        got = parse_danmaku_blob(blob)
        if not got:
            break
        rows.extend(got)
    return rows

def danmaku_hotspots(rows: list[dict], top: int = 5) -> list[tuple[int, int, list[str]]]:
    """按 DM_BUCKET_SEC 分桶计数，返回最热的几个桶 (起始秒, 条数, 样本)。"""
    buckets: dict[int, list[str]] = {}
    for r in rows:
        b = int(r["t"] // DM_BUCKET_SEC) * DM_BUCKET_SEC
        buckets.setdefault(b, []).append(r["text"])
    hot = sorted(buckets.items(), key=lambda kv: len(kv[1]), reverse=True)[:top]
    return [(b, len(v), v[:DM_SAMPLES]) for b, v in sorted(hot)]


def fetch_subtitles(cred, aid, cid, delay) -> list[tuple[str, list[dict]]]:
    """返回 [(语言标签, [{'from','to','content'}...])]。没有字幕就是空列表。

    **两个实测出来的坑，写在这里免得下次再踩：**

    * 接口是 `x/player/wbi/v2`，**不是** `x/player/passport/wbi/v2`——后者直接 404 返回一张 HTML 错误页。
    * `wbi` 需要浏览器另外算签名参数，裸调也能回收据，但**不一定拿到字幕地址**。
      所以先试 `x/player/v2`（不要签名），wbi 只作兜底。
    * 返回里的 `need_login_subtitle: true` 是**账号态问题**，不是视频没有字幕。
      登录态失效时一律返回空列表，这时候「没字幕」的结论**不成立**，必须明说。
    """
    subs, need_login = [], False
    for base in (f"{PLAYER_API}/v2", f"{PLAYER_API}/wbi/v2"):
        try:
            data = get_json(f"{base}?aid={int(aid)}&cid={int(cid)}", cred, delay=delay)
        except RuntimeError:
            continue
        need_login = bool(data.get("need_login_subtitle"))
        subs = ((data.get("subtitle") or {}).get("subtitles") or [])
        if subs:
            break
    if not subs and need_login:
        eprint("[!] 字幕为空是因为「需要登录态」，不是这条没字幕——别把这个当证据")
    picked = sorted(subs, key=lambda s: 0 if (s.get("lan") or "") in ("ai-zh", "zh-CN", "zh-Hans") else 1)[:1]
    out = []
    for s in picked:
        link = s.get("subtitle_url") or ""
        if link.startswith("//"):
            link = "https:" + link
        elif link.startswith("/"):
            link = SUB_HOST + link
        if not link:
            continue
        try:
            _st, body = get(link, cred, delay=0, binary=True)  # 字幕 CDN 不需要限速
            payload = json.loads(body.decode("utf-8"))
        except (RuntimeError, ValueError) as exc:
            eprint(f"[!] 字幕下载失败：{exc}")
            continue
        lines = [{"from": b.get("from"), "to": b.get("to"), "content": (b.get("content") or "").strip()}
                 for b in (payload.get("body") or []) if (b.get("content") or "").strip()]
        out.append((s.get("lan") or "?", lines))
    return out


# --------------------------------------------------------------------------- #
# 卡片：读的时候就落盘成「链接 + 简单说明 + 推荐理由」，主人一问直接发
# --------------------------------------------------------------------------- #
def _stat_int(view: dict, key: str) -> int:
    try:
        return int((view.get("stat") or {}).get(key) or 0)
    except (TypeError, ValueError):
        return 0


def _first_sentence(text: str, limit: int = 90) -> str:
    """取简介第一句。先删链接再断句——简介开头常是「随时开局，随地开战！」这种短句，
    断在句号上就能躲开后面整段官方话术；实在只有一句超长文案（广告词）才交给 short 截断。"""
    text = re.sub(r"https?://\S+", "", text or "")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    parts = [p.strip() for p in re.split(r"[。！!？?\n]", text) if p.strip()]
    if len(parts) >= 2:
        return short(max(parts, key=len) if len(parts[0]) < 6 else parts[0], limit)
    return short(parts[0] if parts else text, limit)


def build_card(view: dict, replies: list[dict], dm_rows: list[dict]) -> dict:
    """把一次轻读的结果写成一张卡：链接 / 数据 / 简单说明 / 推荐理由。

    铁律（主人 2026-12-09 定）：
      * 热评、弹幕是**观众反应，不是视频内容**，只能进「推荐理由」，绝不进「简单说明」；
      * 「简单说明」只取简介和官方字幕，拿不到简介就老实写「简介为空」；
      * 推荐理由里写的每个数字都来自接口，别手写。
    """
    st = view.get("stat") or {}
    views, likes, dms = _stat_int(view, "view"), _stat_int(view, "like"), _stat_int(view, "danmaku")
    desc = (view.get("desc") or "").strip()
    if desc and desc != "-":
        summary = short(_first_sentence(desc), 100)
    else:
        summary = "简介为空——UP 没写说明，只能看标题或下视频"

    why = []
    if views > 0:
        ratio = likes / views * 100
        why.append(f"赞播比 {ratio:.1f}%（{views / 10000:.1f} 万播 / {likes / 10000:.1f} 万赞）")
    if dms:
        why.append(f"弹幕 {dms} 条")
    hot = danmaku_hotspots(dm_rows, top=1) if dm_rows else []
    if hot:
        b, n, samples = hot[0]
        # 样本取最像人话的那条：弹幕里常混着「弹幕可以为UP主增加推流」这种复制体，别拿它当证据
        pick = next((s for s in samples if "复制" not in s and len(s) >= 2), samples[0])
        why.append(f"弹幕最密在 {fmt_duration(b)}（{n} 条，如「{short(pick, 14)}」）")
    top = sorted(replies or [], key=lambda r: r.get("like", 0), reverse=True)[:1]
    for r in top:
        msg = short(((r.get("content") or {}).get("message")), 40)
        if msg:
            why.append(f"热评顶楼「{msg}」（{r.get('like', 0)} 赞，观众反应，不是视频内容）")
            break
    if not why:
        why.append("没有数据支撑——别替它编理由")
    return {
        "url": f"https://www.bilibili.com/video/{view.get('bvid')}",
        "summary": summary,
        "reason_text": "；".join(why),
        "up": ((view.get("owner") or {}).get("name") or ""),
        "duration_text": fmt_duration(view.get("duration")),
        "view": views,
        "like": likes,
        "danmaku": dms,
        "read_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def write_cards(journal: str, day: str, cards: dict[str, dict]) -> str:
    """把卡片字段合并回当天日记（按 bvid 对齐，别另开一份），返回写盘路径。"""
    path = os.path.join(journal_dir(journal), f"{day}.jsonl")
    rows = read_jsonl(path)
    if not rows:
        eprint(f"[!] 当天的日记不存在：{path}，卡片没地方落")
        return ""
    for row in rows:
        card = cards.get(norm_bvid(row.get("bvid")))
        if card:
            row.update(card)
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def emit_card(it: dict) -> None:
    print(f"  简单说明：{it.get('summary')}")
    print(f"  推荐理由：{it.get('reason_text')}")


def render_block(rows: list[dict], day: str = "") -> str:
    """整段可复制清单：直接微信/QQ 粘到手机，或存成 .txt 传到手机。

    只用最普通的文本：不带 Markdown 星号（手机里会原样显示），每条 5 行、条与条空一行。
    """
    lines = []
    if day:
        lines += [f"B 站推荐｜{day}", ""]
    for i, it in enumerate(rows, 1):
        data = f"{it.get('up') or '?'}，{it.get('duration_text') or '?'}"
        try:
            data += f"，{int(it.get('view') or 0) / 10000:.1f} 万播放 / {int(it.get('like') or 0) / 10000:.1f} 万赞"
        except (TypeError, ValueError):
            pass
        title = it.get("title") or ""
        # 主人 2026-12-09：标题太长抢戏，拍平空白后压到 40 字
        title = re.sub(r"\s+", " ", title).strip()
        if len(title) > 40:
            title = title[:39] + "…"
        lines += [
            f"{i}. {title}",
            f"链接：{it.get('url') or ''}",
            f"UP（上传者）/ 时长 / 数据：{data}",
            f"简单说明：{it.get('summary') or ''}",
            f"推荐理由：{it.get('reason_text') or ''}",
            "",
        ]
    return "\n".join(lines).rstrip()


def _load_journal_rows(journal: str) -> tuple[list[dict], str]:
    """读当天日记；当天没有就用最近一天的。返回 (行, 来源日期 YYYY-MM-DD)。"""
    jdir = os.path.abspath(journal)
    today = os.path.join(jdir, f"{dt.date.today().isoformat()}.jsonl")
    if os.path.exists(today):
        return read_jsonl(today), dt.date.today().isoformat()
    files = sorted(glob.glob(os.path.join(jdir, "*.jsonl")))
    if not files:
        return [], ""
    return read_jsonl(files[-1]), os.path.basename(files[-1])[:10]


def pick_targets(args) -> list[str]:
    if args.bvid:
        return [norm_bvid(b) for b in args.bvid]
    if not args.journal:
        raise SystemExit("要么给 --bvid，要么给 --journal 让它从日记里挑（--top N）")
    rows, _day = _load_journal_rows(args.journal)
    rows.sort(key=lambda r: r.get("score", 0), reverse=True)
    return [norm_bvid(r["bvid"]) for r in rows[: args.top] if r.get("bvid")]


def cmd_export(args) -> int:
    """不发请求、不花 token：直接把当天日记里已经存好的卡片，排成整段可复制文本。"""
    rows, day = _load_journal_rows(args.journal)
    if not rows:
        eprint(f"[!] 日记目录里没有可导出的卡片：{args.journal}")
        return 2
    cards = [r for r in rows if r.get("url") and r.get("summary") and r.get("reason_text")]
    cards.sort(key=lambda r: r.get("score", 0), reverse=True)
    if args.bvid:
        want = [norm_bvid(b) for b in args.bvid]
        cards = [r for r in cards if r.get("bvid") in want]
    cards = cards[: args.top]
    if not cards:
        eprint("[!] 没有还没存档的卡片——先跑一次 read，它会把卡片写进日记")
        return 2
    text = render_block(cards, day if args.date_title else "")
    print(text)
    if args.mark_watched:
        n = mark_watched(args.journal, [r.get("bvid") for r in cards])
        print(f"\n[已标看过] {n} 条打了 watched=true，下次 pull 不再推它们")
    if args.out:
        path = os.path.abspath(args.out)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8-sig", newline="\r\n") as fh:  # 带 BOM：手机/记事本打开不乱码
            fh.write(text + "\n")
        print(f"\n[已写文件] {path}（{len(cards)} 条，UTF-8 带 BOM，手机记事本直接看）")
    return 0


def cmd_read(args) -> int:
    cred = load_credentials()
    targets = pick_targets(args)
    if not targets:
        eprint("[!] 没有挑到任何视频：先跑 pull 写日记，或用 --bvid 指定")
        return 2
    cards: dict[str, dict] = {}
    for bv in targets:
        print("=" * 72)
        try:
            view = fetch_view(cred, bv, args.delay)
        except RuntimeError as exc:
            eprint(f"[!] {bv} 详情读不到：{exc}")
            continue
        aid, cid = view.get("aid"), view.get("cid")
        if not cid:
            pages = view.get("pages") or []
            cid = pages[0].get("cid") if pages else None
        st = view.get("stat") or {}
        print(f"{bv}  {view.get('title')}")
        print(f"  UP {view.get('owner', {}).get('name')}  {fmt_duration(view.get('duration'))}  "
              f"播 {st.get('view')}  赞 {st.get('like')}  弹幕 {st.get('danmaku')}")
        desc = (view.get("desc") or "").strip()
        print(f"  简介：{_floor(desc) if desc else '（空）'}")

        replies = fetch_replies(cred, aid, args.delay)
        if replies:
            print(f"  热评（按赞 {len(replies)} 条，注意：这是观众反应，不是视频内容）：")
            for r in replies[:6]:
                msg = short(((r.get("content") or {}).get("message")), 60)
                print(f"    {r.get('like', 0):>7}  {msg}")
        else:
            print("  热评：（读不到或无评论）")

        rows = []
        if cid and args.danmaku:
            rows = fetch_danmaku(cred, aid, cid, args.delay, view.get("duration"))
            if rows:
                hot = danmaku_hotspots(rows)
                print(f"  弹幕 {len(rows)} 条（整条视频，按 6 分钟分段拉全），最热的 {len(hot)} 个 "
                      f"{DM_BUCKET_SEC}s 区间（测的是「好笑/高能」，不是「重点」）：")
                for start, n, samples in hot:
                    print(f"    {fmt_duration(start):>7}  {n:>4} 条  " + " / ".join(short(s, 16) for s in samples))
            else:
                print("  弹幕：（读不到或无弹幕）")

        if args.subs and cid:
            subs = fetch_subtitles(cred, aid, cid, args.delay)
            if subs:
                for lan, lines in subs:
                    head = " ".join(l["content"] for l in lines[:3])
                    print(f"  字幕 [{lan}] {len(lines)} 行：{short(head, 200)}")
            else:
                print("  字幕：没有（这条必须下视频才能深看；deep 会打印命令）"
                      "   ——若上面提示需要登录态，这句「没有」不成立")

        card = build_card(view, replies, rows)
        cards[bv] = card
        print("  —— 卡片（主人一问直接发这三行）——")
        emit_card(card)

    if cards and args.journal:
        where = write_cards(args.journal, dt.date.today().isoformat(), cards)
        if where:
            print(f"卡片已并回日记：{where}（{len(cards)} 条，链接/简单说明/推荐理由都存好了）")
    return 0


# --------------------------------------------------------------------------- #
# deep
# --------------------------------------------------------------------------- #
def bili_feed_path() -> str:
    return os.path.abspath(__file__)


def ffmpeg_exe() -> str:
    """和 audio_probe.py 同一套解析顺序：VW_FFMPEG > PATH；都没有就退回裸名字让人自己看见。"""
    if os.environ.get("VW_FFMPEG"):
        return os.environ["VW_FFMPEG"]
    found = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
    return found or "ffmpeg"


def offer_stream(cred, bvid, cid, delay) -> str:
    url = (f"{PLAYER_API}/playurl?bvid={urllib.parse.quote(bvid)}&cid={int(cid)}"
           "&qn=32&fnval=16&fourk=1")
    data = get_json(url, cred, delay=delay)
    dash = data.get("dash") or {}
    videos = dash.get("video") or []
    if not videos:
        raise RuntimeError("playurl 没给 dash 流（可能需要更高权限的账号）")
    videos.sort(key=lambda v: (v.get("height") or 0), reverse=True)
    return videos[0]["baseUrl"]


def cmd_deep(args) -> int:
    if not args.bvid:
        raise SystemExit("deep 需要 --bvid")
    cred = load_credentials()
    rc = 0
    for raw_bv in args.bvid:                     # --bvid 支持一次给多个，逐个跑
        rc |= deep_one(cred, raw_bv, args)
    return rc


def deep_one(cred, raw_bv, args) -> int:
    bv = norm_bvid(raw_bv)
    out = os.path.abspath(os.path.join(args.out, bv) if args.out else os.path.join(os.getcwd(), bv))

    try:
        view = fetch_view(cred, bv, args.delay)
    except RuntimeError as exc:
        eprint(f"[!] {bv} 详情读不到：{exc}")
        return 1
    aid, cid = view.get("aid"), view.get("cid")
    if not cid:
        pages = view.get("pages") or []
        cid = pages[0].get("cid") if pages else None
    if not cid:
        raise RuntimeError(f"{bv} 没有拿到 cid")
    subs = fetch_subtitles(cred, aid, cid, args.delay)

    os.makedirs(out, exist_ok=True)
    clip = os.path.join(out, "clip.mp4")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    vw = os.path.join(root, "vendor", "vw.py")
    probe = os.path.join(root, "scripts", "audio_probe.py")
    pyq = f'"{sys.executable}"' if sys.executable else "python"   # 带上解释器，别让用户自己猜是哪个 python

    print(f"{bv}  {view.get('title')}")
    if subs:
        lan, lines = subs[0]
        print(f"[路线 A] 有官方字幕 [{lan}] {len(lines)} 行 → 先读文本，再挑几帧对账（不必下载全片）")
        print(f"  {pyq} \"{bili_feed_path()}\" read --bvid {bv} --subs")
        print(f"  {pyq} \"{vw}\" grid --video <本地片段> --out \"{out}\"")
        print("  （字幕是 ai-zh 机器产物，同音错字照样有；能看画面就以画面为准）")
    else:
        print("[路线 B] 没有官方字幕 → 必须下视频，走落盘路")
        try:
            link = offer_stream(cred, bv, cid, args.delay)
        except RuntimeError as exc:
            eprint(f"[!] playurl 取流失败：{exc}")
            return 1
        ff = ffmpeg_exe()
        print(f'  "{ff}" -y -headers "User-Agent: {UA}\\r\\nReferer: https://www.bilibili.com/\\r\\n" '
              f'-i "{link}" -c copy "{clip}"')
        print(f'  {pyq} "{vw}" probe --video "{clip}"')
        print(f'  {pyq} "{vw}" plan --video "{clip}"')
        print(f'  {pyq} "{vw}" grid --video "{clip}" --out "{out}"')
        print(f'  {pyq} "{os.path.normpath(probe)}" "{clip}"')
        print("  （写盘之后不要忘记：图版要亲眼看，弹幕热区和热评不能当证据）")
    print(f"  输出目录：{out}")
    return 0


# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="B 站推荐流速读：不下载视频，先把「值不值得看」读完。")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, *, journal=True, bvid=False):
        if journal:
            sp.add_argument("--journal", help="日记目录（read 时从里面挑目标）")
        if bvid:
            sp.add_argument("--bvid", nargs="+", help="直接指定 bvid（可多个）")
        sp.add_argument("--delay", type=float, default=1.0, help="两次请求之间至少隔几秒（默认 1.0，别关）")

    sp = sub.add_parser("pull", help="拉首页推荐 → 去重 → 加权重排序 → 写日记")
    common(sp, journal=False)
    sp.add_argument("--pages", type=int, default=3, help="拉几页（每页 20 条，默认 3）")
    sp.add_argument("--anon", action="store_true", help="未登录时显式允许匿名路人流兜底（结果不许当主人的推荐）")
    sp.add_argument("--out", required=True, help="日记目录，写 <YYYY-MM-DD>.jsonl")
    sp.add_argument("--topic", default="", help='偏好关键词权重，如 "AI:3,猎奇:2,社会:2"')
    sp.add_argument("--skip", default="", help="直接剔除的关键词，逗号分隔")
    sp.add_argument("--include-seen", action="store_true", help="看过的也保留（默认剔除）")
    sp.add_argument("--top", type=int, default=6, help="屏幕上列前几条（默认 6）")
    sp.set_defaults(func=cmd_pull)

    sp = sub.add_parser("read", help="轻读：标题、简介、热评、弹幕热区（可选字幕）")
    common(sp, bvid=True)
    sp.add_argument("--top", type=int, default=6, help="从日记里挑分数最高的几条（默认 6，主人 2026-12-09 从 3 条提到 6 条）")
    sp.add_argument("--subs", action="store_true", help="顺便拉官方字幕")
    sp.add_argument("--no-danmaku", dest="danmaku", action="store_false", help="不拉弹幕")
    sp.set_defaults(func=cmd_read, danmaku=True)

    sp = sub.add_parser("deep", help="重量看的前置：判断走字幕还是下视频，并打印命令")
    common(sp, journal=False, bvid=True)
    sp.add_argument("--out", help="输出目录（默认 ./<bvid>）")
    sp.set_defaults(func=cmd_deep)

    sp = sub.add_parser("export", help="把日记里存好的卡片排成整段可复制文本（可写 .txt 带 BOM）")
    common(sp, journal=True, bvid=True)
    sp.add_argument("--top", type=int, default=6, help="导出前几条（默认 6）")
    sp.add_argument("--out", default="", help="另存一份 .txt（UTF-8 带 BOM，手机好读）")
    sp.add_argument("--no-date-title", dest="date_title", action="store_false", help="不写「B 站推荐｜日期」那行")
    sp.add_argument("--mark-watched", action="store_true",
                    help="主人这一轮拿到了链接+说明 → 标成看过（watched=true），下次 pull 不推")
    sp.set_defaults(func=cmd_export, date_title=True)
    return p


def main(argv=None) -> int:
    _force_utf8()
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        eprint("[!] 中断")
        return 130
    except RuntimeError as exc:
        eprint(f"[x] {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
