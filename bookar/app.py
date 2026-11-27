"""bookar: upload an ebook -> TOC tree -> key takeaways / summary of one item -> read aloud.

A plain program in which some steps are `pi -p` on DeepSeek (API key + model set on the settings page):
  convert   source.epub|pdf -> toc.json + text/<id>.txt   (agentic, prompts/convert.md; edge cases -> notes.md)
            pi runs on the host, but its only tools (bookar/pi_sandbox.ts: read, write, edit, shell) act inside a
            Docker sandbox (sandbox/Dockerfile: no network, no credentials, only the book's directory at /work)
  generate  item text -> takeaways | summary              (no tools, prompts/<kind>.md)
pi gets its own config dir (data/pi), so none of the user's ~/.pi settings, extensions or credentials apply.
Everything is content-addressed on disk under data/, so nothing is generated twice:
  books/<sha256(file)>/                               re-upload = same book
  outputs/<sha256(text, kind, prompt, model)>.json    same text + same prompt = same output
  audio/<sha256(spoken text, voice, rate)>.wav        same output = same audio
"""
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("BOOKAR_DATA") or ROOT / "data")
BOOKS, OUTPUTS, AUDIO, SCRATCH = DATA / "books", DATA / "outputs", DATA / "audio", DATA / "scratch"
PROMPTS = ROOT / "prompts"
SETTINGS = DATA / "settings.json"
PI_HOME = DATA / "pi"
PI = os.environ.get("BOOKAR_PI") or shutil.which("pi") or str(Path.home() / ".pi/agent/bin/pi")
MODELS = ("deepseek-v4-pro", "deepseek-flash")
SANDBOX_TOOLS = "sandbox_read,sandbox_write,sandbox_edit,sandbox_bash"
VITTS_URL = os.environ.get("VITTS_URL", "http://127.0.0.1:47213").rstrip("/")
VITTS_VOICE = os.environ.get("VITTS_VOICE", "Thiền Tâm Đức")
VITTS_HEADERS = {"Authorization": f"Bearer {os.environ['VITTS_API_KEY']}"} if os.environ.get("VITTS_API_KEY") else {}
SANDBOX_IMAGE = "bookar-sandbox"
SAMPLE_RATE = 24000
KINDS = ("takeaways", "summary")
MAX_INPUT_CHARS = 250_000  # longer items are summarized part by part, then combined
MAX_TTS_CHARS = 15_000     # vi-tts refuses input over 20,000

for d in (BOOKS, OUTPUTS, AUDIO, SCRATCH, PI_HOME):
    d.mkdir(parents=True, exist_ok=True)

app = FastAPI(title="bookar")


def sha(*parts: str) -> str:
    return hashlib.sha256("\x00".join(parts).encode()).hexdigest()


def write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + f".{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1))
    tmp.replace(path)


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def lock_for(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


# ---------------------------------------------------------------- settings + pi -p

def settings() -> dict:
    s = read_json(SETTINGS, {})
    return {"deepseek_api_key": s.get("deepseek_api_key") or os.environ.get("DEEPSEEK_API_KEY", ""),
            "model": s.get("model") if s.get("model") in MODELS else MODELS[0]}


def pi(args: list[str], stdin: str, cwd: Path, timeout: int, env: dict | None = None) -> str:
    s = settings()
    if not s["deepseek_api_key"]:
        raise RuntimeError("Chưa có DeepSeek API key: mở Cài đặt để nhập.")
    # Nothing of a parent agent session (Claude Code, another pi) leaks into the child.
    child_env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "PI_", "AI_AGENT"))}
    child_env.update(PI_CODING_AGENT_DIR=str(PI_HOME), PI_SKIP_VERSION_CHECK="1", PI_TELEMETRY="0",
                     DEEPSEEK_API_KEY=s["deepseek_api_key"], **(env or {}))
    cmd = [PI, "-p", "--no-session", "--no-extensions", "--no-skills", "--no-prompt-templates", "--no-themes",
           "--no-context-files", "--no-mcp", "--no-approve", "--model", f"deepseek/{s['model']}"]
    r = subprocess.run(cmd + args, input=stdin, text=True, capture_output=True, cwd=cwd, env=child_env, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"pi -p exited {r.returncode}: {(r.stderr + r.stdout).strip()[-2000:]}")
    return r.stdout.strip()


