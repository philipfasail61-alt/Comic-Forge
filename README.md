# ✴️ ComicForge

Comic book generator web app: Google login, AI assistant, AI image generation, image-to-prompt from a URL, PNG downloads, gems economy, ads rewards, community gallery and admin logs.

## Features
| Feature | How it works |
|---|---|
| Google (Gmail) login | OAuth via Authlib, verified email only |
| Gems | 1200 on signup, +200 on each new day you sign in |
| Ads | 3 rewarded ads/day x 25 gems + 100 bonus for all three = 175 (server verifies watch time) |
| Generate | 10 gems per image, auto-refund if the provider fails |
| Image generator | OpenAI Images API, model set by `IMAGE_MODEL` (default `gpt-image-2.5`) |
| Image to prompt | Paste an image URL; server fetches it safely (blocks private IPs) and a vision model writes a prompt |
| PNG | All images stored and downloaded as PNG |
| Logo | `LOGO=✴️` or `LOGO=☪️` |
| Community | Share, browse, like |
| Admin | `ADMIN_EMAILS` get logs, user list, gem grants |

## Run locally
```bash
pip install -r requirements.txt
cp .env.example .env   # fill it in, set DEV=1
export $(grep -v '^#' .env | sed 's/ #.*//' | xargs)
uvicorn app:app --reload --port 7860
```

## Google login setup
1. Google Cloud Console > APIs & Services > Credentials > Create OAuth client ID (Web).
2. Authorized redirect URI: `https://YOUR-APP-URL/auth/callback` (and `http://localhost:7860/auth/callback` for local).
3. Put the client ID/secret in `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET`, and set `BASE_URL`.

## Push to GitHub
```bash
git init && git add . && git commit -m "ComicForge"
git branch -M main
git remote add origin https://github.com/YOUR_USER/comic-forge.git
git push -u origin main
```

## Deploy
Any Docker host works (Render, Railway, Fly.io, Hugging Face Docker Space).
- Add the variables from `.env.example` as secrets.
- Mount a persistent disk and set `DATA_DIR` to it, otherwise the database and images reset on restart.
- Hugging Face: create a Docker Space (needs PRO on free accounts), add this repo, add `app_port: 7860` to a README header, open the app at its direct `*.hf.space` URL.

## Notes
- Ads are a placeholder box with a verified timer. Replace the marked block in `static/index.html` with your ad network unit.
- Set `IMAGE_MODEL` to the exact model id shown in your OpenAI account.
