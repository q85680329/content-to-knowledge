"""ima 官方 OpenAPI 客户端。

为什么不用 MCP：MCP 只能在本会话里跑，脚本没法定时。走 OpenAPI 后
上传/检索/索引都能自己跑，也能挂计划任务。

凭证来源（优先级从高到低）：
1. 环境变量 IMA_OPENAPI_CLIENTID / IMA_OPENAPI_APIKEY
2. ~/.config/ima/client_id 与 ~/.config/ima/api_key

两套接口互不相通，别混用：
- /openapi/wiki/v1  → 界面上的「知识库」标签页
- /openapi/note/v1  → 界面上的「笔记本」标签页

已知硬约束（截至 2026-12）：
- wiki 侧没有 create_folder / move / rename / delete，folder_id 只能引用已有文件夹
- 根目录的 folder_id 等于 knowledge_base_id
- add_knowledge 的 title 必须与 file_name 完全一致（含扩展名），否则显示异常
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE = "https://ima.qq.com"
WIKI = "/openapi/wiki/v1"
NOTE = "/openapi/note/v1"

CONFIG_DIR = Path.home() / ".config" / "ima"

# 项目根加进 sys.path，才能 import core.ima_target（禁碰保护）。
# 此前 ima_openapi 完全独立，现在 ensure_folder 需要查禁碰清单。
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


# ---------------------------------------------------------------- 凭证


def _read_secret(env_name: str, file_name: str) -> str:
    value = os.environ.get(env_name, "").strip()
    if value:
        return value
    path = CONFIG_DIR / file_name
    if path.exists():
        return path.read_text(encoding="utf-8").strip()
    return ""


def credentials() -> tuple[str, str]:
    return (
        _read_secret("IMA_OPENAPI_CLIENTID", "client_id"),
        _read_secret("IMA_OPENAPI_APIKEY", "api_key"),
    )


def save_credentials(client_id: str, api_key: str) -> Path:
    """存到文档推荐位置，权限收紧到仅本人可读。"""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (CONFIG_DIR / "client_id").write_text(client_id.strip(), encoding="utf-8")
    (CONFIG_DIR / "api_key").write_text(api_key.strip(), encoding="utf-8")
    try:
        CONFIG_DIR.chmod(0o700)
        (CONFIG_DIR / "client_id").chmod(0o600)
        (CONFIG_DIR / "api_key").chmod(0o600)
    except OSError:
        pass  # Windows 上 chmod 语义有限，失败不阻断
    return CONFIG_DIR


def _opener() -> urllib.request.OpenerDirector:
    """默认直连，不走环境变量里的 HTTP(S)_PROXY。

    本机环境变量指到一个本地代理，对 ima.qq.com 隧道握手返回 502，
    而直连稳定返回 200。若某天必须走代理，设 IMA_USE_PROXY=1 覆盖。
    """
    if os.environ.get("IMA_USE_PROXY") == "1":
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


_OPENER = _opener()


class ImaError(RuntimeError):
    def __init__(self, path: str, code: int | str, msg: str):
        super().__init__(f"{path} -> code={code} msg={msg}")
        self.path = path
        self.code = code
        self.msg = msg


# ---------------------------------------------------------------- 调用

# 这些错误值得重试：网络抖动、服务端瞬时错误、频率超限
RETRY_CODES = {3, 500, 502, 503, 504, -1, 200001}
MAX_ATTEMPTS = 4

# 频控退避：ima 对同一账号的调用频率有硬限制，密集连打会 200001。
# 单进程内做最小间隔节流，递归扫目录这类连续请求才不会被顶掉。
_MIN_INTERVAL = float(os.environ.get("IMA_MIN_INTERVAL", "0.4"))
_last_call_at = 0.0
_throttle_lock = threading.Lock()


def _throttle() -> None:
    global _last_call_at
    with _throttle_lock:
        now = time.monotonic()
        wait = _MIN_INTERVAL - (now - _last_call_at)
        if wait > 0:
            time.sleep(wait)
        _last_call_at = time.monotonic()


def call(path: str, body: dict[str, Any], *, timeout: int = 60) -> dict[str, Any]:
    """发一个 POST，返回 data 字段。非 0 业务码抛 ImaError。"""
    client_id, api_key = credentials()
    if not client_id or not api_key:
        raise ImaError(
            path, "credential", "缺少凭证：需要 ima-openapi-clientid 与 ima-openapi-apikey 两个值"
        )

    _throttle()

    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "ima-openapi-clientid": client_id,
        "ima-openapi-apikey": api_key,
    }

    last: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        req = urllib.request.Request(
            BASE + path, data=payload, headers=headers, method="POST"
        )
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "ignore")
                parsed = json.loads(raw)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8", "ignore")
            except OSError as read_exc:
                # 读错误响应体时连接也可能被重置，别让它变成裸异常
                last = read_exc
                if attempt < MAX_ATTEMPTS:
                    time.sleep(1.5 * attempt)
                    continue
                raise ImaError(path, "network", f"{type(read_exc).__name__}: {read_exc}") from read_exc
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                raise ImaError(path, exc.code, raw[:200]) from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
            # OSError 必须显式列出：连接在读响应阶段被重置时抛的是
            # ConnectionResetError（属 OSError，不属 URLError），
            # 漏掉它会让一次网络抖动直接打断整条链路。
            last = exc
            if attempt < MAX_ATTEMPTS:
                time.sleep(1.5 * attempt)
                continue
            raise ImaError(path, "network", f"{type(exc).__name__}: {exc}") from exc

        # 兼容 code / retcode 两种记法
        code = parsed.get("code", parsed.get("retcode", 0))
        msg = parsed.get("msg") or parsed.get("errmsg") or ""
        data = parsed.get("data") or {}

        if code == 0:
            return data

        if code in RETRY_CODES and attempt < MAX_ATTEMPTS:
            last = ImaError(path, code, msg)
            # 频控要退得久一点（按次翻倍），普通抖动 1.5s 起够了
            time.sleep(min(30.0, 5.0 * (2 ** (attempt - 1))) if code == 200001
                       else 1.5 * attempt)
            continue
        raise ImaError(path, code, msg)

    raise ImaError(path, "exhausted", str(last))


# ---------------------------------------------------------------- 知识库（wiki）


def list_addable_kb(limit: int = 20) -> list[dict[str, Any]]:
    """可写知识库。实测返回字段是 addable_knowledge_base_list，id 键叫 id。"""
    out: list[dict[str, Any]] = []
    cursor = ""
    while True:
        data = call(f"{WIKI}/get_addable_knowledge_base_list", {"cursor": cursor, "limit": limit})
        out.extend(
            data.get("addable_knowledge_base_list")
            or data.get("knowledge_base_list")
            or data.get("kb_list")
            or []
        )
        cursor = data.get("next_cursor") or ""
        if data.get("is_end", True) or not cursor:
            return out


def list_knowledge(kb_id: str, folder_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
    """列目录。limit 上限 50，超了服务端报参数非法。folder_id 留空表示根。"""
    out: list[dict[str, Any]] = []
    cursor = ""
    while True:
        body: dict[str, Any] = {"knowledge_base_id": kb_id, "cursor": cursor, "limit": min(limit, 50)}
        if folder_id:
            body["folder_id"] = folder_id
        data = call(f"{WIKI}/get_knowledge_list", body)
        out.extend(data.get("knowledge_list") or [])
        cursor = data.get("next_cursor") or ""
        if data.get("is_end", True) or not cursor or len(out) >= limit:
            return out


def check_repeated_names(kb_id: str, names: list[str], folder_id: str = "") -> dict[str, Any]:
    """上传前查重，避免同名堆积。names 最多 2000 个。

    2026-12-05 实测修正：params 必须是 ``[{"name": ...}]`` 对象数组——
    纯字符串数组服务端报 Unmarshal 错误。此前本函数因形状错误一直抛
    ImaError，且被 upload_markdown 的 try/except 静默吞掉，查重实际
    从未生效（同类名堆积 27 组的成因之一）。现返回归一化的
    {"repeat_names": [重复名...]}，并保留原始响应在 "raw"。
    """
    body: dict[str, Any] = {
        "knowledge_base_id": kb_id,
        "params": [{"name": n} for n in names[:2000]],
    }
    if folder_id:
        body["folder_id"] = folder_id
    data = call(f"{WIKI}/check_repeated_names", body)
    repeated = [
        str(r.get("name"))
        for r in (data.get("results") or [])
        if r.get("is_repeated")
    ]
    return {"repeat_names": repeated, "raw": data}


# ---------------------------------------------------------------- 文件夹
#
# 官方文档没写这三个端点，是实测打出来的（2026-12-03）：
#   create_folder      {knowledge_base_id, name, folder_id?}         -> {media_id}
#   rename_knowledge   {knowledge_base_id, media_id, name}            -> {}
#   move_knowledge     {src_knowledge_base_id, dst_knowledge_base_id,
#                       media_id, dst_folder_id}                      -> {}
#
# 四条实测到的硬约束，设计结构时必须先认：
#   1. 没有 delete。建错的文件夹删不掉，只能改名重用。
#   2. **支持多级**（2026-12-05 20:15 更正）。父参数只认 `folder_id`：
#      `parent_folder_id` / `parent_media_id` / `parent_id` / `pid` 四个名字
#      全部被忽略（建出来一律落根目录），此前「ima 只能一级夹」的结论是错的。
#      正确写法是 create_folder{knowledge_base_id, name, folder_id: 父夹id}，
#      已实测建到第三级成功。
#   3. move_knowledge 对文件夹无效（返回 220001 不支持文件夹），对文件有效。
#   4. rename_knowledge 对文件夹有效——这是唯一能把误建的夹「归位」的手段。


FOLDER_TYPE = 99


def list_folders(kb_id: str, folder_id: str = "") -> dict[str, str]:
    """列出某目录下的文件夹，返回 {名字: folder_id}。folder_id 留空表示根目录。"""
    out: dict[str, str] = {}
    for item in list_knowledge(kb_id, folder_id=folder_id, limit=50):
        if item.get("media_type") == FOLDER_TYPE:
            out[str(item.get("title"))] = str(item.get("media_id"))
    return out


def list_folder_tree(kb_id: str, root_id: str = "") -> list[dict[str, Any]]:
    """递归列出全部文件夹（含层级路径），返回按深度排序的列表。

    每项：{name, folder_id, parent_id, path, depth}。path 用 ' / ' 连接，
    便于在日志和 JSON 台账里看清真实归属（根目录的 path 就是文件夹名）。
    """
    tree: list[dict[str, Any]] = []

    def walk(parent_id: str, prefix: str, depth: int) -> None:
        if depth > 8:          # 防御：远端若出现环，别把进程挂死
            return
        for name, fid in sorted(list_folders(kb_id, parent_id).items()):
            path = f"{prefix}{name}"
            tree.append({
                "name": name,
                "folder_id": fid,
                "parent_id": parent_id,
                "path": path,
                "depth": depth,
            })
            walk(fid, f"{path} / ", depth + 1)

    walk(root_id, "", 0)
    return tree


def create_folder(kb_id: str, name: str, parent_id: str = "") -> str:
    """建文件夹，返回 folder_id。parent_id 非空则建在该夹之下（子夹）。

    同名会报 220001；parent_id 非空时同名判断的作用域是那个父夹。
    """
    body: dict[str, Any] = {"knowledge_base_id": kb_id, "name": name}
    if parent_id:
        body["folder_id"] = parent_id
    data = call(f"{WIKI}/create_folder", body)
    return str(data.get("media_id") or "")


def rename_knowledge(kb_id: str, media_id: str, name: str) -> None:
    """改名。文件和文件夹都能改——这是 ima 里唯一可逆的操作。"""
    from core.ima_target import assert_not_protected

    assert_not_protected(name)
    call(f"{WIKI}/rename_knowledge", {"knowledge_base_id": kb_id, "media_id": media_id, "name": name})


def move_knowledge(src_kb: str, media_ids: list[str] | str, dst_folder_id: str,
                   dst_kb: str = "") -> dict[str, Any]:
    """移动条目（可批量）。**必须用 infos 数组形状**——2026-12-05 实测：
    单数 media_id 会被静默忽略（返回 move_results:{} 但条目不动）；
    infos:[{"media_id":...}] 才真移。对文件/笔记有效；
    **对文件夹无效（返回 220001 不支持文件夹）**，夹只能靠 rename 归位。
    返回 {media_id: {ret_code, err_msg}}，调用方应检查 ret_code。"""
    if isinstance(media_ids, str):
        media_ids = [media_ids]
    return call(
        f"{WIKI}/move_knowledge",
        {
            "src_knowledge_base_id": src_kb,
            "dst_knowledge_base_id": dst_kb or src_kb,
            "infos": [{"media_id": m} for m in media_ids],
            "dst_folder_id": dst_folder_id,
        },
    )


def ensure_folder(kb_id: str, name: str, known: dict[str, str] | None = None,
                  parent_id: str = "") -> str:
    """有就返回，没有就建。

    known 是**同一父目录下**的 {名字: folder_id} 缓存。parent_id 非空时表示
    建子夹，此时 known 必须来自该父夹（作用域错了会误判已存在）。

    禁碰保护：名字命中用户自有资料夹（core.ima_target.PROTECTED_ROOT_FOLDERS）
    就直接抛错。ima 没有删除接口，往「工作」这类夹里写/建/移是不可逆的误伤。
    """
    from core.ima_target import assert_not_protected

    assert_not_protected(name)
    if parent_id:
        mapping = known if known is not None else list_folders(kb_id, parent_id)
        if name in mapping:
            return mapping[name]
        folder_id = create_folder(kb_id, name, parent_id)
        if known is not None:
            known[name] = folder_id
        return folder_id

    mapping = known if known is not None else list_folders(kb_id)
    if name in mapping:
        return mapping[name]
    folder_id = create_folder(kb_id, name)
    if known is not None:
        known[name] = folder_id
    return folder_id


# ---------------------------------------------------------------- 文件上传
#
# COS 直传走不通：create_media 给的是临时密钥（secret_id/secret_key/token），
# 自己按 v5 算法签 PUT，六种组合（签 host / 签 content-type / 签 token /
# hex 与 digest 两种 signKey / custom_domain）全部返回
# 403 SignatureDoesNotMatch，而服务端回显的 StringToSign 与本地完全一致。
# 结论：这条路要能用必须调 SDK，不值得。
#
# 改用「笔记当载体」——正文本来就是 markdown，笔记接口原生支持：
#   import_doc   {content_format:1, content:"# 标题\n\n正文"}  -> {note_id}
#   add_knowledge{media_type:11, note_info:{content_id}, folder_id}
# 全程 JSON，不需要 COS，也不需要 MCP。


def _split_title(text: str, fallback: str) -> tuple[str, str]:
    """ima 用正文第一行的 H1 当笔记标题。没有 H1 就补一个，否则标题会是空的。"""
    lines = text.lstrip("\ufeff").split("\n")
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("# "):
            return stripped[2:].strip(), text
        break
    title = fallback
    return title, f"# {title}\n\n{text}"


def upload_markdown(
    kb_id: str,
    local_path: str | Path,
    *,
    folder_id: str = "",
    title: str = "",
    dedupe: bool = True,
) -> str:
    """把一份 markdown 传进知识库的指定文件夹，返回知识条目 media_id。

    载体是「笔记」，因此 笔记本 标签页里也会出现同名条目——这是 ima 的机制，
    不是重复上传。dedupe=True 时先查同名，已存在就不重复添加。
    """
    path = Path(local_path)
    text = path.read_text(encoding="utf-8")
    resolved_title, payload = _split_title(text, title or path.stem)

    if dedupe:
        try:
            existing = check_repeated_names(kb_id, [resolved_title], folder_id)
            names = existing.get("repeat_names") or existing.get("repeated_names") or []
            if names:
                return ""
        except ImaError:
            pass  # 查重失败不该挡住上传

    note = call(f"{NOTE}/import_doc", {"content_format": 1, "content": payload})
    note_id = str(note.get("note_id") or "")
    if not note_id:
        raise ImaError("import_doc", "empty", "没有返回 note_id")

    # add_knowledge 的 title 必须与笔记标题完全一致，所以回查一次真实的标题
    real_title = resolved_title
    try:
        listed = call(f"{NOTE}/list_note", {"cursor": "0", "limit": 20})
        for item in listed.get("note_book_list") or []:
            if str(item.get("note_id")) == note_id:
                real_title = str(item.get("title") or resolved_title)
                break
    except ImaError:
        pass

    body: dict[str, Any] = {
        "media_type": 11,
        "title": real_title,
        "knowledge_base_id": kb_id,
        "note_info": {"content_id": note_id},
    }
    if folder_id:
        body["folder_id"] = folder_id
    added = call(f"{WIKI}/add_knowledge", body)
    return str(added.get("media_id") or "")


def add_knowledge_note(kb_id: str, title: str, content_id: str, folder_id: str = "") -> dict[str, Any]:
    """把一篇笔记挂进知识库。title 必须与笔记标题一致。"""
    body: dict[str, Any] = {
        "media_type": 11,
        "title": title,
        "knowledge_base_id": kb_id,
        "note_info": {"content_id": content_id},
    }
    if folder_id:
        body["folder_id"] = folder_id
    return call(f"{WIKI}/add_knowledge", body)


# ---------------------------------------------------------------- 文件直传（media 线）

# 笔记线（note）装不了图片，图片要走文件线（media）：
# create_media 申请预签名地址 → PUT 二进制 → add_knowledge 入库。
# 三步缺一不可，顺序也不能换。

_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".md": "text/markdown", ".txt": "text/plain", ".pdf": "application/pdf",
}

# ima 的媒体类型码。实测：传 7 上传 jpg，服务端会存成 9（图片）；
# 但这个字段**不能省**——省略直接报 220001 参数错误。
# 9=图片 7=文档 11=笔记 12=会话
_MEDIA_TYPE = {
    ".jpg": 9, ".jpeg": 9, ".png": 9, ".gif": 9, ".webp": 9, ".bmp": 9,
    ".md": 7, ".txt": 7, ".pdf": 7,
}


def _guess_type(path: Path) -> str:
    return _MIME.get(path.suffix.lower(), "application/octet-stream")


def _guess_media_type(path: Path) -> int:
    return _MEDIA_TYPE.get(path.suffix.lower(), 7)


def create_media(kb_id: str, file_name: str, file_size: int, *,
                 content_type: str = "", file_ext: str = "") -> dict[str, Any]:
    """申请媒体 id + COS 预签名直传地址。"""
    ext = file_ext or Path(file_name).suffix.lstrip(".").lower()
    body = {
        "apply_upload_mode": 1,
        "knowledge_base_id": kb_id,
        "file_name": file_name,
        "file_size": int(file_size),
        "file_ext": ext,
        "content_type": content_type or "application/octet-stream",
    }
    return call(f"{WIKI}/create_media", body)


def put_presigned(url: str, headers: dict[str, str], data: bytes) -> None:
    """把二进制 PUT 到预签名地址。

    两个坑：
    1. auth_headers 必须**原样**带全（它就是签名凭据），少一个字段就 403；
    2. Content-Length 必须等于 create_media 时报的 file_size——
       Windows 下用文本模式写会把 \\n 变成 \\r\\n，字节数对不上，COS 直接拒。
    """
    request = urllib.request.Request(url, data=data, method="PUT")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    request.add_header("Content-Length", str(len(data)))
    try:
        with _OPENER.open(request, timeout=180) as response:
            body = response.read().decode("utf-8", "ignore")
            if response.status >= 400:
                raise ImaError("cos_put", response.status, body[:300])
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "ignore")
        raise ImaError("cos_put", exc.code, raw[:300]) from exc
    except OSError as exc:          # URLError / TimeoutError / ConnectionResetError 都是它
        raise ImaError("cos_put", "network", f"{type(exc).__name__}: {exc}") from exc


def put_cos_object(cred: dict[str, Any], data: bytes) -> None:
    """把二进制 PUT 到 COS 对象存储。

    create_media 返回的不是预签名 URL，而是一组**临时凭证**
    （secret_id/secret_key/token/bucket_name/region/cos_key），
    要用官方 SDK 的 CosS3Client 带上 token 上传。

    SDK 是可选依赖：只在真正传文件时才 import，
    免得没装 qcloud_cos 的机器整个模块都用不了。
    """
    try:
        from qcloud_cos import CosConfig, CosS3Client
    except ImportError as exc:
        raise ImaError("cos_put", "missing_sdk",
                       "缺少 cos-python-sdk-v5：pip install cos-python-sdk-v5") from exc
    config = CosConfig(
        Region=str(cred.get("region") or "ap-shanghai"),
        SecretId=str(cred.get("secret_id") or ""),
        SecretKey=str(cred.get("secret_key") or ""),
        Token=str(cred.get("token") or ""),
    )
    client = CosS3Client(config)
    bucket = str(cred.get("bucket_name") or "")
    key = str(cred.get("cos_key") or "")
    if not bucket or not key:
        raise ImaError("cos_put", "empty", "凭证里缺 bucket_name 或 cos_key")
    client.put_object(Bucket=bucket, Body=data, Key=key)


def upload_file(kb_id: str, local_path: str | Path, *, folder_id: str = "",
                title: str = "", content_type: str = "", media_type: int = 0,
                file_name: str = "",
                duplicate_name_strategy: str = "DUPLICATE_NAME_STRATEGY_SAVE") -> str:
    """把一个本地文件直传进知识库，返回知识条目 media_id。

    file_name 决定 ima 里显示的标题——实测传 title 参数**无效**，
    服务端一律用 file_name。所以要让条目有可读名字，就得把名字塞进 file_name，
    而本地文件可以保持原样（create_media 的 file_name 与 COS 的 cos_key 是两回事）。

    duplicate_name_strategy 用 SAVE（保留两份）还是 REPLACE（覆盖），
    由调用方按幂等需求决定——REPLACE 在实测中不生效（会多出一条同名）。
    """
    path = Path(local_path)
    data = path.read_bytes()
    name = file_name or path.name
    media = create_media(kb_id, name, len(data),
                         content_type=content_type or _guess_type(path),
                         file_ext=Path(name).suffix.lstrip(".").lower())
    media_id = str(media.get("media_id") or "")
    if not media_id:
        raise ImaError("create_media", "empty", "没有返回 media_id")

    upload = media.get("upload_url") or {}
    url = str(upload.get("presigned_url") or "")
    if url:
        put_presigned(url, upload.get("auth_headers") or {}, data)
    else:
        cred = media.get("cos_credential") or {}
        if not cred:
            raise ImaError("create_media", "empty",
                           "既没有预签名地址也没有 cos_credential")
        put_cos_object(cred, data)

    body: dict[str, Any] = {
        "knowledge_base_id": kb_id,
        "media_id": media_id,
        "media_type": media_type or _guess_media_type(path),
        "duplicate_name_strategy": duplicate_name_strategy,
    }
    if folder_id:
        body["folder_id"] = folder_id
    added = call(f"{WIKI}/add_knowledge", body)
    return str(added.get("media_id") or media_id)


# ---------------------------------------------------------------- 笔记（note）


def list_notebook(limit: int = 20) -> list[dict[str, Any]]:
    """笔记本列表。首页 cursor 传 "0"，不是空串。"""
    out: list[dict[str, Any]] = []
    cursor = "0"
    while True:
        data = call(f"{NOTE}/list_notebook", {"cursor": cursor, "limit": min(limit, 20)})
        out.extend(data.get("note_folder_list") or data.get("folder_list") or [])
        cursor = data.get("next_cursor") or ""
        if data.get("is_end", True) or not cursor:
            return out


def import_doc(content: str, *, folder_id: str = "", folder_name: str = "") -> dict[str, Any]:
    """新建笔记。folder_name 用名字而非 ID —— 若服务端支持，可能自动建笔记本。

    这是目前唯一还没验证的「程序化建文件夹」可能性。
    """
    body: dict[str, Any] = {"content_format": 1, "content": content}
    if folder_id:
        body["folder_id"] = folder_id
    if folder_name:
        body["folder_name"] = folder_name
    return call(f"{NOTE}/import_doc", body)


def append_doc(content_id: str, content: str) -> dict[str, Any]:
    """向已有笔记追加。这是 ima 唯一真正的追加能力，知识库侧没有。"""
    return call(
        f"{NOTE}/append_doc",
        {"note_id": content_id, "content_format": 1, "content": content},
    )


# ---------------------------------------------------------------- 诊断用 CLI


def _main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    client_id, api_key = credentials()
    print(f"凭证：client_id={'有' if client_id else '缺'} api_key={'有' if api_key else '缺'}")
    if not client_id or not api_key:
        print("补齐方式：环境变量 IMA_OPENAPI_CLIENTID / IMA_OPENAPI_APIKEY，")
        print(f"或写入 {CONFIG_DIR}/client_id 与 api_key")
        return 1

    action = argv[1] if len(argv) > 1 else "whoami"
    if action == "whoami":
        kbs = list_addable_kb()
        print(f"可写知识库 {len(kbs)} 个：")
        for kb in kbs:
            print(f"  {kb.get('id') or kb.get('knowledge_base_id')}  {kb.get('name')}")
        try:
            nbs = list_notebook()
            print(f"笔记本 {len(nbs)} 个：")
            for nb in nbs:
                print(f"  {nb.get('folder_id')}  {nb.get('name')}")
        except ImaError as exc:
            print(f"笔记本列表读取失败（可能未开通 note 权限）：{exc}")
        return 0

    if action == "folders":
        kb_id = argv[2] if len(argv) > 2 else ""
        if not kb_id:
            print("用法：folders <knowledge_base_id>")
            return 2
        for name, fid in sorted(list_folders(kb_id).items()):
            print(f"  {fid}  {name}")
        return 0

    if action == "mkdir":
        kb_id, name = argv[2], argv[3]
        print(ensure_folder(kb_id, name))
        return 0

    if action == "rename":
        kb_id, media_id, name = argv[2], argv[3], argv[4]
        rename_knowledge(kb_id, media_id, name)
        print(f"已改名 → {name}")
        return 0

    if action == "test-folder-name":
        # 验证 import_doc 的 folder_name 是否会自动创建笔记本
        name = argv[2] if len(argv) > 2 else "99-测试文件夹"
        res = import_doc(f"# 文件夹探测\n\n用于验证 folder_name 是否自动创建笔记本。", folder_name=name)
        print("import_doc 返回：", json.dumps(res, ensure_ascii=False)[:300])
        nbs = list_notebook()
        hit = [nb for nb in nbs if nb.get("name") == name]
        print(f"笔记本里是否出现「{name}」：{'是' if hit else '否'}")
        if hit:
            print(json.dumps(hit[0], ensure_ascii=False))
        return 0

    print(f"未知动作：{action}（可用 whoami / test-folder-name）")
    return 2


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))
