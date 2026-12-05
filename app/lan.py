"""Zugriff von anderen Geräten im Heimnetz (Handy, Tablet) - nur für freigegebene MAC-Adressen.

Standard: LocalAI lauscht nur auf 127.0.0.1 (nur dieser Rechner). Ist "Zugriff im Heimnetz" eingeschaltet,
lauscht der Webserver nach einem Neustart auf allen Netzwerkadressen (0.0.0.0). Jede Anfrage, die nicht von
diesem Rechner kommt, wird geprüft: Die MAC-Adresse des Geräts wird aus der ARP-Tabelle des Betriebssystems
gelesen (geht nur im selben Netz, nicht über VPN/Router hinweg) und muss freigegeben sein.

Hinweis: Eine MAC-Adresse lässt sich fälschen - das ist ein Schutz für das eigene Heimnetz, kein Schutz
gegen Angreifer im selben Netz.
"""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from . import config
from .paths import IS_WINDOWS, WEB_PORT

log = logging.getLogger("localai.lan")

_lock = threading.Lock()
RUNTIME: dict[str, Any] = {"bound": "127.0.0.1"}      # Adresse, auf der der Webserver wirklich lauscht
_MAC_CACHE: dict[str, tuple[float, str | None]] = {}   # IP -> (Zeit, MAC)
_OWN: dict[str, Any] = {"t": 0.0, "ips": set()}
PENDING: dict[str, dict[str, Any]] = {}                # abgewiesene Geräte (MAC oder "ip:<ip>") -> Info
SEEN: dict[str, dict[str, Any]] = {}                   # freigegebene Geräte: MAC -> {ip, last}
MAC_RE = re.compile(r"^[0-9a-f]{12}$")


# --------------------------------------------------------------------------- Einstellungen
def enabled() -> bool:
    return bool(config.load().get("lan_enabled"))


def active() -> bool:
    """Lauscht der Webserver gerade im Heimnetz?"""
    return RUNTIME["bound"] == "0.0.0.0"


def bind_host() -> str:
    return "0.0.0.0" if enabled() else "127.0.0.1"


def normalize_mac(mac: str) -> str | None:
    hexs = re.sub(r"[^0-9a-fA-F]", "", str(mac or "")).lower()
    if not MAC_RE.match(hexs) or hexs in ("000000000000", "ffffffffffff"):
        return None
    return ":".join(hexs[i:i + 2] for i in range(0, 12, 2))


def is_random_mac(mac: str) -> bool:
    """Lokal verwaltete (zufällige/private) Adresse, wie sie Handys pro WLAN verwenden."""
    try:
        return bool(int(mac[:2], 16) & 0x02)
    except ValueError:
        return False


def devices() -> list[dict[str, Any]]:
    out = []
    for d in config.load().get("lan_devices") or []:
        mac = normalize_mac(d.get("mac", ""))
        if mac:
            seen = SEEN.get(mac) or {}
            out.append({"mac": mac, "name": str(d.get("name") or "")[:60], "added": d.get("added"),
                        "last_seen": seen.get("last"), "ip": seen.get("ip"), "random": is_random_mac(mac)})
    return out


def _save_devices(items: list[dict[str, Any]]) -> None:
    config.save({"lan_devices": [{"mac": d["mac"], "name": d.get("name", ""), "added": d.get("added")}
                                 for d in items]})


def add_device(mac: str, name: str = "") -> dict[str, Any]:
    m = normalize_mac(mac)
    if not m:
        raise ValueError("Ungültige MAC-Adresse. Beispiel: 3c:22:fb:12:ab:9e")
    items = devices()
    for d in items:
        if d["mac"] == m:
            if name:
                d["name"] = name.strip()[:60]
            break
    else:
        label = name.strip()[:60] or (PENDING.get(m) or {}).get("label") or "Gerät"
        items.append({"mac": m, "name": label, "added": time.time()})
    _save_devices(items)
    PENDING.pop(m, None)
    return {"mac": m}