class SettingsIn(BaseModel):
    deepseek_api_key: str | None = None  # None or "": keep the saved key
    model: str | None = None


def settings_view() -> dict:
    s, saved = settings(), read_json(SETTINGS, {})
    key = s["deepseek_api_key"]
    return {"has_key": bool(key), "key_hint": f"…{key[-4:]}" if key else "", "model": s["model"], "models": MODELS,
            "key_from_env": bool(key) and not saved.get("deepseek_api_key")}


@app.get("/api/settings")
def get_settings():
    return settings_view()


@app.put("/api/settings")
def put_settings(body: SettingsIn):
    with lock_for("settings"):
        s = read_json(SETTINGS, {})
        if body.deepseek_api_key and body.deepseek_api_key.strip():
            s["deepseek_api_key"] = body.deepseek_api_key.strip()
        if body.model is not None:
            if body.model not in MODELS:
                raise HTTPException(400, "unknown model")
            s["model"] = body.model
        write_json(SETTINGS, s)
        SETTINGS.chmod(0o600)
    return settings_view()


@app.post("/api/settings/test")
def test_settings():
    try:
        out = pi(["--no-tools", "--thinking", "off", "--system-prompt", "Reply with exactly: OK"], "ping", SCRATCH, 120)
        return {"ok": True, "reply": out[:200]}
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- books

def book_dir(book_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", book_id) or not (BOOKS / book_id).is_dir():
        raise HTTPException(404, "book not found")
    return BOOKS / book_id


def read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def walk(items):
    for it in items:
        yield it
        yield from walk(it.get("children") or [])


def own_text(bdir: Path, item: dict) -> str:
    p = bdir / "text" / f"{item['id']}.txt"
    if not p.is_file() or not p.resolve().is_relative_to(bdir.resolve()):  # sandboxed code wrote these: follow no symlink out
        return ""
    return p.read_text(errors="replace").strip()


def subtree_text(bdir: Path, item: dict) -> str:
    return "\n\n".join(t for t in (own_text(bdir, n) for n in walk([item])) if t)


def validate(bdir: Path) -> None:
    """The convert step is an LLM: check what it produced before calling the book ready."""
    toc = json.loads((bdir / "toc.json").read_text())
    nodes = list(walk(toc["items"]))
    if not nodes:
        raise ValueError("toc.json has no items")
    ids = [n["id"] for n in nodes]
    if len(set(ids)) != len(ids) or not all(isinstance(i, str) and re.fullmatch(r"[\w-]+", i) for i in ids):
        raise ValueError("toc.json ids are not unique simple strings")
    if not all(isinstance(n.get("title"), str) and n["title"].strip() for n in nodes):
        raise ValueError("toc.json has an item without a title")
    if sum(len(own_text(bdir, n)) for n in nodes) < 500:
        raise ValueError("almost no text was extracted")


def docker(*args: str, timeout: int = 60) -> str:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {(r.stderr or r.stdout).strip()[-1500:]}")
    return r.stdout.strip()


def start_sandbox(bdir: Path) -> str:
    with lock_for("sandbox-image"):
        if subprocess.run(["docker", "image", "inspect", SANDBOX_IMAGE], capture_output=True).returncode != 0:
            docker("build", "-t", SANDBOX_IMAGE, str(ROOT / "sandbox"), timeout=20 * 60)
    name = f"bookar-convert-{bdir.name[:16]}"
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)  # left over from a crash
    docker("run", "-d", "--rm", "--name", name, "--network", "none", "--read-only", "--tmpfs", "/tmp:exec",
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", "256", "--memory", "2g",
           "--cpus", "2", "--user", f"{os.getuid()}:{os.getgid()}", "-v", f"{bdir.resolve()}:/work", SANDBOX_IMAGE,
           "sleep", "3600")  # the container outlives a killed server by an hour at most
    return name


