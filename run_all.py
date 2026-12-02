"""Arranque robusto de API + bot (v3.2).

Reemplaza el ``time.sleep(2.5)`` de v2.2 por health check con reintentos,
captura logs de subprocess y manejo de SIGTERM/SIGINT.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Optional, TextIO

import config

LOGS_DIR = "logs"
_stop = False


def _handle_signal(signum, frame):
    global _stop
    _stop = True
    print(f"\n[run_all] Senal {signum} recibida; deteniendo servicios...")


def _health_url() -> str:
    host = "127.0.0.1" if config.API_HOST in ("0.0.0.0", "::") else config.API_HOST
    return f"http://{host}:{config.API_PORT}/health"


def wait_for_health(timeout_seconds: int = 40) -> bool:
    deadline = time.time() + timeout_seconds
    url = _health_url()
    while time.time() < deadline and not _stop:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    print(f"[run_all] API lista en {url}")
                    return True
        except (urllib.error.URLError, TimeoutError, OSError):
            pass
        time.sleep(0.5)
    return False


def _open_log(name: str) -> TextIO:
    os.makedirs(LOGS_DIR, exist_ok=True)
    return open(os.path.join(LOGS_DIR, name), "a", encoding="utf-8", buffering=1)


def _terminate(proc: Optional[subprocess.Popen], name: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    print(f"[run_all] Terminando {name} (pid={proc.pid})...")
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        print(f"[run_all] {name} no cerro; forzando kill")
        proc.kill()
    except Exception as exc:
        print(f"[run_all] error terminando {name}: {exc}")


def main() -> int:
    global _stop
    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    os.makedirs(LOGS_DIR, exist_ok=True)
    api_log = _open_log("api.log")
    bot_log = _open_log("bot.log")

    print(f"[run_all] Iniciando API v{config.VERSION} en http://{config.API_HOST}:{config.API_PORT}")
    api_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "api.server:app",
            "--host",
            config.API_HOST,
            "--port",
            str(config.API_PORT),
        ],
        stdout=api_log,
        stderr=subprocess.STDOUT,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )

    bot_proc: Optional[subprocess.Popen] = None
    try:
        if not wait_for_health():
            print("[run_all] ERROR: la API no respondio al health check")
            return 1
        if _stop:
            return 0

        print("[run_all] Iniciando Bot de Telegram...")
        bot_proc = subprocess.Popen(
            [sys.executable, "-m", "bot.telegram_bot"],
            stdout=bot_log,
            stderr=subprocess.STDOUT,
            cwd=os.path.dirname(os.path.abspath(__file__)),
        )

        while not _stop:
            if api_proc.poll() is not None:
                print(f"[run_all] API termino inesperadamente (exit={api_proc.returncode})")
                return 1
            if bot_proc.poll() is not None:
                print(f"[run_all] Bot termino (exit={bot_proc.returncode})")
                return bot_proc.returncode or 0
            time.sleep(1)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        _terminate(bot_proc, "bot")
        _terminate(api_proc, "api")
        api_log.close()
        bot_log.close()
        print("[run_all] Servicios detenidos. Logs en logs/api.log y logs/bot.log")


if __name__ == "__main__":
    raise SystemExit(main())
