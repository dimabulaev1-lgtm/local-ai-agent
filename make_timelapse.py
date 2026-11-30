#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Собирает таймлапс из кадров, которые сохранил gui_client.py.

Кадры лежат в frames/session-.../001.png, 002.png ... рядом manifest.jsonl.
Длительность каждого кадра берётся из манифеста, поэтому паузы ожидания
модели сжимаются, а не выкидываются: видно, что агент думал долго, но
видео не превращается в 83 минуты мигающего курсора.

  python make_timelapse.py                     # последняя сессия
  python make_timelapse.py frames/session-...  # конкретная сессия
  python make_timelapse.py --speed 8           # ускорить в 8 раз
  python make_timelapse.py --webp              # без ffmpeg, анимированный WebP
"""

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys

MAX_HOLD = 4.0     # потолок на один кадр после ускорения, сек
MIN_HOLD = 0.08    # пол, иначе кадры пролетят незаметно


def latest_session(root="frames"):
    dirs = sorted(glob.glob(os.path.join(root, "session-*")))
    if not dirs:
        sys.exit("нет папок frames/session-* — сначала запиши кадры: gui_client.py --record-only")
    return dirs[-1]


def load_manifest(session_dir):
    path = os.path.join(session_dir, "manifest.jsonl")
    if not os.path.exists(path):
        sys.exit("нет манифеста: %s" % path)
    entries = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except Exception:
                continue
    if not entries:
        sys.exit("манифест пуст: %s" % path)
    return entries


def build_timeline(entries, speed):
    """(файл, сколько секунд держать) с учётом ускорения."""
    timeline = []
    for i, entry in enumerate(entries):
        if i + 1 < len(entries):
            hold = entries[i + 1]["t"] - entry["t"]
        else:
            hold = 1.0
        hold = hold / max(speed, 0.1)
        timeline.append((entry["file"], max(MIN_HOLD, min(MAX_HOLD, hold))))
    source = entries[-1]["t"] if len(entries) > 1 else 0.0
    return timeline, source


def with_ffmpeg(session_dir, timeline, out_path):
    concat = os.path.join(session_dir, "timelapse.txt")
    with open(concat, "w", encoding="utf-8") as fh:
        for name, hold in timeline:
            full = os.path.join(session_dir, name).replace("\\", "/")
            fh.write("file '%s'\n" % full)
            fh.write("duration %.3f\n" % hold)
        last = os.path.join(session_dir, timeline[-1][0]).replace("\\", "/")
        fh.write("file '%s'\n" % last)

    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", concat,
        "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p",
        "-r", "25", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        out_path,
    ]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def with_pillow(session_dir, timeline, out_path):
    from PIL import Image

    frames = []
    for name, _ in timeline:
        image = Image.open(os.path.join(session_dir, name)).convert("RGB")
        if image.width > 960:
            image = image.resize((960, int(image.height * 960 / float(image.width))))
        frames.append(image)

    durations = [max(20, int(hold * 1000)) for _, hold in timeline]
    frames[0].save(
        out_path,
        save_all=True,
        append_images=frames[1:],
        duration=durations,
        loop=0,
        quality=80,
        method=4,
    )


def main():
    parser = argparse.ArgumentParser(description="Сборка таймлапса из кадров")
    parser.add_argument("session", nargs="?", help="папка сессии (по умолчанию последняя)")
    parser.add_argument("--speed", type=float, default=6.0, help="ускорение, по умолчанию 6")
    parser.add_argument("--webp", action="store_true", help="собрать WebP, не вызывать ffmpeg")
    parser.add_argument("--out", help="имя выходного файла")
    args = parser.parse_args()

    session_dir = args.session or latest_session()
    entries = load_manifest(session_dir)
    timeline, source = build_timeline(entries, args.speed)

    have_ffmpeg = shutil.which("ffmpeg") is not None
    if args.webp or not have_ffmpeg:
        if not args.webp:
            print("⚠️  ffmpeg не найден — собираю WebP")
        out_path = args.out or os.path.join(session_dir, "timelapse.webp")
        with_pillow(session_dir, timeline, out_path)
    else:
        out_path = args.out or os.path.join(session_dir, "timelapse.mp4")
        with_ffmpeg(session_dir, timeline, out_path)

    played = sum(hold for _, hold in timeline)
    size_mb = os.path.getsize(out_path) / (1024.0 * 1024.0)
    print("кадров: %d" % len(timeline))
    print("исходная длительность: %.1f мин" % (source / 60.0))
    print("после ускорения x%.0f: %.1f с" % (args.speed, played))
    print("файл: %s (%.1f МБ)" % (out_path, size_mb))


if __name__ == "__main__":
    main()