def convert(bdir: Path) -> None:
    status = bdir / "status.json"
    box = None
    try:
        for name in ("toc.json", "text", "error.txt", "convert.py", "notes.md", "convert.log"):  # a retry starts clean
            p = bdir / name
            shutil.rmtree(p) if p.is_dir() and not p.is_symlink() else p.unlink(missing_ok=True)
        box = start_sandbox(bdir)
        log = pi(["-e", str(ROOT / "bookar" / "pi_sandbox.ts"), "--no-builtin-tools", "--tools", SANDBOX_TOOLS,
                  "--thinking", "medium"],
                 (PROMPTS / "convert.md").read_text(), cwd=bdir, timeout=45 * 60, env={"BOOKAR_SANDBOX": box})
        (bdir / "convert.log").write_text(log)
        if (bdir / "error.txt").is_file():
            raise ValueError((bdir / "error.txt").read_text().strip()[:1000])
        validate(bdir)
        write_json(status, {"status": "ready"})
    except Exception as e:  # noqa: BLE001 - whatever went wrong, the user sees it on the page
        write_json(status, {"status": "error", "error": f"{type(e).__name__}: {e}"[:3000]})
    finally:
        if box:
            subprocess.run(["docker", "rm", "-f", box], capture_output=True)


def book_info(bdir: Path, full: bool = False) -> dict:
    meta = read_json(bdir / "meta.json", {})
    st = read_json(bdir / "status.json", {"status": "error", "error": "no status"})
    toc = read_json(bdir / "toc.json", {}) if st["status"] == "ready" else {}
    info = {"id": bdir.name, "filename": meta.get("filename", ""), "uploaded_at": meta.get("uploaded_at", 0),
            "title": toc.get("title") or meta.get("filename", ""), "author": toc.get("author", ""), **st}
    if full:
        def shape(it):
            return {"id": it["id"], "title": it["title"], "chars": len(subtree_text(bdir, it)),
                    "children": [shape(c) for c in it.get("children") or []]}
        info["items"] = [shape(it) for it in toc.get("items", [])]
        notes = bdir / "notes.md"
        info["notes"] = notes.read_text(errors="replace") if notes.is_file() else ""
    return info


@app.on_event("startup")
def mark_interrupted() -> None:
    for st in BOOKS.glob("*/status.json"):
        if read_json(st, {}).get("status") == "converting":
            write_json(st, {"status": "error", "error": "Server restarted during conversion. Upload the file again to retry."})


@app.post("/api/books")
def upload(file: UploadFile):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".epub", ".pdf"):
        raise HTTPException(400, "Chỉ nhận .epub hoặc .pdf")
    data = file.file.read()
    if not data:
        raise HTTPException(400, "File rỗng")
    book_id = hashlib.sha256(data).hexdigest()
    bdir = BOOKS / book_id
    with lock_for(book_id):
        st = read_json(bdir / "status.json", {})
        if st.get("status") not in ("ready", "converting"):  # new book, or retry after an error
            bdir.mkdir(exist_ok=True)
            (bdir / f"source{ext}").write_bytes(data)
            write_json(bdir / "meta.json", {"filename": file.filename, "uploaded_at": int(time.time())})
            write_json(bdir / "status.json", {"status": "converting", "started_at": int(time.time())})
            threading.Thread(target=convert, args=(bdir,), daemon=True).start()
    return book_info(bdir)


@app.get("/api/books")
def list_books():
    return sorted((book_info(d) for d in BOOKS.iterdir() if d.is_dir()), key=lambda b: -b["uploaded_at"])


@app.get("/api/books/{book_id}")
def get_book(book_id: str):
    return book_info(book_dir(book_id), full=True)


# ---------------------------------------------------------------- outputs

def norm(text: str) -> str:
    return " ".join(text.split())


def output_key(text: str, kind: str) -> str:
    return sha(norm(text), kind, (PROMPTS / f"{kind}.md").read_text(), f"deepseek/{settings()['model']}")


