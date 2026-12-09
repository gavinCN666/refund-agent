#!/usr/bin/env bash
# 把 docs/frames 里的截图合成为 README 用的 GIF。
# 两遍调色板（palettegen + paletteuse）保证文字边缘不糊。
set -e
cd "$(dirname "$0")/.."

FRAMES=docs/frames
OUT=docs/demo.gif
WIDTH=${WIDTH:-920}
FPS=${FPS:-12}

if [ ! -f "$FRAMES/frames.txt" ]; then
  echo "找不到 $FRAMES/frames.txt，请先运行：node scripts/record_demo.mjs"
  exit 1
fi

echo "合成 GIF（宽度 ${WIDTH}px）…"
ffmpeg -y -loglevel error -f concat -safe 0 -i "$FRAMES/frames.txt" \
  -vf "fps=${FPS},scale=${WIDTH}:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128:stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle" \
  -loop 0 "$OUT"

SIZE=$(du -h "$OUT" | cut -f1)
echo "完成：$OUT（$SIZE）"
if [ "$(stat -c%s "$OUT" 2>/dev/null || echo 0)" -gt 8000000 ]; then
  echo "⚠ 超过 8MB，GitHub README 加载会偏慢。可调小 WIDTH 或 FPS 重跑。"
fi
