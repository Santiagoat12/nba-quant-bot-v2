import subprocess
import sys
import time
import config


def main():
    print(f"[v2.2] Iniciando API FastAPI en http://{config.API_HOST}:{config.API_PORT} ...")
    api_proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "api.server:app", "--host", config.API_HOST, "--port", str(config.API_PORT)]
    )
    time.sleep(2.5)
    print("[v2.2] Iniciando Bot de Telegram...")
    try:
        bot_proc = subprocess.Popen([sys.executable, "-m", "bot.telegram_bot"])
        bot_proc.wait()
    except KeyboardInterrupt:
        print("\nDeteniendo servicios...")
    finally:
        api_proc.terminate()


if __name__ == "__main__":
    main()
