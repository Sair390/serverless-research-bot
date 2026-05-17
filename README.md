# Research Agent

A serverless AI research agent that takes any topic, fetches papers from arXiv and Semantic Scholar (plus web articles via Firecrawl), synthesizes findings with LLMs via OpenRouter, and delivers a structured report — mind map + diagrams included — back to you on Telegram. Reports auto-save to Google Cloud Storage and Google Drive.

Controlled entirely through Telegram. Runs scheduled research twice daily. Costs almost nothing under Google Cloud's free tier.

---

## Table of Contents

- [What It Does](#what-it-does)
- [Key Features](#key-features)
- [Tech Stack](#tech-stack)
- [Architecture](#architecture)
- [Prerequisites](#prerequisites)
- [Getting Started (First Deploy)](#getting-started-first-deploy)
- [Environment Variables & Secrets](#environment-variables--secrets)
- [Telegram Commands](#telegram-commands)
- [Scheduled Research](#scheduled-research)
- [Project Structure](#project-structure)
- [Deployment](#deployment)
- [Troubleshooting](#troubleshooting)

---

## What It Does

Send `/research quantum computing` to your Telegram bot. Within 60–90 seconds you receive:

1. **A `.md` file** — structured report with Key Findings, Core Concepts, Research Gaps, Applications (Obsidian-ready, Markmap mind map included)
2. **Mermaid diagram images** — concept relationship map + field development timeline rendered as PNG
3. **A Google Doc** — editable HTML version with embedded diagrams, saved to your Drive
4. **Summary in chat** — 1500-char executive summary with cost + model info

Everything is archived in Google Cloud Storage by date and topic. Memory tracks cost and run counts so the bot skips re-research if a topic was covered recently (configurable cooldown).

---

## Key Features

- **Multi-source research** — arXiv (academic preprints) + Semantic Scholar (cited papers) + Firecrawl (web articles, optional)
- **LLM model rotation** — tries Gemini → DeepSeek → Llama → Nemotron in order; falls back automatically
- **Mind map generation** — Markmap-compatible markdown hierarchy
- **Mermaid diagrams** — concept graph + timeline, rendered to PNG via mermaid.ink (with pako compression for large diagrams)
- **Research memory** — cooldown system prevents duplicate runs; `/recall` resurfaces past reports
- **Cost tracking** — per-topic USD/INR cost breakdown; `/stats` for aggregate usage
- **Google Drive upload** — every report saved as editable Google Doc
- **Scheduled research** — Cloud Scheduler triggers research 2× daily on configured topics
- **Concurrency-safe** — GCS optimistic concurrency (generation-match) for memory updates
- **Resilient startup** — lazy secret re-fetch handles IAM propagation delays after first deploy

---

## Tech Stack

| Layer | Technology |
|---|---|
| Runtime | Python 3.11 |
| Hosting | Google Cloud Functions Gen 2 (Cloud Run under the hood) |
| LLM access | OpenRouter API (multi-model: Gemini, DeepSeek, Llama, Nemotron) |
| Paper sources | arXiv API, Semantic Scholar Graph API |
| Web search | Firecrawl API (optional) |
| Diagram rendering | mermaid.ink |
| Bot interface | Telegram Bot API |
| File storage | Google Cloud Storage (GCS) |
| Secrets | Google Secret Manager |
| Drive sync | Google Drive API v3 |
| Scheduling | Google Cloud Scheduler |
| Dependencies | `functions-framework`, `google-cloud-storage`, `google-cloud-secret-manager`, `google-api-python-client`, `requests`, `markdown` |

---

## Architecture

### Request Flow

```
User: /research <topic>
       │
       ▼
Telegram Bot API
       │ HTTP POST (with X-Telegram-Bot-Api-Secret-Token header)
       ▼
Cloud Function: telegram_webhook
       │ returns 200 immediately
       │ spawns background thread (--no-cpu-throttling keeps instance alive)
       ▼
run_research(topic, chat_id)
       │
       ├─ fetch_arxiv_papers()         ──► arXiv API
       ├─ fetch_semantic_scholar()     ──► Semantic Scholar API
       ├─ fetch_firecrawl_results()    ──► Firecrawl API (if key set)
       │
       ├─ call_llm(prompt_summary)     ──► OpenRouter → LLM
       ├─ call_llm(prompt_mindmap)     ──► OpenRouter → LLM
       ├─ call_llm(prompt_diagrams)    ──► OpenRouter → LLM
       │
       ├─ mermaid_to_png()             ──► mermaid.ink (base64 or pako-compressed)
       │
       ├─ build_md_report()            ──► Markdown report
       ├─ build_html_report()          ──► HTML report
       │
       ├─ save_to_gcs()                ──► GCS: gs://research-agent-bucket/YYYY-MM-DD/slug/
       ├─ upload_to_drive()            ──► Google Drive folder
       │
       ├─ telegram_send_file()         ──► .md attachment
       ├─ telegram_send_photo()        ──► diagram PNGs
       ├─ telegram_send()              ──► summary + cost footer
       │
       └─ update_memory()              ──► GCS: config/memory.json (optimistic lock + retry)
```

### Scheduled Flow

```
Cloud Scheduler (9 AM + 6 PM IST)
       │ HTTP GET with OIDC token
       ▼
Cloud Function: scheduled_research
       │
       ├─ loads config/scheduled_topics.txt from GCS
       ├─ checks memory for cooldown per topic
       └─ runs run_research() synchronously for one due topic
```

### Memory Storage

All state lives in GCS (no database):

```
gs://research-agent-bucket/
├── config/
│   ├── memory.json          # topic → {run_count, cost, last_run, gcs_path, doc_url}
│   ├── settings.json        # cooldown days, max papers, INR rate
│   └── scheduled_topics.txt # topics to auto-research
└── YYYY-MM-DD/
    └── topic-slug/
        ├── YYYY-MM-DD - Topic Name.md
        ├── diagram_1.png
        └── diagram_2.png
```

---

## Prerequisites

Before deploying, gather these:

| Item | Where to get | Free? |
|---|---|---|
| **GCP project** with billing enabled | console.cloud.google.com → New Project | Free tier covers this |
| **OpenRouter API key** | openrouter.ai → Dashboard → API Keys | Pay-per-use (~$0.001–0.01/research) |
| **Telegram Bot Token** | @BotFather on Telegram → `/newbot` | Free |
| **Telegram Chat ID** | @userinfobot on Telegram | Free |
| **Google Drive folder ID** | Create folder → copy ID from URL | Free |
| **GCP Service Account JSON** | GCP Console → IAM → Service Accounts → Create | Free |
| **Firecrawl API key** *(optional)* | firecrawl.dev → API Keys | 500 free credits/month |
| **`gcloud` CLI** | cloud.google.com/sdk | Free |
| **Git** | git-scm.com | Free |

### How to get your Telegram Chat ID

1. Message [@userinfobot](https://t.me/userinfobot) on Telegram
2. It replies with your ID (a number like `123456789`)

### How to get your Drive Folder ID

Create a folder in Google Drive. Open it. The URL looks like:
```
https://drive.google.com/drive/folders/1ABC_YOUR_FOLDER_ID_HERE
```
Copy the part after `/folders/`.

### GCP Service Account Setup

The service account gives the bot permission to write to your Google Drive:

1. GCP Console → **IAM & Admin** → **Service Accounts** → **Create Service Account**
2. Name: `research-agent-drive`, skip role assignment
3. After creation: **Keys** tab → **Add Key** → **Create new key** → JSON → Download
4. **Share your Drive folder** with the service account email:
   - Email format: `research-agent-drive@YOUR-PROJECT-ID.iam.gserviceaccount.com`
   - In Drive: right-click folder → Share → paste that email → Editor

---

## Getting Started (First Deploy)

### Step 1 — Clone the repo

```bash
git clone https://github.com/YOUR_USERNAME/research-agent.git
cd research-agent
```

### Step 2 — Authenticate gcloud

```bash
gcloud auth login
gcloud auth application-default login
```

### Step 3 — Run deploy.sh

**Option A — Run locally** (requires `gcloud` installed):

```bash
bash deploy.sh
```

**Option B — Run in GCP Cloud Shell** (no local install needed):

1. Go to [console.cloud.google.com](https://console.cloud.google.com)
2. Click the **`>_`** icon (top-right) to open Cloud Shell
3. In Cloud Shell:

```bash
git clone https://github.com/YOUR_USERNAME/research-agent.git
cd research-agent
bash deploy.sh
```

### Step 4 — Answer the prompts

`deploy.sh` will prompt for each secret interactively:

```
Enter your GCP Project ID: my-project-123
OpenRouter API Key: sk-or-...
Telegram Bot Token: 123456789:ABC...
Telegram Chat ID: 987654321
Google Drive Folder ID: 1ABC...
Path to service account JSON file: /path/to/key.json
Firecrawl API Key (press Enter to skip): fc-...
```

The script will:
1. Enable all required GCP APIs
2. Store every secret in Secret Manager (never in code)
3. Deploy `telegram_webhook` Cloud Function
4. Deploy `scheduled_research` Cloud Function
5. Register the Telegram webhook URL
6. Create Cloud Scheduler jobs (9 AM + 6 PM IST)
7. Create GCS bucket + upload default config

### Step 5 — Test it

Open Telegram, find your bot, send:

```
/help
```

Then try your first research:

```
/research large language models
```

You should receive a status message within seconds, and the full report within 60–90 seconds.

---

## Environment Variables & Secrets

All secrets are stored in **Google Secret Manager** — never in code or environment files. `deploy.sh` handles storage automatically.

| Secret Name (in Secret Manager) | Description | Required |
|---|---|---|
| `openrouter-api-key` | OpenRouter API key for LLM access | ✅ Yes |
| `telegram-bot-token` | Bot token from @BotFather | ✅ Yes |
| `telegram-chat-id` | Your Telegram user/chat ID | ✅ Yes |
| `telegram-webhook-secret` | Auto-generated; validates Telegram webhook origin | ✅ Yes |
| `gdrive-folder-id` | Target Google Drive folder ID for reports | ✅ Yes |
| `gdrive-service-account` | GCP service account JSON (full file contents) | ✅ Yes |
| `firecrawl-api-key` | Firecrawl search API key | ⚠️ Optional |

### Runtime config (in GCS)

Edit `config/settings.json` in your GCS bucket to tune behavior:

```json
{
  "usd_to_inr": 84,
  "min_citations": 0,
  "max_papers_per_source": 15,
  "research_cooldown_days": 3
}
```

| Setting | Description | Default |
|---|---|---|
| `usd_to_inr` | Exchange rate for cost display | `84` |
| `min_citations` | Minimum citations to include a Semantic Scholar paper | `0` |
| `max_papers_per_source` | Max papers fetched per source (arXiv + SS each) | `15` |
| `research_cooldown_days` | Days before same topic can be re-researched | `3` |

Update settings without redeploying:

```bash
# Edit locally then upload
gsutil cp settings.json gs://research-agent-bucket/config/settings.json
```

---

## Telegram Commands

| Command | Description |
|---|---|
| `/research <topic>` | Research a topic (checks cooldown first) |
| `/research -f <topic>` | Force re-research (skip cooldown) |
| `/recall <topic>` | Re-send a past report from storage |
| `/get <topic>` | Alias for `/recall` |
| `/forget <topic>` | Remove topic from memory (files kept in GCS) |
| `/memory` | List all researched topics with cost breakdown |
| `/stats` | Total usage: runs, tokens, cost, top topics, models used |
| `/list` | Browse stored files by date |
| `/help` | Show command reference |

### Cooldown behavior

When you send `/research quantum computing` and the topic was researched within the last 3 days, the bot shows an inline keyboard:

```
📚 Already researched "quantum computing" 1 day(s) ago.
📄 [Google Doc]

[📂 Recall (2025-05-11)]  [🔄 Fresh research]
```

Tap **Recall** to get the cached report instantly, or **Fresh research** to re-run despite cooldown.

---

## Scheduled Research

Add topics to auto-research twice daily:

### 1. Edit the topics file

```bash
# Download
gsutil cp gs://research-agent-bucket/config/scheduled_topics.txt .

# Edit — one topic per line, # for comments
nano scheduled_topics.txt

# Upload
gsutil cp scheduled_topics.txt gs://research-agent-bucket/config/scheduled_topics.txt
```

Example `scheduled_topics.txt`:

```
# My daily research topics
large language models
quantum computing
CRISPR gene editing
fusion energy
# consciousness and neuroscience
```

### 2. How scheduling works

- Scheduler fires at **9 AM IST** and **6 PM IST** daily
- Each invocation picks **one due topic** (respects cooldown)
- Topics in cooldown are skipped; first non-skipped topic runs
- Results delivered to your Telegram like any manual research

### Change schedule

Edit in GCP Console → **Cloud Scheduler**, or re-run `deploy.sh`.

---

## Project Structure

```
research-agent/
├── main.py                     # All application logic (single-file Cloud Function)
│   ├── get_secret()            # Secret Manager fetcher with lazy re-fetch
│   ├── _require_secrets()      # Resilient startup — retries on IAM delay
│   ├── load_memory()           # Returns (data, gcs_generation) for optimistic lock
│   ├── save_memory()           # GCS upload with if_generation_match
│   ├── update_memory()         # Read-modify-write with 5-attempt backoff
│   ├── fetch_arxiv_papers()    # arXiv Atom feed parser
│   ├── fetch_semantic_scholar()# Semantic Scholar Graph API
│   ├── fetch_firecrawl_results()# Firecrawl /v1/search (optional)
│   ├── merge_papers()          # Dedup + sort by citation count
│   ├── call_llm()              # OpenRouter with model rotation + cost tracking
│   ├── prompt_summary()        # Research synthesis prompt
│   ├── prompt_mindmap()        # Markmap hierarchy prompt
│   ├── prompt_diagrams()       # Mermaid graph + timeline prompt
│   ├── mermaid_to_png()        # mermaid.ink renderer (base64 + pako fallback)
│   ├── build_md_report()       # Assemble final markdown report
│   ├── build_html_report()     # Markdown → HTML with embedded diagram images
│   ├── _telegram_post()        # Telegram HTTP helper with 429 retry + backoff
│   ├── run_research()          # Main 8-stage pipeline
│   ├── telegram_webhook()      # Cloud Function entrypoint: Telegram commands
│   └── scheduled_research()    # Cloud Function entrypoint: cron trigger
│
├── requirements.txt            # Python dependencies (7 packages)
├── deploy.sh                   # One-shot GCP deployment script
├── scheduled_topics.txt        # Template: topics for scheduled research
└── .gitignore                  # Excludes *.json, .env, __pycache__
```

### LLM Model Rotation

Models tried in order (first success wins):

```python
MODELS = [
    "google/gemini-2.0-flash-exp:free",       # Primary — fast, capable, free
    "deepseek/deepseek-chat-v3.1:free",        # Fallback 1
    "meta-llama/llama-3.3-70b-instruct:free",  # Fallback 2
    "nvidia/llama-3.1-nemotron-70b-instruct:free",  # Fallback 3
]
```

All are free-tier models on OpenRouter. Update in `main.py:MODELS` to use paid models for higher quality.

---

## Deployment

### Deploy / Redeploy

Re-run `deploy.sh` at any time. It is idempotent — existing secrets are updated, not duplicated; Cloud Scheduler jobs are created or updated.

```bash
bash deploy.sh
```

### Update code only (no secret changes)

After code changes, redeploy functions directly:

```bash
PROJECT_ID="your-project-id"
REGION="asia-south1"

# Redeploy webhook function
gcloud functions deploy telegram-webhook \
    --gen2 --runtime python311 --region $REGION \
    --source . --entry-point telegram_webhook

# Redeploy scheduler function
gcloud functions deploy scheduled-research \
    --gen2 --runtime python311 --region $REGION \
    --source . --entry-point scheduled_research
```

### Update a single secret

```bash
echo "NEW_VALUE" | gcloud secrets versions add SECRET_NAME --data-file=-
```

### View logs

```bash
# Webhook function logs (real-time)
gcloud functions logs read telegram-webhook --gen2 --region asia-south1 --limit 50

# Scheduler function logs
gcloud functions logs read scheduled-research --gen2 --region asia-south1 --limit 20
```

Or in GCP Console → **Cloud Functions** → select function → **Logs** tab.

### Browse stored research

```bash
# List all stored research
gsutil ls -r gs://research-agent-bucket/

# Download a specific report
gsutil cp "gs://research-agent-bucket/2025-05-11/quantum-computing/2025-05-11 - quantum computing.md" .

# View memory
gsutil cat gs://research-agent-bucket/config/memory.json | python -m json.tool
```

### Trigger scheduled research manually

```bash
gcloud scheduler jobs run research-morning --location asia-south1
```

---

## GCP Free Tier (what you'll actually pay)

| Resource | Free limit/month | Expected usage |
|---|---|---|
| Cloud Functions invocations | 2,000,000 | ~200–500 |
| vCPU-seconds | 180,000 | ~2,000 (30s × ~60 runs) |
| Memory-seconds | 360,000 | ~6,000 |
| GCS storage | 5 GB | < 100 MB |
| GCS operations | 50,000 Class A | < 500 |
| Secret Manager access | 10,000 | < 1,000 |
| Cloud Scheduler jobs | 3 free jobs | 2 jobs used |

**Expected monthly cost: $0** under normal personal use.

OpenRouter LLM costs (separate, not GCP):
- Gemini 2.0 Flash free tier: free
- Paid fallback models: ~$0.001–0.01 per research run

---

## Troubleshooting

### Bot not responding

1. Check Telegram webhook is registered:
   ```bash
   curl https://api.telegram.org/botYOUR_TOKEN/getWebhookInfo
   ```
   Should show `"url": "https://..."` and `"pending_update_count": 0`

2. Check function logs for errors:
   ```bash
   gcloud functions logs read telegram-webhook --gen2 --region asia-south1 --limit 20
   ```

3. Verify secrets exist:
   ```bash
   gcloud secrets list
   ```

### "Missing required secrets" in logs

IAM permissions haven't propagated yet. Wait 2–3 minutes after first deploy, then retry. The `_require_secrets()` function retries lazily on each request.

Verify the function's service account has access:
```bash
# Check current IAM bindings on a secret
gcloud secrets get-iam-policy openrouter-api-key
```

The Cloud Functions service account needs `roles/secretmanager.secretAccessor`.

### Research returns "All models failed"

All 4 OpenRouter models hit rate limits simultaneously. Solutions:
1. Wait a few minutes and retry `/research -f <topic>`
2. Add a paid model to `MODELS` list in `main.py` (paid models have higher rate limits)
3. Check OpenRouter dashboard for quota usage

### Memory/recall broken after concurrent runs

GCS generation conflicts are retried automatically (up to 5 attempts with backoff). If still failing, check logs for `[save_memory] generation conflict` entries — usually resolves on retry.

### Google Drive upload fails

1. Confirm service account JSON is stored correctly:
   ```bash
   gcloud secrets versions access latest --secret=gdrive-service-account | python -m json.tool
   ```
2. Confirm the Drive folder is shared with the service account email
3. Check for `[ERROR] Drive` in function logs

### Diagrams not appearing in Telegram

mermaid.ink may be rate-limiting or the LLM produced malformed Mermaid syntax. Check logs for `[Mermaid]` entries. The function continues and delivers the text report even if diagrams fail.

### Function timeout (540s)

Research with many papers + slow LLM fallbacks can occasionally approach the 540s limit. Solutions:
1. Reduce `max_papers_per_source` in `config/settings.json`
2. Ensure primary LLM model (Gemini) is working — check OpenRouter status

### Regenerate webhook secret

```bash
NEW_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
echo $NEW_SECRET | gcloud secrets versions add telegram-webhook-secret --data-file=-

# Re-register webhook with new secret
BOT_TOKEN=$(gcloud secrets versions access latest --secret=telegram-bot-token)
WEBHOOK_URL=$(gcloud functions describe telegram-webhook --gen2 --region asia-south1 --format='value(serviceConfig.uri)')
curl -s -X POST "https://api.telegram.org/bot${BOT_TOKEN}/setWebhook" \
    --data-urlencode "url=${WEBHOOK_URL}" \
    --data-urlencode "secret_token=${NEW_SECRET}"
```