def chunks(text: str, limit: int) -> list[str]:
    out, cur = [], ""
    for para in re.split(r"\n\s*\n", text):
        while len(para) > limit:  # a single monster paragraph: cut at the last sentence end (or space) before the limit
            cut = max(para.rfind(". ", 0, limit), para.rfind(" ", 0, limit))
            cut = cut + 1 if cut > limit // 2 else limit
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:cut])
            para = para[cut:].lstrip()
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    return out + [cur] if cur.strip() else out


def generate(text: str, kind: str, parts, force: bool = False) -> dict:
    """parts() -> [(title, text, parts)]: how to split this text when it is too long for one call."""
    key = output_key(text, kind)
    path = OUTPUTS / f"{key}.json"
    with lock_for(key):  # a second click on the same item waits for the first instead of paying twice
        if not force and (hit := read_json(path)):
            return {**hit, "cached": True}
        if len(text) <= MAX_INPUT_CHARS:
            source = text
        else:  # map-reduce; the per-part summaries are cached under their own keys
            source = "(Dưới đây là bản tóm tắt từng phần con, theo thứ tự.)\n\n" + "\n\n".join(
                f"## {title}\n\n{generate(t, 'summary', p)['text']}" for title, t, p in parts())
        out = pi(["--no-tools", "--thinking", "off", "--system-prompt", (PROMPTS / f"{kind}.md").read_text()],
                 source, cwd=SCRATCH, timeout=15 * 60)
        if not out:
            raise RuntimeError("pi -p returned nothing")
        rec = {"key": key, "kind": kind, "text": out, "model": f"deepseek/{settings()['model']}",
               "created_at": int(time.time())}
        write_json(path, rec)
        return {**rec, "cached": False}


def text_parts(text: str):
    return lambda: [(f"Đoạn {i + 1}", c, text_parts(c)) for i, c in enumerate(chunks(text, MAX_INPUT_CHARS))]


def item_parts(bdir: Path, item: dict):
    def parts():
        kids = item.get("children") or []
        if not kids:
            return text_parts(own_text(bdir, item))()
        own = own_text(bdir, item)
        head = [("Mở đầu", own, text_parts(own))] if own else []
        return head + [(k["title"], subtree_text(bdir, k), item_parts(bdir, k)) for k in kids if subtree_text(bdir, k)]
    return parts


def find_item(book_id: str, item_id: str):
    bdir = book_dir(book_id)
    toc = read_json(bdir / "toc.json", {})
    item = next((n for n in walk(toc.get("items", [])) if n["id"] == item_id), None)
    if not item:
        raise HTTPException(404, "item not found")
    return bdir, item


@app.get("/api/books/{book_id}/items/{item_id}/outputs")
def cached_outputs(book_id: str, item_id: str):
    bdir, item = find_item(book_id, item_id)
    text = subtree_text(bdir, item)
    return {k: read_json(OUTPUTS / f"{output_key(text, k)}.json") for k in KINDS}


@app.post("/api/books/{book_id}/items/{item_id}/outputs/{kind}")
def make_output(book_id: str, item_id: str, kind: str, force: bool = False):
    if kind not in KINDS:
        raise HTTPException(404, "unknown kind")
    bdir, item = find_item(book_id, item_id)
    text = subtree_text(bdir, item)
    if not text:
        raise HTTPException(422, "Mục này không có nội dung")
    try:
        return generate(text, kind, item_parts(bdir, item), force)
    except (RuntimeError, subprocess.TimeoutExpired) as e:
        raise HTTPException(502, str(e)) from e


# ---------------------------------------------------------------- speech (vi-tts)

def spoken(md: str) -> str:
    lines = []
    for line in md.splitlines():
        line = re.sub(r"^\s*(#{1,6}|[-*+]|\d+[.)])\s+", "", line)
        line = re.sub(r"[*_`]+", "", line).strip()
        if line:
            lines.append(line if line[-1] in ".!?:;…" else line + ".")
    return "\n\n".join(lines)


