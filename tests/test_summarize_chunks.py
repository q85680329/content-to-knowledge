"""P0 12-16：摘要分块对超长 WPS 表格的 400 卡死修复回归测试。

根因：WPS 表格行是 6.5 万字无句号单句 → split_chunks 切不开 →
整句塞进 ollama（num_ctx=8192）→ HTTP 400 → 守护连续 3 条失败退出 →
1056 条报表摘要全线卡死。修复=超长句硬切兜底 + 病态长文档块数封顶。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.summarize_batch import (  # noqa: E402
    MAX_CHUNK_CHARS,
    MAX_SUMMARY_CHUNKS,
    _hard_split,
    _limit_chunks,
    split_chunks,
)


def _strip_overlap(chunks: list[str]) -> str:
    """把带重叠的块拼回原文：逐块剥掉与前一块尾部重复的前缀。

    【P10】overlap 让相邻块共享一段内容，拼接时要去掉重复的那段，
    才能还原成原文（不丢字的不变量）。
    """
    if not chunks:
        return ""
    out = [chunks[0]]
    for prev, cur in zip(chunks, chunks[1:]):
        # 找 prev 后缀与 cur 前缀的最长重叠
        max_ov = min(len(prev), len(cur))
        ov = 0
        for k in range(max_ov, 0, -1):
            if prev.endswith(cur[:k]):
                ov = k
                break
        out.append(cur[ov:])
    return "".join(out)


def test_no_period_long_table_line_is_hard_split():
    """无句号超长表格行必须被切成 ≤size 的块（不再整句塞模型）。

    【P10 12-17】块间加了 overlap（跨块句子不丢上下文），所以拼接不再
    逐字等于原文——不变量改成「去掉相邻块的重叠部分后能还原原文」
    （重叠是重复，不是丢字）。
    """
    size = 4500
    line = "| " + " ".join(f"{i:06d}" for i in range(30000)) + " |"  # ~21万字单行
    assert len(line) > size
    chunks = split_chunks(line, size)
    assert len(chunks) > 1
    assert max(len(c) for c in chunks) <= size
    assert _strip_overlap(chunks) == line, "硬切不得丢字"


def test_hard_split_prefers_cell_boundary():
    """硬切优先在空格/竖线/tab 断，不把一个数字劈成两半。"""
    size = 100
    sentence = " ".join(f"{i:03d}" for i in range(80))  # 每个 token 3 位数字+空格
    parts = _hard_split(sentence, size)
    assert max(len(p) for p in parts) <= size
    assert _strip_overlap(parts) == sentence
    # 每块边界应落在空格处（而非数字中间）——除最后一块
    for p in parts[:-1]:
        assert p.endswith(" "), f"块边界切在数字中间: {p[-12:]!r}"


def test_chunk_cap_keeps_first_and_last():
    """块数封顶保留首尾，中间均匀采样。"""
    chunks = [f"段{i}" for i in range(1000)]
    limited = _limit_chunks(chunks, cap=10)
    assert len(limited) == 10
    assert limited[0] == chunks[0]
    assert limited[-1] == chunks[-1]
    assert len(set(limited)) == 10, "采样不应重复"


def test_normal_doc_unaffected_by_cap():
    """正常文档块数 ≤ 上限时零影响。"""
    chunks = [f"段{i}" for i in range(30)]
    assert _limit_chunks(chunks) == chunks


def test_chunk_never_exceeds_model_ctx():
    """即使调用方传超大 size，也受 MAX_CHUNK_CHARS 硬约束（防 400）。"""
    text = "数据" * 50000  # 10 万字无标点
    chunks = split_chunks(text, 50000)  # 故意传超大 size
    assert max(len(c) for c in chunks) <= MAX_CHUNK_CHARS
    assert len(chunks) > 1


def test_real_wps_table_shape():
    """生产真实形态：6.5 万字表格行（空格分隔数字）必须切开。"""
    line = "### Sheet: 订货统计\n" + " ".join(f"{i:08d}" for i in range(8000))
    chunks = split_chunks(line, 4500)
    assert len(chunks) > 1
    assert max(len(c) for c in chunks) <= 4500
    assert _strip_overlap(chunks) == line


def test_strip_overlap_helper():
    """_strip_overlap 本身的行为：相邻块去掉重叠后能还原原文。"""
    a = "0123456789"
    b = "56789abcdef"
    assert _strip_overlap([a, b]) == a + "abcdef"


def test_hard_split_overlap_preserves_context():
    """【P10】块间保留 overlap：下一块开头是上一块结尾的重复。

    跨块句子被拦腰截断会让 map 阶段丢实体——重叠部分让后半句在前一块
    末尾已见、后一块开头再完整出现。
    """
    sentence = "".join(f"{i:04d}" for i in range(60))  # 240 字无分隔
    parts = _hard_split(sentence, 100)
    assert len(parts) > 1
    # 相邻块有重叠：前一块的尾部出现在后一块的开头
    # （overlap = min(overlap, 块长//2)，块长 100 → 回退 50）
    assert parts[0][-20:] in parts[1]
    # 块数不因 overlap 暴涨：每轮至少推进半块
    assert len(parts) <= 4


def test_hard_split_no_overlap_when_zero():
    """overlap=0 时退化为无重叠的纯硬切（拼接逐字等于原文）。"""
    sentence = "".join(f"{i:04d}" for i in range(60))
    parts = _hard_split(sentence, 100, overlap=0)
    assert "".join(parts) == sentence


def test_summary_chunk_cap_constant():
    """封顶常量存在且合理（防它被误改成几千导致调用爆炸）。"""
    assert 10 <= MAX_SUMMARY_CHUNKS <= 100
