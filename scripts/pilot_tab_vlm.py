"""谱例识别试点（方案 A）：让本地 VLM 专门读谱面，而不是只描述画面。

背景：106 条乐器/谱条目在素材卷里，谱在画面上。现有 PROMPT 只要求
「一两句话说明内容」+「读出画面文字」，对六线谱/五线谱这种符号化内容
几乎等于没读。本脚本换一个谱例专用 prompt，看 VLM（qwen3.5:9b vision）
能否抽出可检索的结构：曲名 / 谱种 / 调式拍号 / 段落 / 和弦 / 技巧。

只读：不写库、不改卷。产出 output/tab-pilot-<date>.md 供人工判读。

用法：
    python scripts/pilot_tab_vlm.py --limit 3
    python scripts/pilot_tab_vlm.py --uids douyin:xxx,douyin:yyy
"""
from __future__ import annotations

import argparse
import base64
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.forms import from_row  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MEDIA = ROOT / 'media'
DB = ROOT / 'config' / 'state' / 'catalog.sqlite3'
HOST = 'http://127.0.0.1:11434'
MODEL = 'qwen3.5:9b'
MAX_FRAMES = 4
SCENE_THRESHOLD = 0.25   # 与 generate_video_keyframes 一致

PROMPT = """这是同一个吉他/乐器教学视频的若干关键帧，画面里可能出现六线谱(TAB)、五线谱、和弦图或谱面截图。
请严格按下面 7 行输出，每行以编号加顿号开头，没有的写「未出现」，不要解释、不要加额外段落：

1、曲名：谱面或画面上出现的歌名/曲名
2、谱种：六线谱/五线谱/和弦图/简谱/无谱
3、调式拍号：如 C调4/4、G调6/8；看不清写未出现
4、段落：按出现顺序写，如 前奏→主歌→副歌→间奏→尾奏
5、和弦：能看清的和弦名按顺序列出，最多 12 个
6、技巧：推弦/滑弦/击勾弦/泛音/闷音/扫弦节奏型等
7、文字：画面其他文字原样读出，最多 6 条"""

INSTRUMENT_WORDS = (
    '吉他', '电吉他', '指弹', '尤克里里', '贝斯', '钢琴', '架子鼓', '鼓谱',
    '萨克斯', '小提琴', '二胡', '古筝', '琵琶', '口琴', '和弦', '音阶',
    'solo', 'SOLO', 'Solo', 'riff', 'Riff', 'RIFF', '扒带', '曲谱', '吉他谱',
    '前奏', '间奏', '尾奏', '弹唱', '推弦', '揉弦', '拨片', '节奏型',
)

SQL = """
  select i.*, coalesce(t.text,'') as transcript_text,
         coalesce(t.polished,'') as polished,
         coalesce(s.summary,'') as summary
  from items i
  left join transcripts t on t.uid=i.uid and t.status='ok'
  left join summaries   s on s.uid=i.uid and s.status='ok'
"""


def hit(text: str) -> bool:
    return any(w in text for w in INSTRUMENT_WORDS)


def find_video(native_id: str) -> Path | None:
    for p in (MEDIA / f'{native_id}.mp4', MEDIA / '_trash' / f'{native_id}.mp4'):
        if p.exists():
            return p
    return None


def probe_duration(video: Path) -> float:
    out = subprocess.run(
        ['ffprobe', '-v', 'quiet', '-show_entries', 'format=duration',
         '-of', 'json', str(video)],
        capture_output=True, text=True, timeout=60,
    )
    try:
        return float(json.loads(out.stdout)['format']['duration'])
    except Exception:  # noqa: BLE001
        return 0.0


def extract_frames(video: Path, out_dir: Path) -> list[Path]:
    """场景检测优先，不足则按 10/50/90% 均匀补。"""
    subprocess.run(
        ['ffmpeg', '-y', '-v', 'error', '-i', str(video),
         '-vf', f"select='gt(scene,{SCENE_THRESHOLD})',scale=720:-2",
         '-frames:v', str(MAX_FRAMES), '-vsync', 'vfr',
         str(out_dir / 'scene-%02d.jpg')],
        capture_output=True, text=True, timeout=180,
    )
    frames = sorted(out_dir.glob('scene-*.jpg'))[:MAX_FRAMES]
    if len(frames) >= 2:
        return frames
    duration = probe_duration(video)
    if duration <= 0:
        return frames
    for i, pos in enumerate((0.10, 0.50, 0.90), 1):
        ts = max(0.5, duration * pos)
        out = out_dir / f'uniform-{i:02d}.jpg'
        subprocess.run(
            ['ffmpeg', '-y', '-v', 'error', '-ss', f'{ts:.1f}', '-i', str(video),
             '-frames:v', '1', '-vf', 'scale=720:-2', '-q:v', '5', str(out)],
            capture_output=True, text=True, timeout=60,
        )
        if out.exists():
            frames.append(out)
    return frames[:MAX_FRAMES]


