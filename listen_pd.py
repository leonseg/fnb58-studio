"""Écoute SEULEMENT (aucune commande de déclenchement) : journalise tout paquet non-mesure
pendant que Léon navigue dans le menu PD du FNB58. Se reconnecte si l'USB tombe.
python listen_pd.py 150"""
import os, sys, time, hid
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fnb58_studio import CMD_INFO, CMD_START, CMD_REFRESH, crc8

secs = float(sys.argv[1]) if len(sys.argv) > 1 else 150
t0 = time.time()


def now():
    return f"{time.time() - t0:6.1f}s"


def connect():
    while time.time() - t0 < secs:
        d = [x for x in hid.enumerate(0x2E3C, 0x5558) if x["interface_number"] == 3]
        if d:
            try:
                h = hid.device()
                h.open_path(d[0]["path"])
                h.set_nonblocking(True)
                for f in (CMD_INFO, CMD_START, CMD_START):
                    h.write(b"\x00" + f)
                    time.sleep(0.05)
                print(f"{now()}  (re)connecté", flush=True)
                return h
            except OSError:
                pass
        time.sleep(0.3)
    return None


seen = set()
counts = {}
ka = 0
lastprint = 0
drops = 0
h = connect()
try:
    while h and time.time() - t0 < secs:
        try:
            if time.time() - ka > 1:
                h.write(b"\x00" + CMD_REFRESH)
                ka = time.time()
            r = h.read(64)
        except OSError:
            drops += 1
            print(f"{now()}  ** USB perdu **", flush=True)
            try:
                h.close()
            except Exception:
                pass
            h = connect()
            continue
        if not r:
            time.sleep(0.002)
            continue
        r = bytes(r)
        counts[r[1]] = counts.get(r[1], 0) + 1
        if r[0] == 0xAA and r[1] == 0x04:
            if time.time() - lastprint > 2:
                v = int.from_bytes(r[2:6], "little") / 1e5
                i = int.from_bytes(r[6:10], "little") / 1e5
                dp = int.from_bytes(r[10:12], "little") / 1e3
                dn = int.from_bytes(r[12:14], "little") / 1e3
                print(f"{now()}  V={v:6.3f} I={i:.3f} D+={dp:.3f} D-={dn:.3f}", flush=True)
                lastprint = time.time()
            continue
        key = r[:40]
        if key not in seen:
            seen.add(key)
            print(f"{now()}  AUTRE type={r[1]:02x} crc_ok={crc8(r[1:63]) == r[63]} {r.hex()}", flush=True)
finally:
    if h:
        h.close()
print("pertes USB :", drops, "| paquets par type :", {f"{k:02x}": v for k, v in counts.items()})
