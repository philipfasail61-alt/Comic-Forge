"""ComicForge - comic book generator (FastAPI + SQLite)."""
import base64
import io
import ipaddress
import os
import secrets
import socket
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from starlette.middleware.sessions import SessionMiddleware

E = os.environ.get
SECRET_KEY = E("SECRET_KEY", "dev-only-change-me")
GOOGLE_CLIENT_ID = E("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = E("GOOGLE_CLIENT_SECRET", "")
OPENAI_API_KEY = E("OPENAI_API_KEY", "")
IMAGE_MODEL = E("IMAGE_MODEL", "gpt-image-2.5")
CHAT_MODEL = E("CHAT_MODEL", "gpt-4o-mini")
ADMIN_EMAILS = {x.strip().lower() for x in E("ADMIN_EMAILS", "").split(",") if x.strip()}
BASE_URL = E("BASE_URL", "").rstrip("/")
LOGO = E("LOGO", "✴️")
DEV = E("DEV", "0") == "1"

SIGNUP_GEMS = int(E("SIGNUP_GEMS", "1200"))
DAILY_GEMS = int(E("DAILY_GEMS", "200"))
GEN_COST = int(E("GEN_COST", "10"))
AD_GEMS = int(E("AD_GEMS", "25"))
AD_LIMIT = int(E("AD_LIMIT", "3"))
AD_BONUS_ALL = int(E("AD_BONUS_ALL", "100"))
AD_SECONDS = int(E("AD_SECONDS", "15"))

DATA = Path(E("DATA_DIR") or ("/data" if os.access("/data", os.W_OK) else "./data"))
(DATA / "images").mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "comic.db"

STYLES = {
    "classic": "classic American superhero comic book art, bold black ink outlines, halftone dots, vivid flat colors",
    "manga": "black-and-white manga style, screentones, dynamic speed lines, expressive characters",
    "noir": "gritty noir graphic novel, heavy shadows, high-contrast ink, limited red accent",
    "retro": "1960s pop-art comic, Ben-Day dots, limited CMYK palette, retro lettering",
    "european": "European ligne claire bande dessinée, clean lines, flat watercolor-like colors",
    "cartoon": "playful modern cartoon comic, rounded shapes, bright colors, friendly characters",
}
LAYOUTS = {
    "single": "a single full-page comic panel",
    "strip3": "a horizontal comic strip with 3 panels",
    "page4": "a comic book page with 4 panels",
    "page6": "a comic book page with 6 panels of varied sizes",
}
SIZES = {"square": "1024x1024", "portrait": "1024x1536", "landscape": "1536x1024"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  email TEXT PRIMARY KEY, name TEXT, picture TEXT, gems INTEGER NOT NULL DEFAULT 0,
  created REAL, last_daily TEXT, ads_day TEXT, ads_count INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, email TEXT, action TEXT,
  detail TEXT, delta INTEGER DEFAULT 0, ip TEXT);
CREATE TABLE IF NOT EXISTS images(
  id TEXT PRIMARY KEY, email TEXT, author TEXT, prompt TEXT, title TEXT,
  created REAL, public INTEGER NOT NULL DEFAULT 0, likes INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS likes(image_id TEXT, email TEXT, PRIMARY KEY(image_id, email));
CREATE TABLE IF NOT EXISTS ad_tokens(token TEXT PRIMARY KEY, email TEXT, ts REAL, used INTEGER DEFAULT 0);
"""


def conn():
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


with conn() as _c:
    _c.executescript(SCHEMA)


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def ip_of(request: Request):
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else ""))


def log(c, email, action, detail="", delta=0, ip=""):
    c.execute(
        "INSERT INTO logs(ts,email,action,detail,delta,ip) VALUES(?,?,?,?,?,?)",
        (time.time(), email, action, str(detail)[:500], delta, ip),
    )


def add_gems(c, email, n, action, detail="", ip=""):
    c.execute("UPDATE users SET gems=gems+? WHERE email=?", (n, email))
    log(c, email, action, detail, n, ip)


def spend(c, email, n, action, detail="", ip=""):
    cur = c.execute("UPDATE users SET gems=gems-? WHERE email=? AND gems>=?", (n, email, n))
    if cur.rowcount == 0:
        raise HTTPException(402, "Not enough gems. Earn more in the Gems tab.")
    log(c, email, action, detail, -n, ip)


def current_user(request: Request, c):
    email = request.session.get("email")
    if not email:
        raise HTTPException(401, "Please sign in with Google.")
    row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        request.session.clear()
        raise HTTPException(401, "Please sign in with Google.")
    t = today()
    if row["last_daily"] != t:  # new day -> daily bonus (first day is covered by the signup gift)
        add_gems(c, email, DAILY_GEMS, "daily_bonus", t)
        c.execute("UPDATE users SET last_daily=? WHERE email=?", (t, email))
    if row["ads_day"] != t:
        c.execute("UPDATE users SET ads_day=?, ads_count=0 WHERE email=?", (t, email))
    c.commit()
    return dict(c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone())


def require_admin(request: Request, c):
    u = current_user(request, c)
    if u["email"] not in ADMIN_EMAILS:
        raise HTTPException(403, "Admins only.")
    return u


async def openai(path, payload, timeout=240):
    if not OPENAI_API_KEY:
        raise HTTPException(503, "Server is missing OPENAI_API_KEY.")
    async with httpx.AsyncClient(timeout=timeout) as h:
        r = await h.post(
            f"https://api.openai.com/v1/{path}",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json=payload,
        )
    if r.status_code >= 400:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:200]
        raise HTTPException(502, f"AI provider error: {msg}")
    return r.json()


app = FastAPI(title="ComicForge")
app.add_middleware(
    SessionMiddleware,
    secret_key=SECRET_KEY,
    same_site="lax" if DEV else "none",  # "none" so login works inside the Hugging Face iframe
    https_only=not DEV,
    max_age=60 * 60 * 24 * 30,
)

oauth = OAuth()
oauth.register(
    "google",
    client_id=GOOGLE_CLIENT_ID,
    client_secret=GOOGLE_CLIENT_SECRET,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)


# ---------------------------------------------------------------- auth
@app.get("/auth/login")
async def login(request: Request):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(503, "Google login is not configured (GOOGLE_CLIENT_ID).")
    base = BASE_URL or str(request.base_url).rstrip("/")
    return await oauth.google.authorize_redirect(request, base + "/auth/callback")


@app.get("/auth/callback")
async def callback(request: Request):
    token = await oauth.google.authorize_access_token(request)
    info = token.get("userinfo") or {}
    email = (info.get("email") or "").lower()
    if not email or not info.get("email_verified", False):
        raise HTTPException(403, "Google account email is not verified.")
    ip = ip_of(request)
    with conn() as c:
        if not c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            c.execute(
                "INSERT INTO users(email,name,picture,gems,created,last_daily,ads_day,ads_count) VALUES(?,?,?,?,?,?,?,0)",
                (email, info.get("name", email), info.get("picture", ""), 0, time.time(), today(), today()),
            )
            add_gems(c, email, SIGNUP_GEMS, "signup_gift", "", ip)
        else:
            c.execute("UPDATE users SET name=?, picture=? WHERE email=?", (info.get("name", email), info.get("picture", ""), email))
        log(c, email, "login", "", 0, ip)
    request.session["email"] = email
    return RedirectResponse("/")


@app.get("/auth/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/")


@app.get("/api/config")
async def config():
    return {
        "logo": LOGO, "google": bool(GOOGLE_CLIENT_ID), "gen_cost": GEN_COST,
        "ad_gems": AD_GEMS, "ad_limit": AD_LIMIT, "ad_bonus": AD_BONUS_ALL, "ad_seconds": AD_SECONDS,
        "daily": DAILY_GEMS, "signup": SIGNUP_GEMS,
        "styles": list(STYLES), "layouts": list(LAYOUTS), "sizes": list(SIZES),
    }


@app.get("/api/me")
async def me(request: Request):
    with conn() as c:
        u = current_user(request, c)
    u["is_admin"] = u["email"] in ADMIN_EMAILS
    u["ads_left"] = max(0, AD_LIMIT - (u["ads_count"] or 0))
    return u


# ---------------------------------------------------------------- ads
@app.post("/api/ad/start")
async def ad_start(request: Request):
    with conn() as c:
        u = current_user(request, c)
        if u["ads_count"] >= AD_LIMIT:
            raise HTTPException(400, "No more ads today. Come back tomorrow.")
        token = secrets.token_urlsafe(16)
        c.execute("INSERT INTO ad_tokens(token,email,ts) VALUES(?,?,?)", (token, u["email"], time.time()))
    return {"token": token, "seconds": AD_SECONDS}


@app.post("/api/ad/complete")
async def ad_complete(request: Request, body: dict):
    with conn() as c:
        u = current_user(request, c)
        row = c.execute("SELECT * FROM ad_tokens WHERE token=? AND email=?", (body.get("token", ""), u["email"])).fetchone()
        if not row or row["used"]:
            raise HTTPException(400, "Invalid ad session.")
        if time.time() - row["ts"] < AD_SECONDS - 0.5:
            raise HTTPException(400, "Ad was not watched to the end.")
        if u["ads_count"] >= AD_LIMIT:
            raise HTTPException(400, "No more ads today.")
        c.execute("UPDATE ad_tokens SET used=1 WHERE token=?", (row["token"],))
        c.execute("UPDATE users SET ads_count=ads_count+1 WHERE email=?", (u["email"],))
        earned = AD_GEMS
        add_gems(c, u["email"], AD_GEMS, "ad_reward", f"ad {u['ads_count'] + 1}/{AD_LIMIT}", ip_of(request))
        if u["ads_count"] + 1 == AD_LIMIT and AD_BONUS_ALL:
            add_gems(c, u["email"], AD_BONUS_ALL, "ad_bonus_all", "all ads watched", ip_of(request))
            earned += AD_BONUS_ALL
    return {"earned": earned}


# ---------------------------------------------------------------- generation
@app.post("/api/generate")
async def generate(request: Request, body: dict):
    prompt = (body.get("prompt") or "").strip()[:2000]
    if len(prompt) < 3:
        raise HTTPException(400, "Describe your comic first.")
    style = STYLES.get(body.get("style"), STYLES["classic"])
    layout = LAYOUTS.get(body.get("layout"), LAYOUTS["single"])
    size = SIZES.get(body.get("size"), SIZES["square"])
    full = f"{layout}, {style}. Include speech bubbles and captions only if the scene calls for them. Scene: {prompt}"
    ip = ip_of(request)
    with conn() as c:
        u = current_user(request, c)
        spend(c, u["email"], GEN_COST, "generate", prompt[:200], ip)
    try:
        data = await openai("images/generations", {"model": IMAGE_MODEL, "prompt": full, "size": size, "n": 1})
        raw = base64.b64decode(data["data"][0]["b64_json"])
        img = Image.open(io.BytesIO(raw))
        img_id = uuid.uuid4().hex
        img.save(DATA / "images" / f"{img_id}.png", format="PNG")  # always stored as PNG
    except Exception as e:
        with conn() as c:
            add_gems(c, u["email"], GEN_COST, "refund", "generation failed", ip)
        if isinstance(e, HTTPException):
            raise
        raise HTTPException(502, "Image generation failed. Your gems were refunded.")
    with conn() as c:
        c.execute(
            "INSERT INTO images(id,email,author,prompt,title,created) VALUES(?,?,?,?,?,?)",
            (img_id, u["email"], u["name"], prompt, prompt[:60], time.time()),
        )
        gems = c.execute("SELECT gems FROM users WHERE email=?", (u["email"],)).fetchone()["gems"]
    return {"id": img_id, "url": f"/img/{img_id}.png", "gems": gems}


@app.get("/img/{img_id}.png")
async def get_image(img_id: str, request: Request, dl: int = 0):
    if not img_id.isalnum():
        raise HTTPException(404)
    with conn() as c:
        row = c.execute("SELECT * FROM images WHERE id=?", (img_id,)).fetchone()
        if not row:
            raise HTTPException(404)
        if not row["public"]:
            email = request.session.get("email")
            if email != row["email"] and email not in ADMIN_EMAILS:
                raise HTTPException(404)
    path = DATA / "images" / f"{img_id}.png"
    if not path.exists():
        raise HTTPException(404)
    headers = {"Content-Disposition": f'attachment; filename="comic-{img_id[:8]}.png"'} if dl else {}
    return FileResponse(path, media_type="image/png", headers=headers)


@app.get("/api/my")
async def my_images(request: Request):
    with conn() as c:
        u = current_user(request, c)
        rows = c.execute("SELECT id,title,prompt,public,likes,created FROM images WHERE email=? ORDER BY created DESC LIMIT 100", (u["email"],)).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- community
@app.post("/api/publish")
async def publish(request: Request, body: dict):
    with conn() as c:
        u = current_user(request, c)
        title = (body.get("title") or "Untitled")[:80]
        cur = c.execute("UPDATE images SET public=?, title=? WHERE id=? AND email=?", (1 if body.get("public", True) else 0, title, body.get("id", ""), u["email"]))
        if cur.rowcount == 0:
            raise HTTPException(404, "Comic not found.")
        log(c, u["email"], "publish" if body.get("public", True) else "unpublish", body.get("id", ""), 0, ip_of(request))
    return {"ok": True}


@app.get("/api/community")
async def community(request: Request):
    email = request.session.get("email")
    with conn() as c:
        rows = c.execute("SELECT id,title,author,likes,created FROM images WHERE public=1 ORDER BY created DESC LIMIT 60").fetchall()
        liked = {r["image_id"] for r in c.execute("SELECT image_id FROM likes WHERE email=?", (email,))} if email else set()
    return [dict(r, liked=r["id"] in liked) for r in rows]


@app.post("/api/like")
async def like(request: Request, body: dict):
    with conn() as c:
        u = current_user(request, c)
        iid = body.get("id", "")
        if not c.execute("SELECT 1 FROM images WHERE id=? AND public=1", (iid,)).fetchone():
            raise HTTPException(404)
        if c.execute("SELECT 1 FROM likes WHERE image_id=? AND email=?", (iid, u["email"])).fetchone():
            c.execute("DELETE FROM likes WHERE image_id=? AND email=?", (iid, u["email"]))
            c.execute("UPDATE images SET likes=likes-1 WHERE id=?", (iid,))
        else:
            c.execute("INSERT INTO likes VALUES(?,?)", (iid, u["email"]))
            c.execute("UPDATE images SET likes=likes+1 WHERE id=?", (iid,))
        n = c.execute("SELECT likes FROM images WHERE id=?", (iid,)).fetchone()["likes"]
    return {"likes": n}


# ---------------------------------------------------------------- AI assistant
ASSISTANT_SYSTEM = (
    "You are ComicForge's creative assistant. Help users plan comic books: story ideas, characters, "
    "panel-by-panel scripts, dialogue and captions. When you propose a panel or page, also give a ready-to-use "
    "image prompt inside a fenced block labelled `prompt`. Keep replies concise and vivid."
)


@app.post("/api/assistant")
async def assistant(request: Request, body: dict):
    msgs = [m for m in (body.get("messages") or []) if m.get("role") in ("user", "assistant")][-12:]
    msgs = [{"role": m["role"], "content": str(m.get("content", ""))[:4000]} for m in msgs]
    if not msgs:
        raise HTTPException(400, "Say something first.")
    with conn() as c:
        u = current_user(request, c)
        log(c, u["email"], "assistant", msgs[-1]["content"][:200], 0, ip_of(request))
    data = await openai("chat/completions", {"model": CHAT_MODEL, "messages": [{"role": "system", "content": ASSISTANT_SYSTEM}] + msgs})
    return {"reply": data["choices"][0]["message"]["content"]}


# ---------------------------------------------------------------- image -> prompt (from URL)
def check_public_url(url: str):
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(400, "Enter a valid http(s) image link.")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or (443 if p.scheme == "https" else 80))
    except socket.gaierror:
        raise HTTPException(400, "Could not reach that address.")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise HTTPException(400, "That address is not allowed.")


async def fetch_image(url: str) -> bytes:
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as h:
        for _ in range(4):
            check_public_url(url)
            async with h.stream("GET", url, headers={"User-Agent": "ComicForge/1.0"}) as r:
                if r.is_redirect:
                    url = urljoin(url, r.headers.get("location", ""))
                    continue
                if r.status_code != 200:
                    raise HTTPException(400, f"Image link returned status {r.status_code}.")
                if not r.headers.get("content-type", "").startswith("image/"):
                    raise HTTPException(400, "That link is not an image.")
                buf = b""
                async for chunk in r.aiter_bytes():
                    buf += chunk
                    if len(buf) > 8_000_000:
                        raise HTTPException(400, "Image is larger than 8 MB.")
                return buf
    raise HTTPException(400, "Too many redirects.")


@app.post("/api/img2prompt")
async def img2prompt(request: Request, body: dict):
    with conn() as c:
        u = current_user(request, c)
        log(c, u["email"], "img2prompt", (body.get("url") or "")[:300], 0, ip_of(request))
    raw = await fetch_image((body.get("url") or "").strip())
    try:
        img = Image.open(io.BytesIO(raw)).convert("RGB")
    except Exception:
        raise HTTPException(400, "Could not read that image.")
    img.thumbnail((1024, 1024))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    data_url = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    instr = (
        "Write one detailed text-to-image prompt that would recreate this image as a comic book illustration. "
        "Describe subject, composition, camera angle, lighting, color palette and art style. "
        "Use generic descriptions: do not name real people or copyrighted characters. Output only the prompt."
    )
    data = await openai("chat/completions", {
        "model": CHAT_MODEL,
        "messages": [{"role": "user", "content": [{"type": "text", "text": instr}, {"type": "image_url", "image_url": {"url": data_url}}]}],
    })
    return {"prompt": data["choices"][0]["message"]["content"].strip()}


# ---------------------------------------------------------------- admin
@app.get("/api/admin/logs")
async def admin_logs(request: Request, q: str = ""):
    with conn() as c:
        require_admin(request, c)
        like = f"%{q}%"
        rows = c.execute("SELECT * FROM logs WHERE email LIKE ? OR action LIKE ? OR detail LIKE ? ORDER BY id DESC LIMIT 300", (like, like, like)).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/admin/users")
async def admin_users(request: Request):
    with conn() as c:
        require_admin(request, c)
        rows = c.execute("SELECT email,name,gems,created FROM users ORDER BY created DESC LIMIT 500").fetchall()
        total = c.execute("SELECT COUNT(*) n FROM images").fetchone()["n"]
    return {"users": [dict(r) for r in rows], "images": total}


@app.post("/api/admin/grant")
async def admin_grant(request: Request, body: dict):
    with conn() as c:
        a = require_admin(request, c)
        email = (body.get("email") or "").lower()
        n = int(body.get("amount", 0))
        if not c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise HTTPException(404, "User not found.")
        add_gems(c, email, n, "admin_grant", f"by {a['email']}", ip_of(request))
    return {"ok": True}


app.mount("/", StaticFiles(directory="static", html=True), name="static")
