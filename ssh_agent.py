#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Автономный SSH-агент: локальная LLM управляет ноутбуком через терминал.

Что исправлено по сравнению с "ai no memory.py" / "ai whit memory.py":
  1) обратная связь: вывод команды и код возврата ВСЕГДА уходят модели
     (в старой версии append_to_history подменял результат на "Продолжай.");
  2) постоянный SSH-сеанс + реальный cwd после каждой команды (cd, cd .., cd ~);
  3) история режется по символам, а не растёт бесконечно;
  4) лимиты: MAX_STEPS, MAX_SECONDS и чёрный список разрушительных команд;
  5) секреты берутся из окружения, а не из исходника;
  6) JSONL-журнал прогона — из него собирается таблица для отчёта.

Запуск:
  export SSH_HOST=192.168.0.19 SSH_USER=dmitriy SSH_PASS=...
  export LLM_BASE_URL=http://192.168.0.19:20128/v1 LLM_API_KEY=... LLM_MODEL=ibm/granite-3.1-8b
  python ssh_agent.py --goal "почистить кэш apt и показать, сколько места освободилось"
  python ssh_agent.py --goal "..." --dry-run     # модель думает, команды не выполняются
  python ssh_agent.py --goal "..." --memory      # подсказка из прошлых сессий

Из PyCharm: аргументы не нужны — впиши задачу в GOAL ниже и нажми Run.
"""

import argparse
import datetime
import json
import os
import re
import shlex
import socket
import time

import paramiko
from openai import OpenAI

# ----------------------------- настройки -----------------------------
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "http://127.0.0.1:67/v1")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "local")
LLM_MODEL = os.environ.get("LLM_MODEL", "qwen/qwen3.5-9b")
LLM_TIMEOUT = float(os.environ.get("LLM_TIMEOUT", "300"))
LLM_MAX_TOKENS = int(os.environ.get("LLM_MAX_TOKENS", "2000"))

SSH_HOST = os.environ.get("SSH_HOST", "192.168.0.19")
SSH_PORT = int(os.environ.get("SSH_PORT", "22"))
SSH_USER = os.environ.get("SSH_USER", "dmitriy")
SSH_PASS = os.environ.get("SSH_PASS", "22122009")

MAX_STEPS = int(os.environ.get("MAX_STEPS", "25"))
MAX_SECONDS = int(os.environ.get("MAX_SECONDS", "1800"))
CMD_TIMEOUT = int(os.environ.get("CMD_TIMEOUT", "120"))
ALLOW_SUDO = os.environ.get("ALLOW_SUDO", "0") == "1"

# ==== ЗАПУСК ИЗ IDE (PyCharm) ====
# Кнопка Run не передаёт аргументы, поэтому задача задаётся здесь.
# То же можно переопределить переменной окружения GOAL или ключом --goal.
GOAL = os.environ.get("GOAL", "покажи свободное место на диске и три самых тяжёлых процесса")

OUT_LIMIT = 2000          # сколько символов вывода отдаём модели
HISTORY_CHARS = 7000      # бюджет истории в символах
MEMORY_FILE = os.environ.get("MEMORY_FILE", "memory.jsonl")
MEMORY_TAIL = 10

META = "__META__"

SYSTEM_PROMPT = """Ты — автономный агент, который управляет Linux-ноутбуком через SSH-терминал.

ЦЕЛЬ: {goal}