def remove_device(mac: str) -> None:
    m = normalize_mac(mac)
    _save_devices([d for d in devices() if d["mac"] != m])
    SEEN.pop(m or "", None)


def rename_device(mac: str, name: str) -> None:
    m = normalize_mac(mac)
    items = devices()
    for d in items:
        if d["mac"] == m:
            d["name"] = name.strip()[:60]
    _save_devices(items)


# --------------------------------------------------------------------------- eigene Adressen
def own_ips() -> set[str]:
    """IPv4-Adressen dieses Rechners (Zugriff über die eigene Netzwerkadresse gilt als lokal)."""
    now = time.time()
    if now - _OWN["t"] < 30:
        return _OWN["ips"]
    ips: set[str] = set()
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and a.address:
                    ips.add(a.address)
    except Exception:  # noqa: BLE001
        pass
    p = primary_ip()
    if p:
        ips.add(p)
    _OWN.update({"t": now, "ips": ips})
    return ips


def primary_ip() -> str | None:
    """Adresse dieses Rechners im Heimnetz (die Schnittstelle zum Router). Es wird nichts gesendet."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.0.2.1", 9))  # Dokumentations-Adresse: UDP "connect" wählt nur die Route
        ip = s.getsockname()[0]
        return None if ip.startswith(("127.", "0.")) else ip
    except OSError:
        return None
    finally:
        s.close()


def lan_urls() -> list[str]:
    """Adressen, unter denen andere Geräte LocalAI erreichen (primäre zuerst)."""
    p = primary_ip()
    ips = [p] if p else []
    for ip in sorted(own_ips()):
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if a.is_private and not a.is_loopback and not a.is_link_local and ip not in ips:
            ips.append(ip)
    return [f"http://{ip}:{WEB_PORT}" for ip in ips]


def _clean_ip(ip: str) -> str:
    return ip[7:] if ip.startswith("::ffff:") else ip


def is_local(ip: str) -> bool:
    ip = _clean_ip(ip or "")
    if ip in ("", "::1", "localhost", "testclient") or ip.startswith("127."):
        return True
    return ip in own_ips()


# --------------------------------------------------------------------------- MAC nachschlagen
def _mac_windows(ip: str) -> str | None:
    import ctypes
    import struct

    try:
        dest = struct.unpack("<I", socket.inet_aton(ip))[0]
        buf = (ctypes.c_ubyte * 8)()
        ln = ctypes.c_ulong(8)
        r = ctypes.windll.iphlpapi.SendARP(ctypes.c_ulong(dest), ctypes.c_ulong(0), ctypes.byref(buf),  # type: ignore[attr-defined]
                                            ctypes.byref(ln))
        if r == 0 and ln.value >= 6:
            return normalize_mac("".join(f"{b:02x}" for b in buf[:6]))
    except Exception as exc:  # noqa: BLE001
        log.debug("SendARP %s: %s", ip, exc)
    return None


def _mac_linux(ip: str) -> str | None:
    try:
        for line in Path("/proc/net/arp").read_text().splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[0] == ip and parts[2] != "0x0":
                return normalize_mac(parts[3])
    except OSError:
        pass
    try:
        out = subprocess.run(["ip", "neigh", "show", ip], capture_output=True, text=True, timeout=2).stdout
        m = re.search(r"lladdr\s+([0-9a-fA-F:]{17})", out)
        if m:
            return normalize_mac(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def mac_of(ip: str) -> str | None:
    ip = _clean_ip(ip)
    now = time.time()
    hit = _MAC_CACHE.get(ip)
    if hit and now - hit[0] < (20 if hit[1] else 5):
        return hit[1]
    try:
        if ipaddress.ip_address(ip).version != 4:
            return None
    except ValueError:
        return None
    mac = _mac_windows(ip) if IS_WINDOWS else _mac_linux(ip)
    _MAC_CACHE[ip] = (now, mac)
    if len(_MAC_CACHE) > 500:
        _MAC_CACHE.clear()
    return mac


def device_label(ua: str) -> str:
    u = ua or ""
    for key, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android-Gerät"),
                       ("Windows", "Windows-PC"), ("Macintosh", "Mac"), ("CrOS", "Chromebook"), ("Linux", "Linux-PC")):
        if key in u:
            return label
    return "Gerät"


def check(ip: str, ua: str = "") -> tuple[bool, str | None]:
    """Darf dieses (fremde) Gerät zugreifen? -> (erlaubt, MAC)."""
    ip = _clean_ip(ip)
    mac = mac_of(ip)
    allowed = {d["mac"] for d in devices()}
    now = time.time()
    if mac and mac in allowed:
        SEEN[mac] = {"ip": ip, "last": now}
        return True, mac
    key = mac or f"ip:{ip}"
    with _lock:
        p = PENDING.setdefault(key, {"mac": mac, "ip": ip, "first": now, "count": 0})
        lbl = device_label(ua)
        p.update({"ip": ip, "last": now, "count": p["count"] + 1})
        if lbl != "Gerät" or not p.get("label"):
            p["label"] = lbl
        if len(PENDING) > 20:  # älteste Anfragen vergessen
            for k in sorted(PENDING, key=lambda k: PENDING[k]["last"])[:len(PENDING) - 20]:
                PENDING.pop(k, None)
    if p["count"] == 1:
        log.info("Zugriff abgewiesen: %s (%s, MAC %s)", ip, device_label(ua), mac or "unbekannt")
    return False, mac


def pending() -> list[dict[str, Any]]:
    cutoff = time.time() - 24 * 3600
    allowed = {d["mac"] for d in devices()}
    out = [dict(v, random=bool(v.get("mac") and is_random_mac(v["mac"]))) for v in PENDING.values()
           if v["last"] > cutoff and v.get("mac") not in allowed]
    return sorted(out, key=lambda v: -v["last"])


def status(local: bool) -> dict[str, Any]:
    return {"enabled": enabled(), "active": active(), "restart_needed": enabled() != active(),
            "urls": lan_urls() if active() else [], "port": WEB_PORT, "devices": devices() if local else [],
            "pending": pending() if local else [], "local": local, "windows": IS_WINDOWS}


BLOCKED_HTML = """<!DOCTYPE html>
<html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>LocalAI - nicht freigegeben</title>
<style>
body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:#0f1115;color:#e7e9ee;
display:flex;min-height:100vh;align-items:center;justify-content:center;padding:20px;box-sizing:border-box}}
.box{{max-width:440px;width:100%;background:#181b22;border:1px solid #2a2f3a;border-radius:14px;padding:22px}}
h1{{font-size:20px;margin:0 0 12px}} p{{line-height:1.5;color:#b8bdc9;margin:10px 0}}
.mac{{font-family:ui-monospace,Consolas,monospace;font-size:18px;background:#0f1115;border-radius:8px;padding:10px 12px;
margin:10px 0;color:#fff;word-break:break-all}}
button{{width:100%;margin-top:14px;padding:14px;font-size:16px;border:0;border-radius:10px;background:#6d5dfc;color:#fff}}
</style></head><body><div class="box">
<h1>&#128274; Dieses Gerät ist nicht freigegeben</h1>
{body}
<button onclick="location.reload()">Erneut versuchen</button>
</div></body></html>"""


def blocked_page(mac: str | None, ip: str) -> str:
    if mac:
        body = (f"<p>Geräteadresse (MAC):</p><div class=\"mac\">{mac}</div>"
                "<p>Am Laptop unter <b>Einstellungen &amp; System &rarr; Zugriff von anderen Geräten</b> "
                "dieses Gerät freigeben (es steht dort unter „Anfragen“). Danach hier auf „Erneut versuchen“ tippen.</p>")
    else:
        body = (f"<p>Die Geräteadresse (MAC) von {ip} konnte nicht ermittelt werden.</p>"
                "<p>Das Gerät muss im <b>selben WLAN/Netz</b> wie der Laptop sein – nicht über VPN, mobile Daten "
                "oder ein Gäste-WLAN.</p>")
    return BLOCKED_HTML.format(body=body)
