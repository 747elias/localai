"""Baut localai-main.zip (Windows) und localai-linux.tar.gz (Linux) aus demselben Quellcode.

Legt app/build.json (Git-Commit) bei, damit der Update-Knopf weiss, welche Version installiert ist.
Vorher committen: mit nicht committeten Änderungen bricht das Skript ab (--allow-dirty erzwingt es)."""
import io, json, pathlib, subprocess, sys, tarfile, time, zipfile

root = pathlib.Path(__file__).resolve().parent.parent
(root / "dist").mkdir(exist_ok=True)
out_win = root / "dist" / "localai-main.zip"
out_linux = root / "dist" / "localai-linux.tar.gz"

# .bat: nur ASCII + CRLF
for name in ("start.bat", "stop.bat"):
    p = root / name
    raw = p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    raw.decode("ascii")
    p.write_bytes(raw)
    assert b"\n" not in raw.replace(b"\r\n", b""), name
    print(name, "ASCII+CRLF ok,", raw.count(b"\r\n"), "Zeilen")
# .sh: LF, ausführbar
for name in ("start.sh", "stop.sh"):
    p = root / name
    raw = p.read_bytes()
    assert b"\r" not in raw, name
    p.chmod(0o755)
    print(name, "LF ok,", raw.count(b"\n"), "Zeilen")

common = ["pyproject.toml", "uv.lock", ".python-version"]
app_files = sorted(p for p in (root / "app").rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts and p.name != "build.json")

def git(*a):
    return subprocess.run(["git", *a], cwd=root, capture_output=True, text=True, check=True).stdout.strip()

dirty = git("status", "--porcelain", "--", "app", "start.bat", "stop.bat", "start.sh", "stop.sh", "README.md",
            "README-linux.md", *common)
if dirty and "--allow-dirty" not in sys.argv:
    sys.exit("Nicht committete Änderungen - zuerst committen (oder --allow-dirty):\n" + dirty)
build = json.dumps({"sha": git("rev-parse", "HEAD"), "date": git("log", "-1", "--format=%cI"),
                    "message": git("log", "-1", "--format=%s")[:200]}, ensure_ascii=False, indent=1).encode()
print("Version:", json.loads(build)["sha"][:10], json.loads(build)["message"], "(mit Änderungen!)" if dirty else "")

# ---- Windows-ZIP (Inhalt direkt nach main\)
win = [root / f for f in ["start.bat", "stop.bat", "README.md", *common]] + app_files
with zipfile.ZipFile(out_win, "w", zipfile.ZIP_DEFLATED) as z:
    for f in win:
        z.write(f, f.relative_to(root).as_posix())
    z.writestr("app/build.json", build)
print("ZIP:", out_win, out_win.stat().st_size, "Bytes,", len(win), "Dateien")

# ---- Linux-tar.gz (Ordner localai/, Ausführungsrechte für .sh)
def add(t, src, arc, mode):
    data = src.read_bytes()
    ti = tarfile.TarInfo("localai/" + arc)
    ti.size, ti.mode, ti.mtime = len(data), mode, int(time.time())
    t.addfile(ti, io.BytesIO(data))

with tarfile.open(out_linux, "w:gz") as t:
    d = tarfile.TarInfo("localai"); d.type = tarfile.DIRTYPE; d.mode = 0o755; d.mtime = int(time.time())
    t.addfile(d)
    add(t, root / "start.sh", "start.sh", 0o755)
    add(t, root / "stop.sh", "stop.sh", 0o755)
    add(t, root / "README-linux.md", "README.md", 0o644)
    for f in common:
        add(t, root / f, f, 0o644)
    for f in app_files:
        add(t, f, f.relative_to(root).as_posix(), 0o644)
    ti = tarfile.TarInfo("localai/app/build.json"); ti.size, ti.mode, ti.mtime = len(build), 0o644, int(time.time())
    t.addfile(ti, io.BytesIO(build))
n = len(tarfile.open(out_linux).getnames())
print("TAR:", out_linux, out_linux.stat().st_size, "Bytes,", n, "Einträge")
