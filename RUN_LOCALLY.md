> **Historical** — This guide is outdated. See `projects/business/battery-optimisation.md` for current setup.

# How to Run Backend + Frontend Locally

## Prerequisites
- Python 3.11+ 
- Node.js 18+
- Terminal/command line access
- Valid environment variables (SOLCAST_API_KEY, FOXESS_API_KEY, SUPABASE_URL, SUPABASE_JWT_SECRET)

## Step 1: Start Backend (Port 8000)

```bash
# From project root
cd home_battery_optimisation

# Create/activate venv (if not already done)
python -m venv venv
source venv/bin/activate  # Linux/Mac; on Windows: venv\Scripts\activate

# Install deps
pip install -r requirements.txt

# Run API server
uvicorn app.main:app --reload --port 8000
```

**Output should say:** `Uvicorn running on http://127.0.0.1:8000`

Test it works:
```bash
curl http://localhost:8000/health
# Should return: {"status":"ok"}
```

## Step 2: Start Frontend (Port 3000)

Open a **new terminal**:

```bash
# From project root
cd c:\Users\Thoma\PycharmProjects\home_battery_optimisation\frontend

# Install deps
npm install

# Run dev server
npm run dev
```

**Output should say:** `▲ Next.js [version]  ready on http://localhost:3000`

## Step 3: Open Browser

Navigate to **http://localhost:3000**

You should see:
- Left panel: Battery configuration form
- Right panel: (empty until you optimise)

## Step 4: Configure & Test

### Fill in the form:
1. **PV System ID** – Enter your Solcast PV system ID (e.g. `feae-7d5c-b618-0bfa`)
2. **Battery Capacity** – Your actual battery capacity (5 kWh for Tom's setup — check the settings page)
3. **Initial SOC** – Set to current battery state (e.g. 50%)
4. **SOC Bounds** – Min 20%, Max 90% (default, adjust if needed)
5. **Power Limits** – Charge power (default 2 kW, the inverter/battery cap) and discharge power (default 3 kW)
6. **Export Price** – Pulled dynamically from Agile outgoing rates (or a flat SEG rate if configured; no manual entry needed)

### Click "Optimise"

The frontend will:
1. Send parameters to `http://localhost:8000/optimise/mvp`
2. Receive 48-hour schedule with optimal battery dispatch
3. Draw 5 charts showing:
   - Solar/demand/price trends
   - Battery SOC over time
   - Charge/discharge actions
   - Grid import/export flows
   - Cumulative cost

You should see summary cards with:
- **Total Cost** (£)
- **Grid Export Revenue** (£)
- **Solar Generation** (kWh)
- **Total Demand** (kWh)

## Troubleshooting

### "Could not reach the API at …" — read the message, it now says which of these it is

1. **"…is up, but the browser blocked the response — that is CORS"** (the usual one on a Vercel preview). The page's origin isn't in the backend's allowlist. Vercel issues a *new* hostname per branch preview, so an exact-origin list can never cover them — `app/main.py` allows this project's preview hosts by pattern (`FRONTEND_ORIGIN_REGEX`). For any other origin, add it to `FRONTEND_ORIGINS` on Render (comma-separated) and redeploy.
   Verify from a terminal — an allowed origin returns `access-control-allow-origin`, a blocked one returns 400 with no such header:
   ```bash
   curl -s -D - -o /dev/null -X OPTIONS https://home-battery-optimisation.onrender.com/sites/me \
     -H "Origin: https://home-battery-optimisation-git-agent-abc-tomtad876s-projects.vercel.app" \
     -H "Access-Control-Request-Method: GET" -H "Access-Control-Request-Headers: authorization" | grep -i access-control
   ```
2. **"…nothing answered. The local backend looks like it is not running"** — start the backend: `./venv/bin/uvicorn app.main:app --reload --port 8000`, then hit Try again.
3. **"…it is asking your own machine for a backend"** — the page is deployed but `NEXT_PUBLIC_API_URL` is set to localhost for that environment. `NEXT_PUBLIC_API_URL` is **per-scope** in Vercel, so a Preview deployment uses the *Preview* value:
   ```
   Vercel → project → Settings → Environment Variables → NEXT_PUBLIC_API_URL
     Production  https://home-battery-optimisation.onrender.com
     Preview     https://home-battery-optimisation.onrender.com
     Development http://localhost:8000   (vercel env pull writes this into .env.local)
   ```
   Beware `vercel env pull` — it overwrites `.env.local` and can drop other vars.
4. **"This build has no API URL configured"** — the variable is missing entirely for that environment. The app deliberately does **not** fall back to the prod API: a preview that quietly talks to production can push schedules to a real inverter.

### "Cannot POST /optimise/mvp"
- Ensure backend is running on port 8000
- Check `.env` has valid SOLCAST_API_KEY and FOXESS_API_KEY

### "PvEstimate is missing" or "demand is missing"
- Check your Solcast API key and PV system ID are valid
- FoxESS load history might be empty (needs 7+ days of data)

### CORS error on frontend
- Backend CORS is enabled by default (localhost:3000 is whitelisted)
- If different port, add to CORSMiddleware in `app/main.py`

### Chart doesn't show
- Schedule data exists but rendering might fail if empty
- Check browser console (F12 → Console) for JavaScript errors

### Port 8000/3000 already in use
```bash
# Find process using the port (Linux/Mac)
lsof -i :8000
kill [PID]

# Or use different port
uvicorn app.main:app --reload --port 8001
# Then update frontend .env.local: NEXT_PUBLIC_API_URL=http://localhost:8001
```

## Running Tests

```bash
# All tests
pytest

# Verbose output
pytest -v

# Watch mode (auto-rerun on file changes)
pytest-watch
```

Should see all tests passing.

## Next: Prepare for Production

### Backend Deployment (Render)
See `projects/business/battery-optimisation.md` for deployment steps.

### Frontend Deployment (Vercel)
```bash
cd frontend
npm run build
vercel deploy
# Set NEXT_PUBLIC_API_URL in Vercel dashboard
```

---

**That's it!** You're running the full battery optimiser stack locally. 🚀
