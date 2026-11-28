#!/usr/bin/env python3
"""Накопительный учёт трафика AmneziaWG.

Счётчики ядра эфемерны — сбрасываются при перезапуске интерфейса. Скрипт
раз в 5 минут читает `awg show awg1 dump` и копит дельты в traffic_totals.
Если текущий счётчик меньше сохранённого — интерфейс перезапускался,
значит дельта равна всему текущему счётчику.
"""

import os
import sqlite3
import subprocess
import sys

DB = "/root/vpnbot/vpnbot.db"
IF = "awg1"


def main():
    r = subprocess.run(["awg", "show", IF, "dump"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"awg show не сработал: {r.stderr.strip()}", file=sys.stderr)
        return 1

    lines = [l for l in r.stdout.strip().split("\n") if l.strip()]
    if len(lines) < 2:
        return 0

    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS traffic_totals (
        pub TEXT PRIMARY KEY, total_dn INTEGER DEFAULT 0, total_up INTEGER DEFAULT 0,
        last_dn INTEGER DEFAULT 0, last_up INTEGER DEFAULT 0)""")

    # первая строка — сам интерфейс, дальше peers
    for line in lines[1:]:
        f = line.split("\t")
        if len(f) < 7:
            continue
        pub, rx, tx = f[0], int(f[5]), int(f[6])

        row = c.execute("SELECT * FROM traffic_totals WHERE pub=?", (pub,)).fetchone()
        if row is None:
            c.execute("""INSERT INTO traffic_totals (pub, total_dn, total_up, last_dn, last_up)
                         VALUES (?,?,?,?,?)""", (pub, rx, tx, rx, tx))
            continue

        d_dn = rx - row["last_dn"] if rx >= row["last_dn"] else rx
        d_up = tx - row["last_up"] if tx >= row["last_up"] else tx

        c.execute("""UPDATE traffic_totals
                     SET total_dn=total_dn+?, total_up=total_up+?, last_dn=?, last_up=?
                     WHERE pub=?""",
                  (d_dn, d_up, rx, tx, pub))

    conn.commit()
    conn.close()
    os.chmod(DB, 0o600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