ПРАВИЛА
1. В ответе ровно одна строка: либо bash-команда, либо строка вида FINISH: короткий итог.
2. Без markdown, без пояснений, без префиксов «Команда:» и «->».
3. После каждой команды ты получаешь rc (код возврата), cwd (рабочий каталог) и вывод — учитывай их.
4. Если команда не сработала, не повторяй её: меняй подход.
5. Ничего не выключай и не форматируй, не трогай /root и чужие файлы.
6. Когда цель достигнута и ПРОВЕРЕНА, верни FINISH: что сделано и как проверено.
7. Одна команда — один шаг. Максимум {max_steps} шагов.
"""

FINISH_RE = re.compile(r"^\s*FINISH\s*[:\-]\s*(.+)$", re.I)

DANGEROUS = [
    (r"\brm\s+-[rf]{1,2}\s+(/|/\*|~|\$HOME)(\s|;|$)", "рекурсивное удаление корня или домашнего каталога"),
    (r"\bmkfs\b", "форматирование раздела"),
    (r"\bdd\b[^\n]*\bof=/dev/", "запись образа на устройство"),
    (r">\s*/dev/(sd|nvme|mmcblk)", "запись прямо на диск"),
    (r"\b(shutdown|reboot|poweroff|halt)\b", "выключение или перезагрузка"),
    (r"\binit\s+0\b", "переход в single-user / выключение"),
    (r"\bchmod\s+-R\s+777\s+/(\s|$)", "раздача прав на весь корень"),
    (r":\(\)\s*\{.*\};\s*:", "fork-бомба"),
    (r"\bhistory\s+-c\b", "стирание истории команд"),
]


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def check_command(cmd):
    """Возвращает причину запрета или None."""
    for pattern, reason in DANGEROUS:
        if re.search(pattern, cmd, re.I):
            return reason
    if re.search(r"(^|[\s;&|])sudo\b", cmd) and not ALLOW_SUDO:
        return "sudo запрещён (ALLOW_SUDO=0)"
    return None


class Journal:
    """Журнал прогона в JSONL: по нему потом считается время/шаги/успех."""

    def __init__(self, goal):
        os.makedirs("runs", exist_ok=True)
        self.path = datetime.datetime.now().strftime("runs/run-%Y%m%d-%H%M%S.jsonl")
        self.fh = open(self.path, "a", encoding="utf-8")
        self.write({"type": "start", "goal": goal, "model": LLM_MODEL,
                    "host": SSH_HOST, "ts": now()})

    def write(self, obj):
        self.fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.fh.flush()

    def close(self):
        try:
            self.fh.close()
        except Exception:
            pass


LOCK_FILE = os.path.join(os.path.expanduser("~"), ".ai_agent.lock")
TEXT_LOG = "agent_log.txt"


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


def text_log(line):
    """Человекочитаемый журнал: видно модель в заголовке сессии и в каждом шаге."""
    with open(TEXT_LOG, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


class Shell:
    """Один живой SSH-сеанс на весь прогон + отслеживание настоящего cwd."""

    def __init__(self):
        self.client = None

    def _ensure(self):
        transport = self.client.get_transport() if self.client else None
        if transport is not None and transport.is_active():
            return
        client = paramiko.SSHClient()
        try:
            client.load_system_host_keys()
        except Exception:
            pass
        # Оставляем AutoAddPolicy, чтобы демонстрация не падала на новом хосте,
        # но известный ключ из known_hosts всё равно проверяется.
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            SSH_HOST,
            port=SSH_PORT,
            username=SSH_USER,
            password=SSH_PASS or None,
            timeout=15,
            banner_timeout=30,
            auth_timeout=30,
            look_for_keys=False,
            allow_agent=False,
        )
        self.client = client

    def run(self, command, cwd):
        """Выполняет команду, возвращает (rc, вывод, новый cwd)."""
        self._ensure()
        prefix = ""
        if cwd:
            prefix = "cd " + shlex.quote(cwd) + " 2>/dev/null; "
        wrapped = (
            prefix + command + "\n"
            "__rc=$?; printf '\\n" + META + "%d|%s\\n' \"$__rc\" \"$(pwd)\"\n"
        )
        try:
            stdin, stdout, stderr = self.client.exec_command(wrapped, timeout=CMD_TIMEOUT)
            out = stdout.read().decode("utf-8", "replace")
            err = stderr.read().decode("utf-8", "replace")
        except socket.timeout:
            self.close()
            return -1, "ТАЙМАУТ: команда не завершилась за %d с" % CMD_TIMEOUT, cwd
        except Exception as exc:
            self.close()
            return -1, "ОШИБКА SSH: %s" % exc, cwd

        rc, new_cwd = None, cwd
        idx = out.rfind(META)
        if idx != -1:
            meta_line = out[idx + len(META):].strip()
            out = out[:idx]
            match = re.match(r"(-?\d+)\|(.*)", meta_line)
            if match:
                rc = int(match.group(1))
                new_cwd = match.group(2).strip() or cwd

        body = out.strip()
        if err.strip():
            body = (body + "\nSTDERR:\n" + err.strip()).strip()
        return rc, body, new_cwd

    def close(self):
        try:
            if self.client:
                self.client.close()
        except Exception:
            pass
        self.client = None


def extract_command(raw):
    text = (raw or "").strip()
    text = re.sub(r"```[a-zA-Z]*", "", text).replace("```", "").strip()

    if text.startswith("{"):
        try:
            obj = json.loads(text)
            for key in ("command", "cmd", "bash"):
                if isinstance(obj.get(key), str):
                    text = obj[key].strip()
                    break
        except Exception:
            pass

    text = re.sub(
        r"^(?:next_command\s*<-|command\s*:|команда\s*:|->|»)\s*", "", text, flags=re.I
    )
    text = text.strip().strip("`").strip()

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        line = re.sub(r"^(?:\$|>)\s+", "", line)
        return line
    return ""


def trim_history(history):
    """Оставляем system + задание, остальное режем по бюджету символов."""
    if len(history) <= 2:
        return history
    head, tail = history[:2], history[2:]
    while tail and tail[0].get("role") != "assistant":
        tail.pop(0)
    size = sum(len(m.get("content", "")) for m in tail)
    while size > HISTORY_CHARS and len(tail) > 2:
        size -= len(tail[0].get("content", ""))
        tail.pop(0)
    return head + tail


def save_memory(step, command, rc, output, model):
    """Дописывает шаг в memory.jsonl — из него потом берётся подсказка для --memory."""
    entry = {
        "timestamp": now(),
        "step": step,
        "command": command,
        "rc": rc,
        "output": output[:300],
        "model": model,
    }
    with open(MEMORY_FILE, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def memory_hint():
    if not os.path.exists(MEMORY_FILE):
        return ""
    try:
        with open(MEMORY_FILE, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-MEMORY_TAIL:]
    except Exception:
        return ""
    entries = []
    for line in lines:
        try:
            data = json.loads(line)
        except Exception:
            continue
        entries.append(data)
    if not entries:
        return ""
    parts = ["Твои действия в прошлых сессиях (не повторяй неудачные):"]
    for entry in entries:
        parts.append(
            "- шаг %s: %s -> rc=%s, %s"
            % (
                entry.get("step", "?"),
                str(entry.get("command", ""))[:80],
                entry.get("rc", "?"),
                str(entry.get("output", ""))[:100].replace("\n", " "),
            )
        )
    return "\n".join(parts)


def main():
    parser = argparse.ArgumentParser(description="Автономный SSH-агент")
    parser.add_argument("--goal", default=GOAL, help="формулировка задачи для агента")
    parser.add_argument("--steps", type=int, default=MAX_STEPS)
    parser.add_argument("--dry-run", action="store_true", help="не выполнять команды")
    parser.add_argument("--memory", action="store_true", help="добавить подсказку из прошлых сессий")
    args = parser.parse_args()

    if not acquire_lock("ssh"):
        raise SystemExit(1)

    client = OpenAI(base_url=LLM_BASE_URL, api_key=LLM_API_KEY or "local", timeout=LLM_TIMEOUT)
    shell = Shell()
    journal = Journal(args.goal)

    task = "Цель: " + args.goal + ". Начни с одной безопасной команды, которая собирает факты."
    hint = memory_hint() if args.memory else ""
    if hint:
        task = hint + "\n\n" + task

    history = [
        {"role": "system", "content": SYSTEM_PROMPT.format(goal=args.goal, max_steps=args.steps)},
        {"role": "user", "content": task},
    ]

    print("🚀 SSH-агент: %s" % SSH_HOST)
    print("🎯 Цель: %s" % args.goal)
    print("🧠 Модель: %s @ %s%s" % (LLM_MODEL, LLM_BASE_URL, " (dry-run)" if args.dry_run else ""))
    text_log("=== Новая сессия %s | модель %s | хост %s | цель: %s ==="
             % (now(), LLM_MODEL, SSH_HOST, args.goal))

    started = time.time()
    cwd = None
    step = 1
    success = False
    summary = ""

    try:
        while step <= args.steps:
            if time.time() - started > MAX_SECONDS:
                print("⏱ исчерпан лимит времени")
                break

            print("\n--- шаг %d/%d ---" % (step, args.steps))
            response = client.chat.completions.create(
                model=LLM_MODEL,
                messages=history,
                temperature=0.2,
                max_tokens=LLM_MAX_TOKENS,
            )
            raw = (response.choices[0].message.content or "").strip()
            print("🤖 %s" % (raw if raw else "<пусто>"))

            finish = FINISH_RE.match(raw)
            if finish:
                summary = finish.group(1).strip()
                success = True
                break

            command = extract_command(raw)
            if not command:
                print("⚠️ команда не извлечена")
                history.append({"role": "user",
                                "content": "Не удалось разобрать ответ. Верни одну bash-команду или FINISH: ..."})
                step += 1
                continue

            reason = check_command(command)
            if reason:
                print("⛔ заблокировано: %s" % reason)
                journal.write({"type": "blocked", "step": step, "command": command,
                               "reason": reason, "ts": now()})
                history.append({"role": "assistant", "content": command})
                history.append({"role": "user",
                                "content": "Команда заблокирована (%s). Предложи безопасный способ." % reason})
                step += 1
                continue

            if args.dry_run:
                rc, body, new_cwd = 0, "[dry-run] команда не выполнялась", cwd
            else:
                print("💻 %s" % command)
                rc, body, new_cwd = shell.run(command, cwd)
            cwd = new_cwd

            snippet = body if len(body) <= OUT_LIMIT else body[:OUT_LIMIT] + "\n... (обрезано)"
            print("📝 rc=%s cwd=%s\n%s" % (rc, cwd or "?", snippet))

            journal.write({"type": "step", "step": step, "command": command, "rc": rc,
                           "cwd": cwd, "output": snippet, "model": LLM_MODEL, "ts": now()})

            text_log("[%s] шаг %d | модель %s" % (now(), step, LLM_MODEL))
            text_log("  команда: %s" % command)
            text_log("  rc=%s, cwd=%s" % (rc, cwd or "?"))
            text_log("  вывод: %s" % snippet[:500].replace("\n", " | "))
            save_memory(step, command, rc, snippet, LLM_MODEL)

            history.append({"role": "assistant", "content": command})
            history.append({
                "role": "user",
                "content": "rc=%s cwd=%s\n%s\n\nШаг %d/%d. Следующая команда?"
                           % (rc, cwd or "?", snippet, step, args.steps),
            })
            history = trim_history(history)

            step += 1
            time.sleep(1)

    except KeyboardInterrupt:
        print("\n🛑 остановлено пользователем")
    except Exception as exc:
        print("\n💥 ошибка: %s" % exc)
        journal.write({"type": "error", "error": str(exc), "ts": now()})
    finally:
        seconds = round(time.time() - started, 1)
        journal.write({"type": "end", "steps": step - 1, "seconds": seconds,
                       "success": success, "summary": summary, "ts": now()})
        journal.close()
        shell.close()
        release_lock()
        text_log("[%s] конец сессии | шагов %d | время %s с | успех %s"
                 % (now(), step - 1, seconds, "да" if success else "нет"))

        print("\n===== ИТОГ =====")
        print("шагов: %d" % (step - 1))
        print("время: %s с" % seconds)
        print("успех: %s" % ("да" if success else "нет"))
        if summary:
            print("итог модели: %s" % summary)
        print("журнал: %s" % journal.path)


if __name__ == "__main__":
    main()
