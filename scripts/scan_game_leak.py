"""扫描「高特异玩法词」漏网条目——这些词在非游戏内容里几乎不出现。

背景
----
游戏内容已按 R12/R13 清库（`core/game_filter.py` + `apply_game_filter.py`）。
但规则有边界：分类器判不出 game 领域、且标题不含已知作品名时，
游戏攻略可能整条漏掉（实测 681「FM24 完全新手指南」就是这样漏的）。

所以这个脚本是**兜底扫描**：只用「只有游戏攻略才会出现的词」找漏网，
不依赖分类器、不依赖作品名表。

为什么用窄词表
--------------
第一版用宽泛语境词（攻略/玩法/福利/新手/技巧）扫，误召回 56 条——
旅游攻略、护肤攻略、吉他教程、AI「白嫖」全被捞进来，全是人要看一遍。

第二版换成高特异词表（抽卡/卡池/阵容/羁绊/心法/配枪/阵型/喜加一…），
非游戏内容几乎不会出现，误召回降到个位数，且剩下的都能一眼看出是误报。

已知误报（不用管）
------------------
- 「国家队/前锋/射手/进球/阵型」→ 真实**足球**内容（属「体育与竞技」分类，
  不在电子游戏范畴）；若将来要连足球攻略一起排除，把这些词从本表移走即可。
- 「抽卡/卡池/白嫖」→ AI 工具文案里的比喻用词。
- 「微调」→ AI 的 fine-tuning（微调大模型），是真技术术语。

只读，不改库。发现真漏网后走 `scripts/apply_game_filter.py --apply` 排除。
"""
import sqlite3
import sys

sys.path.insert(0, "D:/douyin-knowledge")
sys.path.insert(0, "D:/douyin-knowledge/scripts")

from core.game_filter import score
from core.textutil import extract_tags
from core import store  # noqa: E402  进卷口径唯一来源（A17）

# 高特异性：非游戏内容里几乎不出现
HOT = (
    # 抽卡 / 养成
    "抽卡", "卡池", "羁绊", "心法", "武学", "奇术", "铭牌", "通行证", "战令",
    "开荒", "配枪", "枪配", "刷枪", "微调", "霰弹枪", "突击步枪", "冲锋枪",
    "狙击枪", "弹匣", "压枪", "无后座力", "灵敏度", "落地成盒",
    # 阵容 / 足球游戏
    "阵型", "战术板", "守门", "点球", "任意球", "角球", "国家队", "经理模式",
    "外援", "射手", "前锋", "后卫", "进球",
    # 折扣 / 福利
    "喜加一", "白嫖", "兑换码", "兑换口令", "游戏选项", "游戏设置",
)

DB = "D:/douyin-knowledge/config/state/catalog.sqlite3"
conn = sqlite3.connect(DB, timeout=30)
conn.row_factory = sqlite3.Row

rows = conn.execute(
    "select i.seq, i.title, i.media_kind, t.text as body, t.polished "
    "from items i left join transcripts t on t.uid = i.uid "
    "where " + store.in_volume_where('i')
).fetchall()

found = []
for r in rows:
    title = r["title"] or ""
    body = r["polished"] or r["body"] or ""
    blob = title + " " + body
    hits = [w for w in HOT if w in blob]
    if len(hits) < 2:
        continue
    tags = extract_tags(title)
    s = score(title, tags, body)
    found.append((r["seq"], title, hits, s["tech"], s["game"]))

print(f"在库 {len(rows)} 条，高特异玩法词命中 ≥2 的 {len(found)} 条\n")
for seq, title, hits, tech, game in sorted(found, key=lambda x: x[3]):
    flag = "★漏网" if tech <= 2 else (" 边界" if tech < game else " 技术")
    print(f"  {flag} {seq:>5} tech={tech:>2} game={game:>2} "
          f"{'、'.join(hits[:5]):<28} {title[:48]}")
conn.close()
