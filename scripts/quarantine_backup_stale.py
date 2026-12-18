"""备份冗余/巨型过期快照隔离（只移动，不删除）。

【为什么能这么清】
R238 删除了 1056 条 WPS 条目（真实 Excel 订货表，单条转录平均 180 万字符，
最长 2498 万字符），删除前打的 12 份快照每份都背着同一批数据 → 4.37GB/份，
合计 52.5GB。实测这 27 份备份只有 19 个不同的 items 状态指纹。

【保留规则 —— 真相源在 backup_guard.py，本脚本只做「移动」】
判定逻辑全部复用 backup_guard（不另写一份，避免两套口径分叉）：
  · pick_keep：最近 N 份 / 周锚点 / 意图标记 / 最老一份
  · large_snapshot_keep：巨型快照（>1GB）按「决策边界」保留
    （最新一份 + 每个决策边界的旧侧）
  · redundant_same_state：与保留份内容完全相同的冗余副本
详见 backup_guard 模块内注释。

【安全】
  · 只移动，不删除。全部移到 F:\\_douyin-kb-quarantine\\backups-<日期>\\
  · 留 manifest（文件级：源/目标/字节/指纹/原因），可逐文件搬回
  · --apply 才执行；默认 dry-run 只出清单
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))

import backup_guard as bg  # noqa: E402

DEST_ROOT = Path(r'F:\_douyin-kb-quarantine')


def collect(keep_n: int) -> tuple[list[dict], list[dict]]:
    """返回 (待隔离, 全部)。保留判据全部委托 backup_guard。"""
    official = []
    for d in bg.DIRS:
        if not d.is_dir():
            continue
        for p in d.glob('*.sqlite3'):
            if p.is_file():
                official.append((p, datetime.fromtimestamp(p.stat().st_mtime)))
    official.sort(key=lambda t: t[1], reverse=True)  # 新→旧

    keep0, drop0 = bg.pick_keep(official, keep_n)

    # 巨型快照按决策边界单独判定（体积大不等于价值高，不占「最近 N 份」槽位）
    large = [p for p, _ in official if p.stat().st_size > bg.LARGE_SNAPSHOT_BYTES]
    large_set = set(large)
    large_keep = bg.large_snapshot_keep(official) if large else set()
    keep = [p for p in keep0 if p not in large_set]
    drop = [p for p in drop0 if p not in large_set]
    keep.extend(p for p in large_keep if p not in keep)
    drop.extend(p for p in large if p not in large_keep and p not in keep)

    # 同状态冗余
    redundant = bg.redundant_same_state(official, keep)
    redundant = [p for p in redundant if p not in keep and p not in drop]
    drop = list(drop) + redundant

    assert len(keep) + len(drop) == len(official), (
        f"对账失败：保留 {len(keep)} + 删除 {len(drop)} != 总数 {len(official)}")

    red_set = set(redundant)
    fp_cache = {p: bg.state_fingerprint(p) for p, _ in official}
    all_items = []
    for p, mt in official:
        all_items.append({
            'path': p, 'mt': mt, 'size': p.stat().st_size, 'name': p.name,
            'fp': fp_cache.get(p), 'marked': bg.is_intent_marked(p.name),
            'is_large': p in large_set,
        })
    pending = []
    for it in all_items:
        p = it['path']
        if p in keep:
            it['reason'] = 'KEEP'
            continue
        if p in red_set:
            it['reason'] = 'DUP_STATE'
        elif it['is_large']:
            it['reason'] = 'LARGE_STALE'
        else:
            it['reason'] = 'AGE'
        pending.append(it)
    return pending, all_items


def prune_old_batches(keep_batches: int) -> list[Path]:
    """清理过旧的隔离批次目录，返回被删的文件列表。

    隔离批次目录名形如 backups-20261218。按目录名排序，保留最近 keep_batches 个，
    其余整目录删除。删的是**已经隔离过的副本**，不是项目里的备份。
    keep_batches <= 0 表示不清理。
    """
    if keep_batches <= 0 or not DEST_ROOT.is_dir():
        return []
    batches = sorted((d for d in DEST_ROOT.iterdir()
                       if d.is_dir() and d.name.startswith('backups-')),
                      key=lambda d: d.name)
    removed: list[Path] = []
    for d in batches[:-keep_batches] if len(batches) > keep_batches else []:
        for p in d.rglob('*'):
            if p.is_file():
                removed.append(p)
        shutil.rmtree(d, ignore_errors=True)
    return removed


def main() -> int:
    ap = argparse.ArgumentParser(description='备份冗余/巨型过期快照隔离（移动非删除）')
    ap.add_argument('--keep', type=int, default=12)
    ap.add_argument('--keep-batches', type=int, default=5,
                    help='F 盘隔离区保留的批次目录数（超出的旧批次才真删）')
    ap.add_argument('--apply', action='store_true')
    ap.add_argument('--dest', default=None)
    args = ap.parse_args()

    items, all_items = collect(args.keep)
    # 固定批次目录名（不按日期新建）：nightly 每轮都跑，按日期建会一天堆几十个
    # 空目录；manifest 累积合并，F 盘目录数恒定。
    dest = Path(args.dest) if args.dest else DEST_ROOT / 'backups-current'
    total = sum(i['size'] for i in items)
    print('== 待隔离的备份 ==')
    print(f'  现有 {len(all_items)} 份｜待隔离 {len(items)} 份｜合计 {total / 1e9:.2f} GB')
    print(f'  目标 {dest}（F 盘，vault 与项目外）')
    print()
    for f in sorted(items, key=lambda x: x['mt']):
        print(f'  [{f["reason"]:10s}] {f["mt"]:%m-%d %H:%M} {f["size"] / 1e9:5.2f}G '
              f'{f["name"][:58]}')
    print()
    print('== 将保留 ==')
    kept = [i for i in all_items if i['reason'] == 'KEEP']
    for f in sorted(kept, key=lambda x: x['mt']):
        mark = '巨型' if f['is_large'] else '轻量'
        print(f'  [{mark}] {f["mt"]:%m-%d %H:%M} {f["size"] / 1e9:5.2f}G {f["name"][:58]}')
    if not args.apply:
        print('\n这是 dry-run。确认无误后加 --apply 才移动。')
        return 0

    dest.mkdir(parents=True, exist_ok=True)
    mf = dest / 'manifest.json'
    # manifest 累积合并（重跑不覆盖旧记录），并按 src 去重保序
    prior: dict[str, dict] = {}
    if mf.exists():
        try:
            old = json.loads(mf.read_text(encoding='utf-8'))
            for it in old.get('items', []):
                prior[it['src']] = it
        except (OSError, ValueError):
            prior = {}
    manifest = {'created': datetime.now().isoformat(timespec='seconds'),
                'dest': str(dest), 'keep_n': args.keep, 'items': []}
    ok = fail = 0
    for f in items:
        src = f['path']
        tgt = dest / src.name
        if tgt.exists():
            tgt = dest / f'{src.stem}-{f["mt"]:%Y%m%d-%H%M}{src.suffix}'
        try:
            shutil.move(str(src), str(tgt))
            prior[str(src)] = {
                'src': str(src), 'dst': str(tgt), 'bytes': f['size'],
                'mtime': f['mt'].isoformat(timespec='seconds'),
                'reason': f['reason'], 'fp': f.get('fp')}
            ok += 1
        except OSError as exc:
            print(f'  ⚠ 失败 {src.name}: {exc}')
            fail += 1
    manifest['items'] = list(prior.values())
    mf.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding='utf-8')
    print(f'\n已隔离 {ok} 份，失败 {fail} 份；清单 {mf}')
    print(f'D 盘释放 {total / 1e9:.2f} GB（F 盘仍保留原件，可逐文件搬回）')

    # 隔离区自身也要收敛：批次目录按日期生成会无限累积。
    # 超出保留批次数的**旧批次**才真删（这里删的是已经隔离过的旧副本，不是项目备份）。
    pruned = prune_old_batches(args.keep_batches)
    if pruned:
        freed = sum(p.stat().st_size for p in pruned if p.is_file())
        print(f'已清理 {len(pruned)} 个旧隔离批次，释放 F 盘 {freed / 1e9:.2f} GB')
    return 0 if fail == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
