"""统一编目与死信层。

设计原则：
- 知识库里的 .md 是唯一真相源；本层只是**可随时重建的派生索引**。
- 主键统一为 ``platform:native_id``，抖音只是其中一个 platform。
- 死信表记录跨平台的「待人工裁决」条目，避免单条脏数据阻断整批。

``core.cli`` 故意不在这里导入，避免 ``python -m core.cli`` 触发重复导入告警。
"""

from . import catalog, store

__all__ = ["catalog", "store"]
