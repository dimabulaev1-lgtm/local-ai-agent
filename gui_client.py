#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Клиент GUI-режима: снимает экран, выполняет действия модели и сохраняет
кадры только по этим действиям — 001.png, 002.png ... (пара before/after).

Что нового по сравнению с ai.py:
  * кадры пишутся на диск ТОЛЬКО когда ИИ действует: что он видел перед
    действием и что получилось после. Ожидание ответа модели не забивает
    папку одинаковыми PNG (frames/<сессия>/001.png + manifest.jsonl);
  * захват экрана идёт своим таймером и не ждёт ответа модели, поэтому
    модель всегда получает последний кадр, а не тот, что был до ожидания;
  * keepalive не блокирует цикл на 20 секунд;
  * кириллица вводится через буфер обмена;
  * координаты пересчитываются из масштаба картинки в координаты экрана;
  * сервер получает флаг unchanged («экран не изменился»);
  * режим --record-only: только запись кадров по изменениям экрана, без сети.

Запуск:
  python gui_client.py                # рабочий режим
  python gui_client.py --record-only  # только запись изменений экрана
"""

import argparse
import asyncio
import base64
import datetime
import hashlib
import io
import json
import os
import time

import pyautogui
import websockets
from PIL import Image, ImageGrab

# ----------------------------- настройки -----------------------------
SERVER = os.environ.get("GUI_SERVER", "192.168.0.17")
PORT = int(os.environ.get("AGENT_PORT", "8765"))
TOKEN = os.environ.get("AGENT_TOKEN", "change-me")

MAX_WIDTH = int(os.environ.get("MAX_WIDTH", "1280"))
CAPTURE_INTERVAL = float(os.environ.get("CAPTURE_INTERVAL", "3"))
KEEPALIVE = float(os.environ.get("KEEPALIVE", "20"))
SETTLE = float(os.environ.get("SETTLE", "0.6"))
JPG_QUALITY = int(os.environ.get("JPG_QUALITY", "70"))

FRAMES_ROOT = os.environ.get("FRAMES_ROOT", "frames")  # куда писать кадры

# ==== ЗАПУСК ИЗ IDE (PyCharm) ====
# Кнопка Run не передаёт аргументы: поставь True, чтобы только писать кадры.
# Или задай переменную окружения RECORD_ONLY=1.
RECORD_ONLY = os.environ.get("RECORD_ONLY", "0") == "1"

URI = "ws://%s:%d" % (SERVER, PORT)

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.15


def capture():
    """Снимок экрана: mss быстрее, ImageGrab — запасной вариант."""
    try:
        import mss
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[1])
            return Image.frombytes("RGB", shot.size, shot.rgb)
    except Exception:
        return ImageGrab.grab()


def prepare(image):
    """Уменьшаем картинку: меньше пикселей — быстрее инференс."""
    if image.width > MAX_WIDTH:
        ratio = MAX_WIDTH / float(image.width)
        image = image.resize((MAX_WIDTH, max(1, int(image.height * ratio))))
    return image


class Recorder:
    """Пишет кадры в frames/<сессия>/001.png, 002.png ... — только по действиям ИИ.

    На каждое действие сохраняется пара: что модель видела перед ним ("before")
    и что получилось после ("after"). Между действиями ничего не пишется,
    поэтому ожидание ответа модели не засоряет папку одинаковыми PNG.
    Совпадающие подряд кадры (например, клик мимо) отбрасываются по хешу.
    """

    def __init__(self):
        stamp = datetime.datetime.now().strftime("session-%Y-%m-%d_%H-%M-%S")
        self.dir = os.path.join(FRAMES_ROOT, stamp)
        os.makedirs(self.dir, exist_ok=True)
        self.manifest_path = os.path.join(self.dir, "manifest.jsonl")
        self.manifest = open(self.manifest_path, "a", encoding="utf-8")
        self.n = 0
        self.skipped = 0
        self.start = time.time()
        self.last_hash = None

    def save(self, image, step=0, phase="action"):
        digest = hashlib.md5(image.tobytes()).hexdigest()
        if digest == self.last_hash:
            self.skipped += 1
            return None
        self.last_hash = digest
        self.n += 1
        name = "%03d.png" % self.n
        image.save(os.path.join(self.dir, name), format="PNG")
        entry = {
            "n": self.n,
            "file": name,
            "step": step,
            "phase": phase,
            "t": round(time.time() - self.start, 2),
            "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "w": image.width,
            "h": image.height,
        }
        self.manifest.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self.manifest.flush()
        return name


def type_text(text):
    """Кириллица через буфер обмена, ASCII — обычным вводом."""
    try:
        import pyperclip
        pyperclip.copy(text)
        pyautogui.hotkey("ctrl", "v")
        return True, "через буфер обмена"
    except Exception:
        try:
            pyautogui.write(text, interval=0.02)
            return True, "по символам (только ASCII)"
        except Exception as exc:
            return False, "не удалось ввести текст: %s" % exc


def execute(command, image):
    """Выполняет действие. Возвращает (успех, пояснение)."""
    action = command.get("action")
    screen_w, screen_h = pyautogui.size()
    scale_x = screen_w / float(image.width)
    scale_y = screen_h / float(image.height)

    def point(x, y):
        return (max(0, min(screen_w - 1, int(x * scale_x))),
                max(0, min(screen_h - 1, int(y * scale_y))))

    try:
        if action in ("click", "double_click", "right_click", "move"):
            if command.get("x") is None or command.get("y") is None:
                return False, "нет координат"
            x, y = point(command["x"], command["y"])
            if action == "click":
                pyautogui.click(x, y, button=command.get("button", "left"))
            elif action == "double_click":
                pyautogui.doubleClick(x, y)
            elif action == "right_click":
                pyautogui.click(x, y, button="right")
            else:
                pyautogui.moveTo(x, y)
            return True, "%s в (%d, %d)" % (action, x, y)

        if action == "drag":
            x1, y1 = point(command["x1"], command["y1"])
            x2, y2 = point(command["x2"], command["y2"])
            pyautogui.moveTo(x1, y1)
            pyautogui.dragTo(x2, y2, button="left", duration=0.3)
            return True, "drag (%d,%d) -> (%d,%d)" % (x1, y1, x2, y2)

        if action == "scroll":
            pyautogui.scroll(int(command.get("amount", 0)))
            return True, "scroll %s" % command.get("amount")

        if action == "type":
            return type_text(command.get("text", ""))

        if action == "hotkey":
            keys = command.get("keys") or []
            if not keys:
                return False, "пустой список клавиш"
            pyautogui.hotkey(*keys)
            return True, "hotkey %s" % "+".join(keys)

        if action == "press":
            pyautogui.press(command.get("key", "enter"))
            return True, "press %s" % command.get("key")

        if action in ("wait", "idle"):
            return True, "пауза"

        return False, "неизвестное действие: %r" % action

    except Exception as exc:
        return False, "ошибка выполнения: %s" % exc


async def keepalive():
    """Не даём экрану погаснуть. Отменяется мгновенно, ничего не блокирует."""
    while True:
        await asyncio.sleep(KEEPALIVE)
        try:
            pyautogui.press("shift")
        except Exception:
            pass


async def capture_loop(queue, recorder, record_only=False):
    """Снимает экран по таймеру и кладёт свежий кадр в очередь.

    На диск пишет только режим --record-only (по изменению экрана). В рабочем
    режиме кадры сохраняет обработчик действия — парой before/after.
    """
    last_hash = None
    while True:
        image = prepare(capture())
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=JPG_QUALITY)
        data = buffer.getvalue()

        digest = hashlib.md5(data).hexdigest()
        unchanged = digest == last_hash
        last_hash = digest

        if record_only and not unchanged:
            recorder.save(image, step=0, phase="record")

        if not record_only:
            item = (data, image, unchanged)
            try:
                queue.put_nowait(item)
            except asyncio.QueueFull:
                # модель ещё думает — старый кадр уже неактуален, заменяем
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                queue.put_nowait(item)

        await asyncio.sleep(CAPTURE_INTERVAL)


async def session(queue, recorder):
    """Один сеанс связи с сервером: шлём свежий кадр, получаем действие."""
    async with websockets.connect(
        URI, max_size=10 ** 7, ping_interval=60, ping_timeout=600
    ) as websocket:
        await websocket.send(json.dumps({"type": "auth", "token": TOKEN}))
        ack = json.loads(await asyncio.wait_for(websocket.recv(), timeout=15))
        if ack.get("type") != "ok":
            raise RuntimeError("сервер отклонил токен")

        print("🔗 подключено к %s" % URI)
        keep = asyncio.create_task(keepalive())

        step = 0
        try:
            while True:
                data, image, unchanged = await queue.get()
                step += 1
                await websocket.send(json.dumps({
                    "type": "screenshot",
                    "data": base64.b64encode(data).decode("ascii"),
                    "unchanged": unchanged,
                }))
                print("→ кадр %.0f КБ%s" % (len(data) / 1024.0,
                                           ", без изменений" if unchanged else ""))

                response = await asyncio.wait_for(websocket.recv(), timeout=900)
                command = json.loads(response)
                print("← %s" % json.dumps(command, ensure_ascii=False))

                if command.get("action") == "done":
                    recorder.save(image, step=step, phase="final")
                    print("🏁 сервер сообщил о завершении: %s" % command.get("summary", ""))
                    return

                if command.get("action") in ("wait", "idle"):
                    await asyncio.sleep(SETTLE)
                    continue

                recorder.save(image, step=step, phase="before")
                ok, note = execute(command, image)
                print("   %s%s" % ("ok" if ok else "ОШИБКА", (": " + note) if note else ""))
                await asyncio.sleep(SETTLE)
                recorder.save(prepare(capture()), step=step, phase="after")
        finally:
            keep.cancel()


async def run(recorder, record_only):
    queue = asyncio.Queue(maxsize=1)
    capturer = asyncio.create_task(capture_loop(queue, recorder, record_only))
    try:
        if record_only:
            print("🎥 режим записи: только кадры, без модели и сети")
            await capturer
            return
        while True:
            try:
                await session(queue, recorder)
                break
            except Exception as exc:
                print("💥 %s — переподключение через 10 с" % exc)
                await asyncio.sleep(10)
    finally:
        capturer.cancel()


def main():
    parser = argparse.ArgumentParser(description="Клиент GUI-режима")
    parser.add_argument("--record-only", action="store_true", default=RECORD_ONLY,
                        help="только записывать кадры, не подключаться к серверу")
    args = parser.parse_args()

    recorder = Recorder()
    print("🎞  кадры: %s" % recorder.dir)

    try:
        asyncio.run(run(recorder, args.record_only))
    except KeyboardInterrupt:
        print("\n🛑 остановлено пользователем")
    finally:
        print("📦 кадров сохранено: %d (пропущено одинаковых: %d)"
              % (recorder.n, recorder.skipped))


if __name__ == "__main__":
    main()
