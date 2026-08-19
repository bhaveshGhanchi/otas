# Deploy OTAS in more than one place

Same Docker stack, different hosts. Do **not** add Kafka/Redpanda until a URL works.

One public origin (Caddy):

- `/api/user`, `/api/project`, `/api/agent`, `/admin` → UASAM
- `/api/v1` → Brain
- everything else → frontend

So the UI can use relative API URLs and CORS stays simple.

The same origin is the Cursor integration URL:

```bash
otas cursor connect --url https://your-domain.example
```

Only the agent key is requested. OTAS derives the agent and project from that
key; no separate project ID is needed.

## 1. Oracle Always Free — primary path

Stay in the **Always Free** shape only:

- Image: **Canonical Ubuntu 24.04** (aarch64)
- Shape: **VM.Standard.A1.Flex**
- **2 OCPU**, **12 GB RAM** (the current Always Free ARM cap)
- Boot volume: **50 GB**
- Assign a **public IPv4**
- Home region only (Always Free compute is not portable)

Open these ingress rules on the subnet security list **and** the instance NSG:

| Port | Source | Why |
|---|---|---|
| 22 | your IP `/32` | SSH |
| 80 | `0.0.0.0/0` | OTAS HTTP |
| 443 | `0.0.0.0/0` | later HTTPS / tunnel |

If ARM capacity is out, try another availability domain in the same home region, or wait and retry. Do not pick a paid AMD/Intel shape.

### After you can SSH

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates curl
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
# log out and back in so docker works without sudo

git clone https://github.com/YOUR_FORK/otas.git
cd otas/deploy
cp demo.env.example demo.env
python3 - <<'PY'
import secrets
from pathlib import Path
p = Path("demo.env")
text = p.read_text()
text = text.replace("change-me-to-a-long-random-string", secrets.token_urlsafe(48))
text = text.replace("change-me-django-secret", secrets.token_urlsafe(48))
p.write_text(text)
PY
# set CSRF_TRUSTED_ORIGINS=http://YOUR_PUBLIC_IP
nano demo.env

docker compose --env-file demo.env -f docker-compose.demo.yml up --build -d
```

Open `http://YOUR_PUBLIC_IP/`. Sign up from the UI.

**HTTPS later:** [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/connections/connect-apps/) on the VM:

```bash
cloudflared tunnel --url http://localhost:80
```

Paste the `https://….trycloudflare.com` URL into `CSRF_TRUSTED_ORIGINS` and recreate `uasam` + `brain`. A named tunnel plus your own domain is the resume URL.

## 1b. Hetzner fallback

~€4–5/month x86 if Oracle rejects the account or has no ARM capacity. Same compose file:

```bash
cd deploy
cp demo.env.example demo.env
# edit JWT_SECRET, SECRET_KEY, CSRF_TRUSTED_ORIGINS
docker compose --env-file demo.env -f docker-compose.demo.yml up --build -d
```

## 2. Frontend extra copy (Cloudflare Pages / Vercel / Netlify) — free forever

Only needed if you want a second URL. Build with the **API origin** of the VPS/tunnel:

```bash
cd frontend/otas-frontend
VITE_UASAM_ENDPOINT=https://your-tunnel-or-domain \
VITE_BRAIN_ENDPOINT=https://your-tunnel-or-domain \
npm ci && npm run build
```

Deploy the `dist/` folder as a static site. If APIs and UI are different origins, CORS is already open on the Django apps.

## 3. Render — optional spare APIs (sleeps)

Use only as a backup. Free web services **sleep after 15 minutes**; free Postgres **expires in 30 days**. Not a reliable resume link by itself.

If you still want it: two web services (UASAM, Brain) + two Postgres + Redis, env vars copied from `demo.env.example`, Dockerfiles under `backend/*/Dockerfiles/Dockerfile-local`. Point a Pages frontend at those Render URLs.

## 4. Railway — trial / paid

Fine for a week of testing. Same containers. When the trial ends, keep the Oracle/Hetzner compose as the real demo.

## What to put on the resume

One always-on URL (Oracle or Hetzner + tunnel/domain). Mention extra hosts only if they are actually up.
