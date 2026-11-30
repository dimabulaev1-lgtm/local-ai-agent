#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Сервер GUI-режима: скриншот -> локальная vision-модель -> одно действие.

Что исправлено по сравнению с "ии управляет ноутом.py":
  * модель видит последние 5 действий и признак «экран не изменился»,
    поэтому перестаёт кликать в одно и то же место;
  * ответ разбирается устойчиво (ищется сбалансированный JSON, а не первый '{'..последний '}');
  * действие проверяется по схеме, мусор не уходит на клиент;
  * есть действие done — агент сам сообщает, что цель достигнута (это же и метрика успеха);
  * токен на подключение, лимит шагов, JSONL-журнал с задержкой каждого шага;
  * копия каждого кадра сохраняется и на ПК в frames/server-.../ — не нужно
    копировать с ноутбука, чтобы собрать таймлапс или показать кадры комиссии.

Запуск на ПК:
  export AGENT_TOKEN='...'      # тот же, что в gui_client.py
  export LLM_BASE_URL=http://localhost:67/v1 LLM_API_KEY=... LLM_MODEL=google/gemma-3-4b
  python gui_server.py --goal "открой терминал и покажи df -h"

Из PyCharm: аргументы не нужны — впиши задачу в GOAL ниже и нажми Run.
"""

import argparse
import asyncio
import base64
import datetime
import json
import os
import re
import time

import websockets
from openai import OpenAI

# ----------------------------- настройки -----------------------------
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://localhost:67/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen/qwen3.5-9b")
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "600"))

PORT = int(os.environ.get("AGENT_PORT", "8765"))
TOKEN = os.environ.get("AGENT_TOKEN", "change-me")
MAX_STEPS = int(os.environ.get("MAX_STEPS", "40"))
HISTORY_STEPS = 5

SAVE_FRAMES = os.environ.get("SERVER_SAVE_FRAMES", "1") == "1"  # копия кадров на ПК
FRAMES_ROOT = os.environ.get("FRAMES_ROOT", "frames")

# ==== ЗАПУСК ИЗ IDE (PyCharm) ====
# Кнопка Run не передаёт аргументы, поэтому задача задаётся здесь.
# То же можно переопределить переменной окружения GOAL или ключом --goal.
GOAL = os.environ.get("GOAL", "зайди на 8.8.8.8 через firefox")

ACTIONS = {
    "click", "double_click", "right_click", "move", "drag", "scroll",
    "type", "hotkey", "press", "wait", "idle", "done",
}

SYSTEM_PROMPT = """Ты — агент, который управляет экраном ноутбука мышью и клавиатурой.

ЦЕЛЬ: {goal}

Ты получаешь один скриншот (уже уменьшенный) и отвечаешь ОДНИМ JSON-объектом без пояснений.

Допустимые действия:
- {{"action": "click", "x": 680, "y": 384, "button": "left"}}
- {{"action": "double_click", "x": 680, "y": 384}}
- {{"action": "right_click", "x": 680, "y": 384}}
- {{"action": "move", "x": 680, "y": 384}}
- {{"action": "drag", "x1": 680, "y1": 384, "x2": 900, "y2": 500}}
- {{"action": "scroll", "amount": -3}}          (минус — вниз, плюс — вверх)
- {{"action": "type", "text": "строка"}}
- {{"action": "hotkey", "keys": ["ctrl", "c"]}}
- {{"action": "press", "key": "enter"}}
- {{"action": "wait"}}                            (если экран ещё грузится)
- {{"action": "done", "summary": "что сделано"}}  (когда цель достигнута)

ПРАВИЛА
1. Координаты — в пикселях ИМЕННО этого изображения, не пересчитывай их.
2. Один шаг — одно действие. Не описывай план, просто действуй.
3. Если в истории написано «экран не изменился» — не повторяй то же действие,
   попробуй другой способ: горячую клавишу, меню, другое место.
