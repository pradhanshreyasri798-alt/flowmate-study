# FlowMate — Smart Automation & Productivity

FlowMate converts messy emails, meeting notes, and to-do dumps into prioritized, actionable tasks with suggested automations, generated previews, and time-saved tracking.

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, SQLite (`sqlite3`)
- **Frontend:** Single-file `index.html` with embedded CSS and JavaScript served at `/`

## Features

- **Username & Password Authentication:** Register, sign in, and log out with PBKDF2-SHA256 salted password hashes and `HttpOnly` session cookies (`/api/auth/register`, `/api/auth/login`, `/api/auth/logout`, `/api/auth/me`).
- **Smart Note-to-Task Automator (`POST /api/automate`):** Extracts actionable tasks from raw text, filters headers/placeholders, skips active duplicates, assigns priority (`High`, `Medium`, `Low`), suggests automation actions with expandable previews, and estimates minutes saved.
- **Task Management (`GET /api/tasks`, `PATCH /api/tasks/{id}/toggle`, `DELETE /api/tasks/{id}`, `DELETE /api/tasks`):** Per-user SQLite persistence with completion toggles, filters (`All`, `Pending`, `Completed`), queue clearing, and live **Total Time Saved** stats.

## Run Locally

```bash
python -m venv .venv
# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
uvicorn main:app --host 127.0.0.1 --port 8000
```

Open `http://localhost:8000` in your browser.

## Deploy from GitHub (Render / Railway)

> Note: GitHub Pages only serves static sites and cannot run FastAPI/SQLite. Push this repository to GitHub and connect it to a Python host such as Render or Railway.

- **Build Command:** `pip install -r requirements.txt`
- **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT` (also configured in `Procfile`)

On free tiers with ephemeral disks, `flowmate.db` resets on redeploys or restarts unless a persistent volume is attached.
