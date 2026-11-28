#!/usr/bin/env python3
"""Консистентный бэкап базы бота.

Через sqlite backup API — копия снимается корректно даже если бот
пишет в базу прямо сейчас. Хранит 14 последних копий.

В базе лежат приватные ключи клиентов, поэтому chmod 600 обязателен.
"""

import os
import sqlite3
import sys
import time
from datetime import datetime

DB = "/root/vpnbot/vpnbot.db"
BACKUP_DIR = "/root/vpnbot/backups"
KEEP = 14


def main():
    if not os.path.exists(DB):
        print("базы ещё нет", file=sys.stderr)
        return 0

    os.makedirs(BACKUP_DIR, exist_ok=True)
    os.chmod(BACKUP_DIR, 0o700)

    stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
    target = os.path.join(BACKUP_DIR, f"vpnbot_{stamp}.db")

    src = sqlite3.connect(DB, timeout=30)
    dst = sqlite3.connect(target)
    with dst:
        src.backup(dst)
    dst.close()
    src.close()
    os.chmod(target, 0o600)
    print(f"бэкап: {target} ({os.path.getsize(target)} байт)")

    # ротация
    backups = sorted(
        (f for f in os.listdir(BACKUP_DIR) if f.startswith("vpnbot_")),
        reverse=True,
    )
    for old in backups[KEEP:]:
        os.unlink(os.path.join(BACKUP_DIR, old))
        print(f"удалён старый: {old}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
