#!/usr/bin/env python3
"""Уборка мусорных peer'ов на интерфейсе awg1.

Удаляет тех, кого нет в базе бота И у кого нулевой трафик — то есть
следы неудачных выдач и ручных экспериментов. Peer с трафиком не трогает
никогда: вдруг это живой клиент, потерявшийся из базы.

По умолчанию dry-run. Реально удаляет только с флагом --apply.
"""

import os
import re
import sqlite3
import subprocess
import sys
import tempfile

DB = "/root/vpnbot/vpnbot.db"
IF = "awg1"
AWG_CONF = f"/etc/amnezia/amneziawg/{IF}.conf"


def known_pubs():
    if not os.path.exists(DB):
        return set()
    conn = sqlite3.connect(DB)
    rows = conn.execute("SELECT pub FROM users WHERE pub IS NOT NULL").fetchall()
    conn.close()
    return {r[0] for r in rows}


def live_peers():
    """Возвращает [(pub, rx, tx)] с живого интерфейса."""
    r = subprocess.run(["awg", "show", IF, "dump"], capture_output=True, text=True)
    if r.returncode != 0:
        print(f"awg show не сработал: {r.stderr.strip()}", file=sys.stderr)
        return []
    out = []
    lines = [l for l in r.stdout.strip().split("\n") if l.strip()]
    for line in lines[1:]:
        f = line.split("\t")
        if len(f) >= 7:
            out.append((f[0], int(f[5]), int(f[6])))
    return out


def remove_from_conf(pub):
    with open(AWG_CONF) as f:
        text = f.read()
    parts = re.split(r"(?m)^\[Peer\]\s*$", text)
    header, peers = parts[0], parts[1:]
    keep = ["[Peer]\n" + p.strip("\n") for p in peers if pub not in p]
    new = header.rstrip("\n") + "\n\n" + "\n\n".join(keep) + "\n"

    d = os.path.dirname(AWG_CONF)
    fd, tmp = tempfile.mkstemp(dir=d)
    with os.fdopen(fd, "w") as f:
        f.write(new)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AWG_CONF)


def main():
    apply = "--apply" in sys.argv
    known = known_pubs()
    garbage = []

    for pub, rx, tx in live_peers():
        if pub in known:
            continue
        if rx > 0 or tx > 0:
            print(f"ПРОПУСК (есть трафик): {pub[:16]}… rx={rx} tx={tx}")
            continue
        garbage.append(pub)

    if not garbage:
        print("мусорных peer'ов нет")
        return 0

    for pub in garbage:
        if apply:
            subprocess.run(["awg", "set", IF, "peer", pub, "remove"])
            remove_from_conf(pub)
            print(f"УДАЛЁН: {pub[:16]}…")
        else:
            print(f"[dry-run] удалил бы: {pub[:16]}…")

    if not apply:
        print(f"\nНайдено {len(garbage)}. Для реального удаления: {sys.argv[0]} --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
