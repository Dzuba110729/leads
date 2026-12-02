"""Разовый вход в Google от имени владельца: открывает браузер, сохраняет токен для gdocs.py.

Нужен OAuth-клиент типа «Desktop app» (GOOGLE_OAUTH_CLIENT_FILE). Refresh token тоже
может истечь или быть отозван; в таком случае требуется повторный вход владельца.
"""
from __future__ import annotations

import sys
import argparse

from google_auth_oauthlib.flow import InstalledAppFlow

import gdocs
from config import CONFIG


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-browser", action="store_true", help="Print the consent URL without opening the system browser")
    parser.add_argument("--timeout", type=int, default=600, help="Seconds to wait for owner consent")
    args = parser.parse_args()
    if not CONFIG.google_oauth_client_file:
        sys.exit("В .env не задан GOOGLE_OAUTH_CLIENT_FILE (файл client_secret_*.json типа Desktop)")
    flow = InstalledAppFlow.from_client_secrets_file(CONFIG.google_oauth_client_file, gdocs.SCOPES)
    creds = flow.run_local_server(host="127.0.0.1", port=0, prompt="consent",
                                  open_browser=not args.no_browser, timeout_seconds=max(60, args.timeout),
                                  success_message="Авторизация Google восстановлена. Вернитесь в Codex.")
    gdocs.save_credentials(creds)
    print("Готово: авторизация Google сохранена для службы.")


if __name__ == "__main__":
    main()