4. Если не понимаешь, что на экране, — {{"action": "wait"}}.
5. В конце обязательно {{"action": "done", "summary": "..."}}.
"""


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def extract_json(text):
    """Ищет первый сбалансированный JSON-объект в ответе модели."""
    start = text.find("{")
    while start != -1:
        depth = 0
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(text[start:i + 1])
                    except Exception:
                        break
        start = text.find("{", start + 1)
    return None


def as_int(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        return int(value.strip())
    return None


def normalize(obj):
    """Приводит ответ модели к безопасной команде. Возвращает (cmd, ошибка)."""
    if not isinstance(obj, dict):
        return None, "ответ не JSON-объект"
    action = str(obj.get("action", "")).strip().lower()
    if action not in ACTIONS:
        return None, "неизвестное действие: %r" % obj.get("action")

    if action in ("click", "double_click", "right_click", "move"):
        x, y = as_int(obj.get("x")), as_int(obj.get("y"))
        if x is None or y is None:
            return None, "нужны целые x и y"
        cmd = {"action": action, "x": x, "y": y}
        if action in ("click", "right_click"):
            button = str(obj.get("button", "left")).lower()
            cmd["button"] = button if button in ("left", "right", "middle") else "left"
        return cmd, None

    if action == "drag":
        values = [as_int(obj.get(k)) for k in ("x1", "y1", "x2", "y2")]
        if any(v is None for v in values):
            return None, "нужны целые x1, y1, x2, y2"
        return {"action": "drag", "x1": values[0], "y1": values[1],
                "x2": values[2], "y2": values[3]}, None

    if action == "scroll":
        amount = as_int(obj.get("amount"))
        if amount is None:
            return None, "нужно целое amount"
        return {"action": "scroll", "amount": amount}, None

    if action == "type":
        text = obj.get("text")
        if not isinstance(text, str) or not text:
            return None, "нужна непустая строка text"
        return {"action": "type", "text": text[:500]}, None

    if action == "hotkey":
        keys = obj.get("keys")
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            return None, "нужен список keys"
        return {"action": "hotkey", "keys": keys[:4]}, None

    if action == "press":
        key = obj.get("key")
        if not isinstance(key, str) or not key:
            return None, "нужен key"
        return {"action": "press", "key": key}, None

    if action == "done":
        summary = obj.get("summary")
        return {"action": "done", "summary": str(summary or "")[:300]}, None

    return {"action": "wait"}, None


def ask_ai(image_bytes, goal, recent, unchanged, last_error):
    img_base64 = base64.b64encode(image_bytes).decode("utf-8")

    parts = []
    if recent:
        parts.append("История последних шагов:\n" + "\n".join(recent))
    if unchanged:
        parts.append("ВАЖНО: после прошлого действия экран НЕ изменился.")
    if last_error:
        parts.append("Прошлый ответ не принят: %s." % last_error)
    parts.append("Верни один JSON-объект для следующего действия.")

    client = OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY or "local", timeout=LLM_TIMEOUT)
    response = client.chat.completions.create(
        model=LLM_MODEL,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT.format(goal=goal)},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "\n\n".join(parts)},
                    {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + img_base64}},
                ],
            },
        ],
        temperature=0.1,
    )

    message = response.choices[0].message
    reply = (message.content or "").strip()
    if not reply:
        reasoning = getattr(message, "reasoning_content", None)
        if reasoning:
            reply = reasoning
            print("  <-- ответ был только в reasoning, берём оттуда")

    obj = extract_json(reply)
    command, error = normalize(obj)
    if command is None:
        print("  !!! не разобрали ответ: %s | %r" % (error, reply[:200]))
        return {"action": "wait"}, error or "не удалось разобрать JSON", reply

    return command, None, reply


LOCK_FILE = os.path.join(os.path.expanduser("~"), ".ai_agent.lock")


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_lock(mode):
    """SSH и GUI одновременно не работают: один режим на машину."""
    if os.path.exists(LOCK_FILE):
        try:
            with open(LOCK_FILE, "r", encoding="utf-8") as fh:
                info = json.load(fh)
        except Exception:
            info = {}
        if _pid_alive(info.get("pid")):
            print("⛔ уже запущен режим «%s» (pid %s, с %s)."
                  % (info.get("mode"), info.get("pid"), info.get("ts")))
            print("   Одновременно SSH и GUI не работают — останови другой скрипт.")
            return False
    with open(LOCK_FILE, "w", encoding="utf-8") as fh:
        json.dump({"mode": mode, "pid": os.getpid(), "ts": now()}, fh, ensure_ascii=False)
    return True


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass


class RunLog:
    def __init__(self, goal):
        os.makedirs("runs", exist_ok=True)
        self.path = datetime.datetime.now().strftime("runs/gui-%Y%m%d-%H%M%S.jsonl")
        self.fh = open(self.path, "a", encoding="utf-8")
        self.write({"type": "start", "goal": goal, "model": LLM_MODEL,
                    "port": PORT, "ts": now()})

    def write(self, obj):
        self.fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.fh.flush()


class ServerFrames:
    """Копия кадров на стороне ПК — именно то, что видела модель."""

    def __init__(self):
        self.dir = None
        self.manifest = None
        self.start = time.time()
        if not SAVE_FRAMES:
            return
        stamp = datetime.datetime.now().strftime("server-%Y-%m-%d_%H-%M-%S")
        self.dir = os.path.join(FRAMES_ROOT, stamp)
        os.makedirs(self.dir, exist_ok=True)
        self.manifest = open(os.path.join(self.dir, "manifest.jsonl"), "a", encoding="utf-8")

    def save(self, step, image, unchanged, latency, action):
        if not self.dir:
            return None
        name = "%03d.jpg" % step
        with open(os.path.join(self.dir, name), "wb") as fh:
            fh.write(image)
        self.manifest.write(json.dumps({
            "n": step,
            "file": name,
            "t": round(time.time() - self.start, 2),
            "ts": now(),
            "unchanged": bool(unchanged),
            "latency_s": latency,
            "action": action,
        }, ensure_ascii=False) + "\n")
        self.manifest.flush()
        return name

    def close(self):
        if self.manifest:
            self.manifest.close()


async def handle_client(websocket, goal):
    runlog = RunLog(goal)
    peer = getattr(websocket, "remote_address", "?")
    print("✅ Подключение:", peer)

    try:
        first = json.loads(await asyncio.wait_for(websocket.recv(), timeout=20))
    except Exception:
        print("❌ клиент не прислал авторизацию")
        await websocket.close()
        runlog.fh.close()
        return

    if first.get("type") != "auth" or first.get("token") != TOKEN:
        print("⛔ неверный токен, отключаем", peer)
        runlog.write({"type": "auth_fail", "peer": str(peer), "ts": now()})
        await websocket.close()
        runlog.fh.close()
        return

    await websocket.send(json.dumps({"type": "ok"}))
    print("🔑 авторизация пройдена")

    frames = ServerFrames()
    if frames.dir:
        print("🖼  кадры на ПК: %s" % frames.dir)

    step = 0
    recent = []
    last_error = None
    done = False

    try:
        async for message in websocket:
            data = json.loads(message)
            if data.get("type") != "screenshot":
                continue
            if done:
                await websocket.send(json.dumps({"action": "wait"}))
                continue

            step += 1
            if step > MAX_STEPS:
                print("⏱ лимит шагов, останавливаем")
                await websocket.send(json.dumps({"action": "done", "summary": "лимит шагов"}))
                break

            image = base64.b64decode(data.get("data", ""))
            unchanged = bool(data.get("unchanged"))
            print("🖼  шаг %d: скриншот %.0f КБ%s"
                  % (step, len(image) / 1024.0, ", экран не изменился" if unchanged else ""))

            started = time.time()
            try:
                command, error, raw = ask_ai(image, goal, recent, unchanged, last_error)
            except Exception as exc:
                print("  !!! ошибка модели: %s" % exc)
                runlog.write({"type": "llm_error", "step": step, "error": str(exc), "ts": now()})
                await websocket.send(json.dumps({"action": "wait"}))
                await asyncio.sleep(3)
                continue
            latency = round(time.time() - started, 2)

            last_error = error
            print("📤 шаг %d (%.1f с): %s" % (step, latency, command))
            runlog.write({"type": "step", "step": step, "action": command,
                          "latency_s": latency, "unchanged": unchanged,
                          "model": LLM_MODEL, "raw": raw[:500], "ts": now()})
            if command.get("action") not in ("wait", "idle"):
                frames.save(step, image, unchanged, latency,
                            json.dumps(command, ensure_ascii=False))

            if command.get("action") == "done":
                done = True
                print("🏁 агент сообщил о завершении:", command.get("summary"))
                runlog.write({"type": "done", "step": step,
                              "summary": command.get("summary"), "ts": now()})

            recent.append("шаг %d: %s%s" % (
                step,
                json.dumps(command, ensure_ascii=False),
                " -> экран не изменился" if unchanged else "",
            ))
            recent = recent[-HISTORY_STEPS:]

            await websocket.send(json.dumps(command))

    except websockets.exceptions.ConnectionClosed:
        print("❌ клиент отключился")
    except Exception as exc:
        print("💥 ошибка обработчика: %s" % exc)
    finally:
        runlog.write({"type": "session_end", "steps": step, "ts": now()})
        runlog.fh.close()
        frames.close()
        print("— сессия завершена, шагов: %d —" % step)


async def async_main(goal):
    print("🚀 сервер на 0.0.0.0:%d | модель %s @ %s" % (PORT, LLM_MODEL, LLM_BASE_URL))
    print("🎯 цель: %s" % goal)
    if TOKEN == "change-me":
        print("⚠️  AGENT_TOKEN не задан — используется значение по умолчанию")
    async with websockets.serve(
        lambda ws: handle_client(ws, goal),
        "0.0.0.0", PORT,
        max_size=10 ** 7, ping_interval=60, ping_timeout=600,
    ):
        print("⏳ ожидание ноутбука...")
        await asyncio.Future()


def main():
    parser = argparse.ArgumentParser(description="Сервер GUI-режима")
    parser.add_argument("--goal", default=GOAL, help="что должен сделать агент")
    args = parser.parse_args()
    if not acquire_lock("gui"):
        raise SystemExit(1)
    try:
        asyncio.run(async_main(args.goal))
    except KeyboardInterrupt:
        print("\n🛑 остановлено")
    finally:
        release_lock()


if __name__ == "__main__":
    main()
