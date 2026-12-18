#!/usr/bin/env python
"""B站字幕导入（同库，platform=bilibili）——字幕优先 + 相关性门禁。

设计约束（对齐抖音现码，避免带出新问题）：
- 凭证只从扫码登录拿、永不打印明文；用 Windows DPAPI 加密后落盘到
  config/state/.bili_cred.enc（该目录已 gitignore，密文绑定当前 Windows 账户），
  不碰浏览器 Cookie 文件锁。--relogin 强制重扫、--logout 清除、接口判定未登录自动失效。
- 无字幕轨条目不再静默丢弃，追加到 config/state/bilibili-no-subtitle.jsonl
  待转录清单（借鉴 bili2text 的 NoSubtitle 独立状态），留给 whisper 链路接手。
- 字幕正文不写进任何 *.md（save_transcript docstring 铁律：写进去会被当成
  上游漂移触发整批重建）。笔记只放元信息，正文存 transcripts 表。
- 相关性校验是**入库门禁**，不落点：不复用 faith_status/halluc_status，
  不建新字段。判不过就不落库，条目留在仓库由 whisper 链路接手。
- 两道闸：①规则（零成本，挡标题词面 0 重合、字数异常）；②LLM 兜底
  （规则拿不准才调 qwen3.5，复用 schema_llm.chat_json，与 p4 口径同构）。
- 幂等：同一 bvid 已入库就跳过，不覆盖已有摘要/纠错。
- --dry-run 只判不写，用于先用三条已知样本校准规则阈值。

接口核实来源：SocialSisterYi/bilibili-API-collect（WBI 签名、扫码登录、
播放器字幕）。只用公开 web 接口 + 用户本人扫码凭证，不下载视频、不启 ASR。

用法：
  python scripts/bilibili_import.py BV1xx ...          # 扫码后导入指定 BV 号
  python scripts/bilibili_import.py BV1xx --dry-run    # 只判不写
  python scripts/bilibili_import.py --favorites 20 --dry-run
        # 自动复用已存凭证（无则扫码）→ 列自己收藏夹 → 前 20 条逐条走字幕门禁；
        # dry-run 不写库，但无字幕条目会记入待转录清单。
  python scripts/bilibili_import.py --relogin BV1xx ...  # 忽略已存凭证，强制重扫
  python scripts/bilibili_import.py --logout            # 删除已存凭证（只删凭证，不碰数据）

收藏夹接口核实自 bilibili-API-collect docs/fav/{info,list}.md：
  created/list-all?up_mid=mid → data.list[].id = media_id
  resource/list?media_id=&pn=&ps=20&platform=web → data.medias[]（attr=1 失效）
  认证为 Cookie，无 WBI 签名要求；ps 定义域 1-20。
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from ctypes import wintypes
from datetime import datetime, timezone
from functools import reduce
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from core import store  # noqa: E402
from core import schema_llm  # noqa: E402
from core.evidence import MIN_SPEECH_CHARS  # noqa: E402
from core.decision_policy import USER_IMPORT_MARKER  # noqa: E402

DB = ROOT / "config" / "state" / "catalog.sqlite3"
NOTE_DIR = ROOT / "bilibili-kb"
CRED_FILE = ROOT / "config" / "state" / ".bili_cred.enc"   # DPAPI 密文，目录已 gitignore
NO_SUB_LIST = ROOT / "config" / "state" / "bilibili-no-subtitle.jsonl"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
REFERER = "https://www.bilibili.com/"
LLM_HOST = "http://127.0.0.1:11434"
LLM_MODEL = "qwen3.5:9b"

# WBI 签名：MIXIN_KEY_ENC_TAB 来自 bilibili-API-collect 官方文档，勿改。
MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
)

# 规则阈值（20 条真实收藏校准后定稿）
# 实测教训：段数上限 1500 误伤 50 分钟教程（1503 段）；词面 0 命中误伤口语化
# 短标题（「用最野的路子做最吊的PPT」0/10）。两者都不再硬拒——段数不设上限，
# 词面 0 命中改为强制送 LLM 裁决。规则层只留「无字幕/字数过短」两个客观闸。
MIN_TITLE_HITS = 1          # 低于此值不直拒，仅标记「词面低命中」强制送 LLM
MAX_TITLE_RATIO = 0.60      # 标题命中率高到此值视为强相关，跳过 LLM
LLM_MAX_CHARS = 2400        # 送 LLM 的字幕字数（首尾各取一半，见 _llm_excerpt）
FAV_PAGE_SIZE = 20          # B站 resource/list 的 ps 上限（文档定义域 1-20）
FAV_GAP_SEC = 0.6           # 收藏夹翻页请求间隔，控频率防 412/429


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _dpapi_protect(plain: str) -> bytes:
    """Windows DPAPI 加密：密文绑定当前 Windows 账户，换用户/换机解不开。"""
    raw = plain.encode("utf-8")
    buf = ctypes.create_string_buffer(raw)
    blob_in = _DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(cipher: bytes) -> str:
    buf = ctypes.create_string_buffer(cipher)
    blob_in = _DATA_BLOB(len(cipher), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DATA_BLOB()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData).decode("utf-8")
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def load_credential() -> str:
    """读已存凭证；不存在/损坏/换机解不开都返回空串（调用方改走扫码）。"""
    if not CRED_FILE.exists():
        return ""
    try:
        sessdata = _dpapi_unprotect(CRED_FILE.read_bytes())
        return sessdata if sessdata else ""
    except Exception:
        return ""          # 密文失效不外泄原因；不打印凭证内容


def save_credential(sessdata: str) -> None:
    CRED_FILE.parent.mkdir(parents=True, exist_ok=True)
    CRED_FILE.write_bytes(_dpapi_protect(sessdata))
    os.chmod(CRED_FILE, 0o600)


def clear_credential() -> bool:
    if not CRED_FILE.exists():
        return False
    CRED_FILE.unlink()
    return True


class BiliSession:
    """持有 SESSDATA 的会话。凭证可在内存与 DPAPI 密文间流转，永不打印明文。"""

    def __init__(self, sessdata: str) -> None:
        self._sessdata = sessdata

    @property
    def cookie(self) -> str:
        return f"SESSDATA={self._sessdata}"

    def get_json(self, url: str, params: dict | None = None, *, wbi: bool = False) -> dict:
        if params:
            url += "?" + urllib.parse.urlencode(params)
        if wbi:
            url = self._sign_wbi(url)
        req = urllib.request.Request(
            url, headers={"User-Agent": UA, "Referer": REFERER, "Cookie": self.cookie}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _sign_wbi(self, url: str) -> str:
        nav = self.get_json("https://api.bilibili.com/x/web-interface/nav")
        wbi_img = ((nav.get("data") or {}).get("wbi_img") or {})
        img_key = wbi_img.get("img_url", "").rsplit("/", 1)[-1].split(".")[0]
        sub_key = wbi_img.get("sub_url", "").rsplit("/", 1)[-1].split(".")[0]
        if not img_key or not sub_key:
            raise RuntimeError("拿不到 WBI 实时口令")
        raw = img_key + sub_key
        mixin_key = reduce(lambda s, i: s + raw[i], MIXIN_KEY_ENC_TAB, "")[:32]
        parsed = urllib.parse.urlsplit(url)
        params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        params["wts"] = int(time.time())
        # 过滤 !'()*  euro；按 key 排序后编码，空格用 %20
        clean = {
            k: "".join(c for c in str(v) if c not in "!'()*")
            for k, v in params.items()
        }
        query = "&".join(
            f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(clean[k], safe='')}"
            for k in sorted(clean)
        )
        w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, query + f"&w_rid={w_rid}", "")
        )


def _api(url: str, params: dict | None = None) -> dict:
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def login_flow() -> BiliSession:
    """扫码登录。二维码 URL 打印到终端由用户用手机 B站 App 扫；凭证不打印。"""
    gen = _api("https://passport.bilibili.com/x/passport-login/web/qrcode/generate")
    data = gen.get("data") or {}
    qr_url, qr_key = data.get("url", ""), data.get("qrcode_key", "")
    if not qr_url or not qr_key:
        raise RuntimeError("生成二维码失败")
    print("请用手机 B站 App 扫下面链接（或把它转成二维码）：")
    print(qr_url)
    print("等待扫码确认（最多 5 分钟）...")
    deadline = time.time() + 300
    poll_url = (
        "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
        f"?qrcode_key={qr_key}"
    )
    while time.time() < deadline:
        # 一次请求同时读 code 和 Set-Cookie：poll 的 cookie 随成功响应下发，
        # 二次 poll 会返回「已使用」导致丢凭证。
        req = urllib.request.Request(
            poll_url, headers={"User-Agent": UA, "Referer": REFERER}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            cookie_header = resp.headers.get("Set-Cookie", "")
            poll = json.loads(resp.read().decode("utf-8"))
        pdata = poll.get("data") or {}
        code = pdata.get("code")
        if code == 0:
            sess = re.search(r"SESSDATA=([^;\s]+)", cookie_header)
            if not sess:
                raise RuntimeError("扫码成功但没拿到 SESSDATA（凭证值不打印）")
            save_credential(sess.group(1))
            print("登录成功（凭证已 DPAPI 加密存储，明文不打印）")
            return BiliSession(sess.group(1))
        if code == 86038:
            raise RuntimeError("二维码已失效，请重新 login")
        time.sleep(2)
    raise RuntimeError("扫码超时")


def get_session(*, relogin: bool = False) -> BiliSession:
    """优先复用已存凭证，失效或 --relogin 才扫码。凭证过期由调用方 nav 校验兜底。"""
    if relogin:
        clear_credential()
    sessdata = load_credential()
    if sessdata:
        print("复用已存凭证（DPAPI 密文；--relogin 可强制重扫）")
        return BiliSession(sessdata)
    return login_flow()


def record_no_subtitle(row: dict, folder: str = "") -> None:
    """无字幕轨条目记入待转录清单，不静默丢弃（借鉴 bili2text NoSubtitle 状态）。

    Q179：同一 bvid 只留一条。dry-run 与正式落库会各跑一遍同一批视频，
    旧实现两次都追加，清单出现重复行；whisper 链路按 bvid 取待转录时
    会把同一条排两遍。写前先读已有 bvid，命中则跳过（不覆盖首次记录）。
    """
    bvid = row["bvid"]
    seen = set()
    if NO_SUB_LIST.exists():
        for line in NO_SUB_LIST.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                seen.add(json.loads(line)["bvid"])
            except (ValueError, KeyError):
                continue  # 坏行不阻塞新记录写入
    if bvid in seen:
        return
    rec = {
        "bvid": bvid, "title": row["title"], "folder": folder,
        "url": f"https://www.bilibili.com/video/{bvid}",
        "reason": row.get("reason", "无字幕轨"), "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    with NO_SUB_LIST.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def fetch_video(session: BiliSession, bvid: str) -> dict:
    view = session.get_json("https://api.bilibili.com/x/web-interface/view", {"bvid": bvid})
    if view.get("code") != 0:
        raise RuntimeError(f"{bvid} 元数据读取失败 code={view.get('code')}")
    d = view["data"]
    cid = d.get("cid")
    if not cid:
        raise RuntimeError(f"{bvid} 没有 cid")
    # 带登录态走 wbi 版 player 才有字幕列表（未登录恒空）
    player = session.get_json(
        "https://api.bilibili.com/x/player/wbi/v2",
        {"bvid": bvid, "cid": cid}, wbi=True,
    )
    sub = ((player.get("data") or {}).get("subtitle") or {})
    subs = sub.get("subtitles") or []
    if not subs:
        return {"bvid": bvid, "cid": cid, "title": d.get("title", ""),
                "author": (d.get("owner") or {}).get("name", ""),
                "desc": d.get("desc", ""), "subtitle": "", "segments": 0,
                "reason": "无字幕轨"}
    # 优先中文 AI 字幕，其次第一个
    chosen = next((s for s in subs if (s.get("lan") or "").startswith("zh")), subs[0])
    sub_url = chosen.get("subtitle_url") or ""
    if sub_url.startswith("//"):
        sub_url = "https:" + sub_url
    if not sub_url:
        return {"bvid": bvid, "cid": cid, "title": d.get("title", ""),
                "author": (d.get("owner") or {}).get("name", ""),
                "desc": d.get("desc", ""), "subtitle": "", "segments": 0,
                "reason": "字幕轨无下载地址"}
    req = urllib.request.Request(
        sub_url, headers={"User-Agent": UA, "Referer": REFERER, "Cookie": session.cookie}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    lines = [
        str(seg.get("content", "")).strip()
        for seg in (body.get("body") or [])
        if str(seg.get("content", "")).strip()
    ]
    text = "\n".join(lines)
    return {"bvid": bvid, "cid": cid, "title": d.get("title", ""),
            "author": (d.get("owner") or {}).get("name", ""),
            "desc": d.get("desc", ""), "subtitle": text, "segments": len(lines),
            "reason": ""}


def fetch_favorites(session: BiliSession, limit: int) -> list[dict]:
    """扫码一次，按收藏夹顺序拉前 limit 条视频。

    只处理 type=2（视频稿件）、attr!=1（未失效）、有 bvid 的条目；按 bvid 去重。
    凭证仍只在 session 内存，不打印不落盘。翻页间休眠控频率。
    """
    nav = session.get_json("https://api.bilibili.com/x/web-interface/nav")
    mid = (nav.get("data") or {}).get("mid")
    if not mid:
        raise RuntimeError("nav 未返回 mid，无法列收藏夹（检查扫码是否成功）")
    folders = session.get_json(
        "https://api.bilibili.com/x/v3/fav/folder/created/list-all",
        {"up_mid": mid},
    )
    if folders.get("code") != 0:
        raise RuntimeError(f"收藏夹列表读取失败 code={folders.get('code')}")
    folder_list = (folders.get("data") or {}).get("list") or []
    print(f"账号 mid={mid}，创建收藏夹 {len(folder_list)} 个")

    out: list[dict] = []
    seen: set[str] = set()
    for folder in folder_list:
        media_id = folder.get("id")          # 文档：id = mlid（完整 id），resource/list 用这个
        if not media_id:
            continue
        folder_title = str(folder.get("title") or "")
        pn = 1
        while len(out) < limit:
            time.sleep(FAV_GAP_SEC)
            page = session.get_json(
                "https://api.bilibili.com/x/v3/fav/resource/list",
                {"media_id": media_id, "pn": pn, "ps": FAV_PAGE_SIZE,
                 "platform": "web"},
            )
            if page.get("code") != 0:
                print(f"  [收藏夹「{folder_title}」] 第 {pn} 页读取失败 "
                      f"code={page.get('code')}，跳过该收藏夹")
                break
            data = page.get("data") or {}
            medias = data.get("medias") or []
            if not medias:
                break
            for m in medias:
                bvid = str(m.get("bvid") or "")
                if m.get("type") != 2 or not bvid or m.get("attr") == 1:
                    continue
                if bvid in seen:
                    continue
                seen.add(bvid)
                out.append({"bvid": bvid, "title": str(m.get("title") or ""),
                            "folder": folder_title})
                if len(out) >= limit:
                    break
            if not data.get("has_more"):
                break
            pn += 1
        if len(out) >= limit:
            break
    return out


def _title_tokens(title: str) -> list[str]:
    """标题词面：中文 2-gram + ASCII 单词，用于零成本规则闸。"""
    out: list[str] = []
    for part in re.findall(r"[A-Za-z0-9]+", title):
        if len(part) >= 2:
            out.append(part.lower())
    cjk = "".join(re.findall(r"[\u4e00-\u9fff]+", title))
    out.extend(cjk[i:i + 2] for i in range(len(cjk) - 1))
    return list(dict.fromkeys(out))


def _llm_excerpt(text: str, limit: int) -> str:
    """首尾各取一半：前段定主题，后段看承诺是否兑现。

    实测教训：只送前 1500 字时，「案件解说+教学」类视频的前半段全是案件，
    LLM 看不到后半段教学，误判成串台。首尾截取能覆盖结尾的兑现部分。
    """
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n...[中间省略]...\n" + text[-half:]


# 借鉴 claim decomposition：prompt 里引导把复合标题拆成承诺逐条对照，
# 并明确「未展开 ≠ 讲错」。但 schema 保持最简——实测 7 字段版本里
# qwen 会出现「reason 说符合、has_conflict 却填 true」的自相矛盾抖动，
# 字段越多抖动面越大。最终裁决只取 related 一个布尔值。
RELEVANCE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "related": {"type": "boolean"},
        "reason": {"type": "string"},
    },
    "required": ["related", "reason"],
}


def check_relevance(row: dict) -> tuple[bool, str]:
    """两道闸：规则先挡明显串台，拿不准才调 LLM。返回 (是否放行, 说明)。"""
    text, title = row["subtitle"], row["title"]
    if not text:
        return False, "拒收：无字幕正文"
    if len(text) < MIN_SPEECH_CHARS:
        return False, f"拒收：有效字数 {len(text)} < {MIN_SPEECH_CHARS}"
    # 段数不再硬拒：实测 50 分钟正常教程 1503 段，上限只会误伤长内容。

    tokens = _title_tokens(title)
    hits = sum(1 for t in tokens if t in text)
    ratio = hits / len(tokens) if tokens else 0.0
    rule_note = f"标题词命中 {hits}/{len(tokens)}={ratio:.2f}"

    # 词面 0 命中不再直拒：口语化短标题本就不会复述字幕用词，改由 LLM 裁决。
    if hits < MIN_TITLE_HITS:
        rule_note += "（词面 0 命中，强制送 LLM）"
    if ratio >= MAX_TITLE_RATIO:
        return True, f"规则放行：{rule_note}（强相关，跳过 LLM）"

    prompt = (
        "你是内容相关性质检员。判断字幕是否在讲这个标题承诺的内容。\n"
        "方法：先把标题拆成几条承诺（复合标题如「事件解说+详细教学」要拆开），"
        "再逐条看字幕有没有讲。只要字幕主体在讲标题的主题就判相关；\n"
        "「讲得少、只提到、有铺垫、没完全展开」都不算不相关，"
        "只有字幕明显在讲完全不同的东西（如标题是软件教程、字幕是影视台词）才判不相关。\n"
        "只判主题，不判好坏；同义改写、口语化表达算相关。不要因为字幕有重复或啰嗦就判不相关。\n\n"
        f"【标题】{title}\n"
        f"【UP主】{row['author']}\n"
        f"【字幕节选（首尾各一段，中间省略；后半段出现的教学内容也算兑现）】\n"
        f"{_llm_excerpt(text, LLM_MAX_CHARS)}\n\n"
        "输出 JSON：related 为是否相关，reason 用一句话说明。"
    )
    result = schema_llm.chat_json(
        LLM_HOST, LLM_MODEL, prompt, RELEVANCE_SCHEMA,
        num_predict=200, task="bili-subtitle-relevance-v2",
    )
    if not result:
        return False, f"拒收：{rule_note} + LLM 无输出（保守拒收，走 whisper 回退）"
    related = bool(result.get("related"))
    reason = str(result.get("reason") or "").strip()
    if not related:
        return False, f"拒收：{rule_note} + LLM 判不相关｜{reason}"
    return True, f"LLM 放行：{rule_note}｜{reason}"


def make_note(uid: str, bvid: str, title: str, author: str,
              url: str, desc: str) -> str:
    """笔记只放元信息；字幕正文绝不写进 md（见 docstring 铁律）。"""
    return "\n".join([
        "---",
        f'bvid: "{bvid}"',
        f'title: "{title.replace(chr(34), chr(39))}"',
        f'author: "{author.replace(chr(34), chr(39))}"',
        f'source_url: "{url}"',
        f'observed_at: "{datetime.now(timezone.utc).isoformat(timespec="seconds")}"',
        'source: "bilibili-subtitle"',
        'transcript_source: "bilibili_subtitle"',
        "tags: []",
        "---",
        "",
        f"# {title}",
        "",
        "## 视频描述",
        "",
        desc[:500],
        "",
        "## Source",
        "",
        url,
        "",
    ])


def ingest(row: dict, *, dry_run: bool,
           prechecked: tuple[bool, str] | None = None) -> int:
    """prechecked 供批量入口复用已算好的判定，避免同一条重复调 LLM。"""
    bvid = row["bvid"]
    ok, note = prechecked if prechecked is not None else check_relevance(row)
    print(f"[{bvid}] {row['title'][:40]}　段数={row['segments']}　"
          f"字幕 {len(row['subtitle'])} 字　→ {note}")
    if not ok:
        print("  → 门禁拒收，不落库（条目留给 whisper 链路）")
        return 0
    native_id = bvid
    uid = f"bilibili:{native_id}"
    source_url = f"https://www.bilibili.com/video/{bvid}"
    note_path = NOTE_DIR / f"{bvid}.md"
    print(f"  → 门禁通过，uid={uid}")
    if dry_run:
        print("  → dry-run：未写任何文件 or 数据库")
        return 0

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute("select 1 from items where uid=?", (uid,)).fetchone():
            print("  → 已入库，跳过（不覆盖已有摘要/纠错）")
            return 0
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        NOTE_DIR.mkdir(parents=True, exist_ok=True)
        note_path.write_text(
            make_note(uid, bvid, row["title"], row["author"], source_url, row["desc"]),
            encoding="utf-8",
        )
        conn.execute(
            """insert into items
               (uid, platform, native_id, title, author, observed_at, source_url,
                bucket, transcript_status, transcript_len, note_path, source,
                first_seen, last_seen, media_kind, image_urls, ocr_text,
                image_ocr_status, cover_url, play_urls, play_urls_at,
                keyframe_status, keep_status, keep_score, keep_reason)
               values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (uid, "bilibili", native_id, row["title"], row["author"], now,
             source_url, "未归类", "ok", len(row["subtitle"]), str(note_path),
             "bilibili-subtitle", now, now, "video", "", "", "done", "",
             "", "", "", "keep", 10, f"{USER_IMPORT_MARKER}，跳过抖音价值过滤"),
        )
        store.save_transcript(
            conn, uid=uid, native_id=native_id, text=row["subtitle"], duration=0,
            model="bilibili_subtitle", status="ok", platform="bilibili",
            halluc_status="clean",
            halluc_note="字幕文本，非 ASR 文本；相关性已过门禁，跳过幻觉检测",
        )
        conn.execute(
            """update transcripts set polished=?, polish_status='ok',
               polish_model='bilibili_subtitle',
               polish_note='字幕原文，跳过 LLM 纠错' where uid=?""",
            (row["subtitle"], uid),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        note_path.unlink(missing_ok=True)
        raise
    finally:
        conn.close()
    print(f"  → 已入库：{uid}；笔记：{note_path}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="B站字幕入库（同库 + 相关性门禁）")
    ap.add_argument("bvids", nargs="*", help="BV 号（需扫码登录；--text-file 时可省略）")
    ap.add_argument("--dry-run", action="store_true", help="只判不写，用于校准阈值")
    ap.add_argument("--text-file", default="", help="本地字幕 txt（离线校准规则闸，不登录）")
    ap.add_argument("--title", default="", help="配合 --text-file 指定标题")
    ap.add_argument("--favorites", type=int, default=0, metavar="N",
                    help="扫一次码后自动拉自己收藏夹前 N 条视频（与 BV 号二选一）")
    ap.add_argument("--relogin", action="store_true", help="忽略已存凭证，强制重新扫码")
    ap.add_argument("--logout", action="store_true", help="删除已存凭证后退出（不碰数据）")
    args = ap.parse_args()

    if args.logout:
        print("凭证已删除" if clear_credential() else "无已存凭证")
        return 0

    if args.text_file:
        text = Path(args.text_file).read_text(encoding="utf-8")
        row = {"bvid": "LOCAL", "title": args.title, "author": "", "subtitle": text,
               "segments": len([x for x in text.splitlines() if x.strip()]), "reason": ""}
        ingest(row, dry_run=True)
        return 0

    if not args.bvids and not args.favorites:
        ap.error("需要提供 BV 号、--favorites N，或用 --text-file 离线校准")
    if args.favorites < 0:
        ap.error("--favorites 必须是正整数")
    session = get_session(relogin=args.relogin)

    if args.favorites:
        targets = fetch_favorites(session, args.favorites)
        print(f"共拉到 {len(targets)} 条（已去重、跳过失效/非视频）")
        stats = {"pass": 0, "reject": 0, "nosub": 0, "fail": 0}
        for i, item in enumerate(targets, 1):
            bvid = item["bvid"]
            print(f"\n[{i}/{len(targets)}] 收藏夹「{item['folder']}」")
            try:
                row = fetch_video(session, bvid)
                if row.get("reason"):
                    stats["nosub"] += 1
                    record_no_subtitle(row, item["folder"])
                    print(f"[{bvid}] {row['title'][:40]}　→ {row['reason']}"
                          f"（已记入待转录清单，留给 whisper 链路）")
                    continue
                verdict = check_relevance(row)
                stats["pass" if verdict[0] else "reject"] += 1
                ingest(row, dry_run=args.dry_run, prechecked=verdict)
            except Exception as exc:
                stats["fail"] += 1
                print(f"[{bvid}] 失败：{type(exc).__name__}: {str(exc)[:160]}")
            time.sleep(FAV_GAP_SEC)
        mode = "dry-run（未写库）" if args.dry_run else "正式落库"
        print(f"\n=== 汇总（{mode}）==="
              f"共 {len(targets)} 条：门禁放行 {stats['pass']} / "
              f"门禁拒收 {stats['reject']} / 无字幕 {stats['nosub']} / "
              f"失败 {stats['fail']}")
        return 0

    for bvid in args.bvids:
        try:
            row = fetch_video(session, bvid)
            if row.get("reason"):
                record_no_subtitle(row)
                print(f"[{bvid}] {row['title'][:40]}　→ {row['reason']}"
                      f"（已记入待转录清单，留给 whisper 链路）")
                continue
            ingest(row, dry_run=args.dry_run)
        except Exception as exc:
            print(f"[{bvid}] 失败：{type(exc).__name__}: {str(exc)[:160]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
