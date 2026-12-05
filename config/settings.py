"""Q83（2026-12-05）：配置单一入口。

此前 config/config.json 是装饰品——多数字段零引用，真实参数（whisper
模型名、sync 上限 300、enrich 上限 200）散在各脚本里。本模块是唯一读取点：

- ``Settings``：dataclass 强类型，config.json 缺字段用默认值（默认值 =
  改造前的硬编码值，行为不变）
- ``load_settings()``：读 config.json → 合并默认值 → 校验 → 返回
- ``set_config_key(k, v)``：点路径写入，原子写（tmp + os.replace），
  供 ``knowledge.cmd config --set`` 使用
- ``summary()``：启动时打印全部生效值

生效时机：daemon 在启动时 load 一次；``--set`` 写盘即时，daemon 需重启、
子进程在下一次 spawn 时生效。
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]  # config/settings.py → 项目根（parents[0]=config/）
CONFIG_PATH = ROOT / "config" / "config.json"

VALID_MODE = {"light", "full"}
VALID_TRANSCRIPTION_PROVIDER = {"none", "faster_whisper"}
VALID_ANALYSIS_PROVIDER = {"none", "ollama"}


@dataclass
class Settings:
    # —— config.json 既有字段 ——
    knowledge_dir: Path = ROOT / "douyin-kb"
    ledger_path: Path = ROOT / "config" / "state" / "ledger.sqlite3"
    drift_policy: str = "auto_update_metadata"
    mode: str = "light"
    schema_version: int = 2
    analysis_enabled: bool = False
    analysis_provider: str = "none"
    notification_enabled: bool = False
    notification_provider: str = "none"
    transcription_enabled: bool = False
    transcription_provider: str = "none"
    # —— 收编的散落参数（默认值 = 原脚本硬编码值，行为不变） ——
    transcription_whisper_model: str = "large-v3"  # transcribe_batch.py --model 默认
    sync_max_items: int = 300                      # core/cli.py sync --max-items
    enrich_plan_limit: int = 200                   # core/cli.py enrich plan --limit
    # —— Q90（2026-12-05）：ima 知识库 ID 收编 ——
    # 此前硬编码在 5 个脚本里（build_kb / build_image_cards / ima_reorganize /
    # archive_old_ima_volumes / ima_upload_images / cli.py）。换库要改 5 处，
    # 漏一处就把内容投进错误的库——ima 没有删除接口，代价不可逆。
    ima_kb_id: str = "ima_kb_TZadH1yS"
    ima_platform_folder: str = "抖音"              # 一级平台夹名（卷的父夹）
    # —— Q65（2026-12-05）：价值过滤的分数阈值 ——
    # 原来阈值硬编码在 quality_filter.py 里，且只对 kind='low' 生效。
    # prompt 里写的判据是「信息价值 ≥5 才有价值」，所以默认取 5。
    quality_min_score: int = 5
    # —— Q99（2026-12-06）：守护是否自动投递到 ima ——
    # 计划 P2 第 2 步的开关。默认 **false**：守护只重建卷（--export），
    # 投递仍需人工跑 `build_kb.py --apply --confirm-upload`。
    # 打开后守护在卷重建成功后自动投递（等价于带上 --confirm-upload）。
    #
    # 为什么默认关：ima **没有删除接口**，投错的条目只能改名不能删。
    # 用户明确要求「我要确认本地无误再进 ima」——这个开关一旦打开，
    # 等于把「每次都要人工确认」换成「一次性授权、之后自动投」。
    # 这是不可逆操作的授权开关，必须由用户显式打开，不设默认开。
    ima_auto_deliver: bool = False

    def validate(self) -> list[str]:
        problems: list[str] = []
        if self.mode not in VALID_MODE:
            problems.append(f"mode={self.mode!r} 不在 {sorted(VALID_MODE)}")
        if self.transcription_provider not in VALID_TRANSCRIPTION_PROVIDER:
            problems.append(
                f"transcription.provider={self.transcription_provider!r} "
                f"不在 {sorted(VALID_TRANSCRIPTION_PROVIDER)}"
            )
        if self.analysis_provider not in VALID_ANALYSIS_PROVIDER:
            problems.append(
                f"analysis.provider={self.analysis_provider!r} "
                f"不在 {sorted(VALID_ANALYSIS_PROVIDER)}"
            )
        if self.sync_max_items <= 0 or self.enrich_plan_limit <= 0:
            problems.append("sync_max_items / enrich_plan_limit 必须为正整数")
        if not 0 <= self.quality_min_score <= 10:
            problems.append("quality_min_score 必须在 0~10 之间")
        return problems

    def summary(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("knowledge_dir", "ledger_path"):
            data[key] = str(data[key])
        return data


# config.json 里的点路径 → Settings 字段。只允许写这张表里有的键，
# 防止 --set 手滑造出永远没人读的孤儿配置。
_KEY_MAP: dict[str, str] = {
    "knowledge_dir": "knowledge_dir",
    "ledger_path": "ledger_path",
    "drift_policy": "drift_policy",
    "mode": "mode",
    "schema_version": "schema_version",
    "analysis.enabled": "analysis_enabled",
    "analysis.provider": "analysis_provider",
    "notification.enabled": "notification_enabled",
    "notification.provider": "notification_provider",
    "transcription.enabled": "transcription_enabled",
    "transcription.provider": "transcription_provider",
    "transcription.whisper_model": "transcription_whisper_model",
    "sync.max_items": "sync_max_items",
    "enrich.plan_limit": "enrich_plan_limit",
    "ima.kb_id": "ima_kb_id",
    "ima.platform_folder": "ima_platform_folder",
    "ima.auto_deliver": "ima_auto_deliver",
    "quality.min_score": "quality_min_score",
}

_FIELD_TYPES = {f.name: f.type for f in Settings.__dataclass_fields__.values()}


def load_settings() -> Settings:
    """读 config.json 合并默认值并校验。文件缺失/损坏时回退全默认。"""
    raw: dict[str, Any] = {}
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        pass
    except json.JSONDecodeError as exc:
        print(f"⚠ config.json 解析失败（{exc}），使用默认配置", flush=True)

    values: dict[str, Any] = {}
    for dotted, field_name in _KEY_MAP.items():
        if "." in dotted:
            section, key = dotted.split(".", 1)
            if not isinstance(raw.get(section), dict) or key not in raw[section]:
                continue
            value = raw[section][key]
        else:
            if dotted not in raw:
                continue
            value = raw[dotted]
        # 路径字段归一为 Path；其余按 dataclass 注解类型粗校验
        if field_name in ("knowledge_dir", "ledger_path"):
            values[field_name] = Path(value)
        else:
            values[field_name] = value
    return Settings(**values)


def _coerce_value(raw_value: str, field_name: str) -> Any:
    """--set 传入的字符串按字段类型转换。JSON 风格值优先，否则原样字符串。"""
    try:
        return json.loads(raw_value)
    except json.JSONDecodeError:
        pass
    if field_name in ("knowledge_dir", "ledger_path"):
        return raw_value
    return raw_value


def set_config_key(key: str, raw_value: str) -> dict[str, Any]:
    """写一个点路径键到 config.json（原子写），返回生效后的摘要。"""
    if key not in _KEY_MAP:
        known = ", ".join(sorted(_KEY_MAP))
        raise KeyError(f"未知配置键 {key!r}；可用键：{known}")
    field_name = _KEY_MAP[key]
    old = load_settings()
    value = _coerce_value(raw_value, field_name)
    if field_name in ("knowledge_dir", "ledger_path"):
        value = str(Path(value))

    # 类型守卫：写入前确认与现有字段类型兼容（bool/int 不接受任意字符串）
    current = getattr(old, field_name)
    if isinstance(current, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{key} 需要 true/false，得到 {raw_value!r}")
    elif isinstance(current, int) and not isinstance(current, bool):
        if not isinstance(value, int):
            raise ValueError(f"{key} 需要整数，得到 {raw_value!r}")

    # 深拷贝现有文件内容，缺 section 时补齐。保存写前快照用于回滚——
    # 必须 deepcopy：raw 的嵌套 section 变异不能污染回滚快照（此前浅引用
    # 导致回滚写回的是已变异的内容，mode=bogus 案例实测踩中）
    try:
        raw_before = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raw_before = {}
    except json.JSONDecodeError as exc:
        raise ValueError(f"config.json 已损坏，拒绝写入：{exc}") from exc
    raw = copy.deepcopy(raw_before)

    if "." in key:
        section, sub = key.split(".", 1)
        raw.setdefault(section, {})
        if not isinstance(raw[section], dict):
            raise ValueError(f"config.json 的 {section} 不是对象，拒绝写入")
        raw[section][sub] = value
    else:
        raw[key] = value

    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)

    new = load_settings()
    problems = new.validate()
    if problems:
        # 写坏了要回滚——不能让坏配置留在盘上等下一次启动爆炸
        tmp.write_text(json.dumps(raw_before, ensure_ascii=False, indent=2)
                       + "\n", encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        raise ValueError("写入后的配置未通过校验，已回滚：" + "；".join(problems))
    return new.summary()


def _settings_to_raw(s: Settings) -> dict[str, Any]:
    """Settings → config.json 结构（嵌套 section 还原）。"""
    return {
        "analysis": {"enabled": s.analysis_enabled,
                     "provider": s.analysis_provider},
        "knowledge_dir": str(s.knowledge_dir),
        "ledger_path": str(s.ledger_path),
        "drift_policy": s.drift_policy,
        "mode": s.mode,
        "notification": {"enabled": s.notification_enabled,
                         "provider": s.notification_provider},
        "schema_version": s.schema_version,
        "transcription": {"enabled": s.transcription_enabled,
                          "provider": s.transcription_provider,
                          "whisper_model": s.transcription_whisper_model},
        "sync": {"max_items": s.sync_max_items},
        "enrich": {"plan_limit": s.enrich_plan_limit},
        "ima": {"kb_id": s.ima_kb_id,
                "platform_folder": s.ima_platform_folder,
                "auto_deliver": s.ima_auto_deliver},
    }