def wav_header(data_bytes: int) -> bytes:
    riff = min(36 + data_bytes, 0xFFFFFFFF)
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", riff, b"WAVE", b"fmt ", 16, 1, 1,
                       SAMPLE_RATE, SAMPLE_RATE * 2, 2, 16, b"data", min(data_bytes, 0xFFFFFFFF))


def speak(text: str, final: Path):
    """Stream PCM from vi-tts to the browser as it is made, and keep a copy; only a complete copy becomes the cache."""
    part = final.with_name(f"{final.name}.{uuid.uuid4().hex}.part")
    done = False
    lk = lock_for(f"speak-{final.name}")
    lk.acquire()
    try:
        with open(part, "wb") as f, httpx.Client(timeout=httpx.Timeout(10, read=600), headers=VITTS_HEADERS) as c:
            yield wav_header(0xFFFFFFFF)  # length unknown yet: plays while it streams
            for piece in chunks(text, MAX_TTS_CHARS):
                body = {"input": piece, "response_format": "pcm", "sample_rate": SAMPLE_RATE}
                if VITTS_VOICE:
                    body["voice"] = VITTS_VOICE
                with c.stream("POST", f"{VITTS_URL}/v1/audio/speech", json=body) as r:
                    if r.status_code != 200:
                        raise RuntimeError(f"vi-tts {r.status_code}: {r.read()[:500]!r}")
                    for b in r.iter_bytes():
                        f.write(b)
                        yield b
        tmp = part.with_suffix(".wav")
        with open(tmp, "wb") as out, open(part, "rb") as src:
            out.write(wav_header(part.stat().st_size))
            shutil.copyfileobj(src, out)
        tmp.replace(final)
        done = True
    finally:
        lk.release()
        part.unlink(missing_ok=True)
        if not done:
            print(f"speak: incomplete, not cached: {final.name}", file=sys.stderr)


@app.get("/api/tts/health")
def tts_health():
    try:
        httpx.get(f"{VITTS_URL}/health", timeout=3).raise_for_status()
        return {"ok": True}
    except httpx.HTTPError as e:
        return {"ok": False, "url": VITTS_URL, "error": str(e)}


def audio_target(key: str) -> tuple[str, Path]:
    rec = read_json(OUTPUTS / f"{key}.json") if re.fullmatch(r"[0-9a-f]{64}", key) else None
    if not rec:
        raise HTTPException(404, "output not found")
    text = spoken(rec["text"])
    return text, AUDIO / f"{sha(text, VITTS_VOICE, str(SAMPLE_RATE))}.wav"


@app.get("/api/audio/{key}.mp3")
def audio_mp3(key: str):
    """The whole audio as one mp3 file (made from the cached wav; speaks it first if nobody has yet)."""
    text, final = audio_target(key)
    mp3 = final.with_suffix(".mp3")
    if not mp3.is_file():
        if not final.is_file():
            try:
                for _ in speak(text, final):
                    pass
            except (RuntimeError, httpx.HTTPError) as e:
                raise HTTPException(502, f"vi-tts: {e}")
        tmp = mp3.with_name(f"{mp3.name}.{uuid.uuid4().hex}.part")
        try:
            r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(final), "-codec:a", "libmp3lame", "-b:a", "64k",
                                "-f", "mp3", str(tmp)], capture_output=True, text=True)
            if r.returncode:
                raise HTTPException(500, f"ffmpeg: {r.stderr[-500:]}")
            tmp.replace(mp3)
        finally:
            tmp.unlink(missing_ok=True)
    return FileResponse(mp3, media_type="audio/mpeg")


@app.get("/api/audio/{key}")
def audio(key: str):
    text, final = audio_target(key)
    lk = lock_for(f"speak-{final.name}")
    if not final.is_file() and lk.locked():  # usually the player's prefetch of this item: wait for it, don't speak twice
        with lk:
            pass
    if final.is_file():
        return FileResponse(final, media_type="audio/wav")
    return StreamingResponse(speak(text, final), media_type="audio/wav")


app.mount("/", StaticFiles(directory=ROOT / "static", html=True), name="static")
