"""Arranque unico API + bot (v3.2.3).

- Health check real (sin sleeps fijos).
- ``--api-only`` o ausencia de token => solo API.
- Logs a logs/api.log y logs/bot.log.
- SIGINT/SIGTERM limpio.
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional, TextIO

import config

LOGS_DIR = str(Path(__file__).resolve().parent / "logs")
_stop = False


def _handle_signal(signum, frame):
    global _stop
    _stop = True
    print(f"\n[run_all] Senal {signum} recibida; deteniendo servicios...")


def dashboard_url() -> str:
    host = "127.0.0.1" if config.API_HOST in ("0.0.0.0", "::") else config.API_HOST
    return f"http://{host}:{config.API_PORT}"


def health_url() -> str:
    return f"{dashboard_url()}/health"


def wait_for_health(timeout_seconds: int = 40) -> bool:
    deadline = time.time() + timeout_seconds
    url = health_url()
    while time.time() < deadline and not _stop:
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    print(f"[run_all] API lista en {dashboard_url()}")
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Arranca NBA Quant Bot (API + bot opcional)")
    parser.add_argument(
        "--api-only",
        action="store_true",
        help="Arranca solo la API; no inicia el bot de Telegram",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    global _stop
    args = build_parser().parse_args(argv)
    _stop = False
    try:
        signal.signal(signal.SIGINT, _handle_signal)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, _handle_signal)
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, _handle_signal)
    except ValueError:
        # Tests / hilos no principales.
        pass

    os.makedirs(LOGS_DIR, exist_ok=True)
    api_log = _open_log("api.log")
    bot_log: Optional[TextIO] = None

    token_present = config.telegram_token_valid(config.TELEGRAM_BOT_TOKEN)
    chat_present = config.telegram_chat_valid(config.TELEGRAM_CHAT_ID)
    bot_enabled = bool(token_present and chat_present and not args.api_only)
    if args.api_only:
        print("[run_all] Modo --api-only: solo API.")
    elif not token_present:
        print("[run_all] Bot no iniciado: token ausente/placeholder; arranco solo la API.")
    elif not chat_present:
        print("[run_all] Bot no iniciado: TELEGRAM_CHAT_ID ausente/no entero; arranco solo la API.")

    print(f"[run_all] Iniciando API v{config.VERSION} en {dashboard_url()}")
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

        if bot_enabled:
            bot_log = _open_log("bot.log")
            print("[run_all] Iniciando Bot de Telegram (cliente de la API)...")
            bot_proc = subprocess.Popen(
                [sys.executable, "-m", "bot.telegram_bot"],
                stdout=bot_log,
                stderr=subprocess.STDOUT,
                cwd=os.path.dirname(os.path.abspath(__file__)),
            )
        else:
            print(f"[run_all] Dashboard: {dashboard_url()}")

        while not _stop:
            if api_proc.poll() is not None:
                print(f"[run_all] API termino inesperadamente (exit={api_proc.returncode})")
                return 1
            if bot_proc is not None and bot_proc.poll() is not None:
                print(
                    f"[run_all] ADVERTENCIA: el bot termino (exit={bot_proc.returncode}); "
                    "la API sigue activa."
                )
                bot_proc = None
            time.sleep(1)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        _terminate(bot_proc, "bot")
        _terminate(api_proc, "api")
        api_log.close()
        if bot_log is not None:
            bot_log.close()
        print(f"[run_all] Servicios detenidos. Dashboard: {dashboard_url()}")
        if bot_log is not None:
            print("[run_all] Logs: logs/api.log y logs/bot.log")
        else:
            print("[run_all] Logs: logs/api.log")


if __name__ == "__main__":
    raise SystemExit(main())