def load_image(path: Path) -> bytes:
    from io import BytesIO

    from PIL import Image

    image = Image.open(path).convert('RGB')
    if max(image.size) > 1024:
        ratio = 1024 / max(image.size)
        image = image.resize((int(image.width * ratio), int(image.height * ratio)))
    buf = BytesIO()
    image.save(buf, format='JPEG', quality=85)
    return buf.getvalue()


def call_vision(images: list[bytes]) -> str:
    payload = {
        'model': MODEL,
        'messages': [{
            'role': 'user',
            'content': PROMPT,
            'images': [base64.b64encode(b).decode() for b in images],
        }],
        'stream': False,
        'think': False,          # qwen3.5 必须显式关思考，否则全在思考链里
        'options': {'temperature': 0.2, 'num_predict': 400, 'num_ctx': 6144},
    }
    req = urllib.request.Request(
        f'{HOST}/api/chat',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    return ((data.get('message') or {}).get('content') or '').strip()


def pick(conn: sqlite3.Connection, limit: int, uids: list[str]) -> list[dict]:
    rows = [dict(r) for r in conn.execute(SQL)]
    want = []
    for d in rows:
        if uids and d['uid'] not in uids:
            continue
        if not uids:
            if (d.get('decision_layer') or '') != 'asset':
                continue
            if not (hit(d.get('title') or '') or hit(d.get('ocr_text') or '')):
                continue
        want.append(d)
    # 优先画面字多的（谱面真被读到一些字的，最能对比增益）
    want.sort(key=lambda d: -from_row(d).ocr_chars)
    return want[:limit]


def main() -> int:
    ap = argparse.ArgumentParser(description='谱例 VLM 识别试点')
    ap.add_argument('--limit', type=int, default=3)
    ap.add_argument('--uids', default='')
    args = ap.parse_args()
    uids = [u.strip() for u in args.uids.split(',') if u.strip()]

    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    items = pick(conn, args.limit, uids)
    print('待试点 %d 条' % len(items))

    out_md = ROOT / 'output' / f"tab-pilot-{datetime.now():%Y%m%d-%H%M}.md"
    lines = [
        f'# 谱例 VLM 识别试点（{len(items)} 条，{datetime.now():%Y-%m-%d %H:%M}）',
        '',
        f'模型 `{MODEL}`，每条约 {MAX_FRAMES} 帧（场景检测），prompt 见 scripts/pilot_tab_vlm.py。',
        '对照「原画面文字」判断：VLM 是否读出了原本读不到的谱面结构。',
        '',
    ]

    for idx, d in enumerate(items, 1):
        f = from_row(d)
        nid = str(d.get('native_id') or '')
        video = find_video(nid)
        print('\n[%d/%d] %s' % (idx, len(items), (d.get('title') or '')[:40]))

        lines.append(f'## {idx}. {d.get("title") or "(无标题)"}')
        lines.append('')
        lines.append(f'- uid `{d["uid"]}`｜形态 `{f.name}`｜口播 {f.speech_chars}'
                     f'｜原画面有效字 {f.ocr_chars}')
        if not video:
            lines.append('- ⚠️ 本地视频缺失，跳过')
            lines.append('')
            continue

        with tempfile.TemporaryDirectory() as td:
            frames = extract_frames(video, Path(td))
            if not frames:
                lines.append('- ⚠️ 抽帧为空，跳过')
                lines.append('')
                continue
            t0 = time.time()
            try:
                ans = call_vision([load_image(p) for p in frames])
            except Exception as exc:  # noqa: BLE001
                ans = f'[调用失败] {exc}'
            cost = time.time() - t0
        print('    帧 %d，VLM %.1fs' % (len(frames), cost))

        lines.append(f'- 抽帧 {len(frames)} 张，VLM 耗时 {cost:.1f}s')
        lines.append('')
        lines.append('**原画面文字**')
        lines.append('')
        lines.append('```')
        lines.append((d.get('ocr_text') or '(空)')[:600])
        lines.append('```')
        lines.append('')
        lines.append('**谱例识别结果**')
        lines.append('')
        lines.append('```')
        lines.append(ans or '(空)')
        lines.append('```')
        lines.append('')

    out_md.write_text('\n'.join(lines), encoding='utf-8')
    print('\n表：%s' % out_md)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
