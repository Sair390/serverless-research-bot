#!/bin/bash
set -e

GREEN='\033[0;32m'
BLUE='\033[0;34m'
YELLOW='\033[1;33m'
NC='\033[0m'

echo -e "${BLUE}======================================${NC}"
echo -e "${BLUE} Research Agent — Deployment${NC}"
echo -e "${BLUE}======================================${NC}\n"

# ── Config ──────────────────────────────────────────────────────────────────
WEBHOOK_FUNCTION="telegram-webhook"
RUNTIME="python311"

# ── Gather credentials ───────────────────────────────────────────────────────
echo -e "${YELLOW}Enter your GCP Project ID:${NC} "
read -r PROJECT_ID

echo -e "${YELLOW}GCP region (press Enter for us-central1):${NC} "
read -r REGION
REGION="${REGION:-us-central1}"
BUCKET_NAME="${PROJECT_ID}-research-agent"

echo -e "${YELLOW}OpenRouter API Key (openrouter.ai/keys):${NC} "
read -r OPENROUTER_KEY

echo -e "${YELLOW}Telegram Bot Token (from @BotFather):${NC} "
read -r TELEGRAM_TOKEN

echo -e "${YELLOW}Telegram Chat ID (from @userinfobot):${NC} "
read -r TELEGRAM_CHAT_ID

echo -e "${YELLOW}Google Drive Folder ID (from folder URL):${NC} "
read -r GDRIVE_FOLDER_ID

echo -e "${YELLOW}Path to service account JSON file:${NC} "
read -r SA_JSON_PATH

echo -e "${YELLOW}Firecrawl API Key (press Enter to skip):${NC} "
read -r FIRECRAWL_KEY

WEBHOOK_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")

echo -e "\n${BLUE}[1/6] Setting project...${NC}"
gcloud config set project "$PROJECT_ID"
echo -e "${GREEN}✓ Project: $PROJECT_ID${NC}\n"

# ── Enable APIs ───────────────────────────────────────────────────────────────
echo -e "${BLUE}[2/6] Enabling APIs...${NC}"
gcloud services enable \
    cloudfunctions.googleapis.com \
    cloudbuild.googleapis.com \
    secretmanager.googleapis.com \
    storage-api.googleapis.com \
    drive.googleapis.com \
    logging.googleapis.com \
    run.googleapis.com
echo -e "${GREEN}✓ APIs enabled${NC}\n"

# ── Store secrets ─────────────────────────────────────────────────────────────
echo -e "${BLUE}[3/6] Storing secrets in Secret Manager...${NC}"

store_secret() {
    local name=$1
    local value=$2
    echo "$value" | gcloud secrets create "$name" --data-file=- 2>/dev/null \
        || echo "$value" | gcloud secrets versions add "$name" --data-file=-
}

store_secret_file() {
    local name=$1
    local filepath=$2
    gcloud secrets create "$name" --data-file="$filepath" 2>/dev/null \
        || gcloud secrets versions add "$name" --data-file="$filepath"
}

store_secret "openrouter-api-key"        "$OPENROUTER_KEY"
store_secret "telegram-bot-token"        "$TELEGRAM_TOKEN"
store_secret "telegram-chat-id"          "$TELEGRAM_CHAT_ID"
store_secret "telegram-webhook-secret"   "$WEBHOOK_SECRET"
store_secret "gdrive-folder-id"          "$GDRIVE_FOLDER_ID"
store_secret_file "gdrive-service-account" "$SA_JSON_PATH"
[ -n "$FIRECRAWL_KEY" ] && store_secret "firecrawl-api-key" "$FIRECRAWL_KEY"

# Grant the default compute SA access to secrets
SA_EMAIL="$(gcloud projects describe "$PROJECT_ID" \
    --format='value(projectNumber)')-compute@developer.gserviceaccount.com"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/secretmanager.secretAccessor" --quiet
echo -e "${GREEN}✓ Secrets stored${NC}\n"

# ── Deploy: Telegram webhook ─────────────────────────────────────────────────
echo -e "${BLUE}[4/6] Deploying Telegram webhook function...${NC}"
gcloud functions deploy "$WEBHOOK_FUNCTION" \
    --gen2 \
    --runtime "$RUNTIME" \
    --trigger-http \
    --allow-unauthenticated \
    --entry-point telegram_webhook \
    --region "$REGION" \
    --memory 512MB \
    --timeout 540s \
    --cpu 1 \
    --max-instances 5 \
    --set-env-vars "GCP_PROJECT=$PROJECT_ID,RESEARCH_BUCKET=$BUCKET_NAME,BUCKET_LOCATION=$REGION" \
    --source .

WEBHOOK_URL=$(gcloud functions describe "$WEBHOOK_FUNCTION" \
    --region "$REGION" --gen2 \
    --format='value(serviceConfig.uri)')
echo -e "${GREEN}✓ Webhook URL: $WEBHOOK_URL${NC}\n"

# ── Register Telegram webhook ─────────────────────────────────────────────────
echo -e "${BLUE}[5/6] Registering Telegram webhook...${NC}"
curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setWebhook" \
    --data-urlencode "url=${WEBHOOK_URL}" \
    --data-urlencode "secret_token=${WEBHOOK_SECRET}" >/dev/null
echo -e "${GREEN}✓ Webhook registered${NC}"
curl -s -X POST "https://api.telegram.org/bot${TELEGRAM_TOKEN}/setMyCommands" \
    -H "Content-Type: application/json" \
    -d '{"commands":[{"command":"research","description":"Research any topic (asks clarifying questions)"},{"command":"skip","description":"Skip questions, research immediately"},{"command":"recall","description":"Re-send a stored report from memory"},{"command":"forget","description":"Remove a topic from memory"},{"command":"memory","description":"View all researched topics and costs"},{"command":"stats","description":"Total usage, cost, model statistics"},{"command":"list","description":"Browse stored files by date"},{"command":"help","description":"Show all commands"}]}' >/dev/null
echo -e "${GREEN}✓ Bot commands registered${NC}\n"

# ── Upload default config files ───────────────────────────────────────────────
echo -e "${BLUE}[6/6] Uploading default config to GCS...${NC}"

mb_err=$(gsutil mb -l "$REGION" "gs://$BUCKET_NAME" 2>&1) || {
    if echo "$mb_err" | grep -qi "already exists\|409"; then
        echo -e "${GREEN}✓ Bucket already exists${NC}"
    else
        echo -e "${YELLOW}⚠ Bucket create error: $mb_err${NC}"
        echo -e "${YELLOW}  Check manually: gsutil ls -L gs://$BUCKET_NAME${NC}"
    fi
}

cat <<EOF | gsutil cp - "gs://${BUCKET_NAME}/config/settings.json"
{
  "usd_to_inr": 84,
  "min_citations": 0,
  "max_papers_per_source": 15,
  "research_cooldown_days": 0
}
EOF
echo -e "${GREEN}✓ config/settings.json uploaded${NC}"

cat <<'EOF' | gsutil cp - "gs://${BUCKET_NAME}/config/scheduled_topics.txt"
# Add topics here (one per line) if you want scheduled research
# Lines starting with # are ignored
EOF
echo -e "${GREEN}✓ config/scheduled_topics.txt uploaded${NC}"

# ── Done ──────────────────────────────────────────────────────────────────────
echo -e "\n${BLUE}======================================${NC}"
echo -e "${GREEN}✓ DEPLOYMENT COMPLETE${NC}"
echo -e "${BLUE}======================================${NC}\n"

echo "Webhook : $WEBHOOK_URL"
echo ""
echo "Next steps:"
echo "  1. Share your Google Drive folder with this service account:"
echo "     $SA_EMAIL"
echo "  2. Send /help to your Telegram bot to verify"
echo ""
echo "Useful commands:"
echo "  gsutil cat gs://$BUCKET_NAME/config/settings.json   # view settings"
echo "  gsutil cat gs://$BUCKET_NAME/config/memory.json     # view memory"
echo "  gsutil ls -r gs://$BUCKET_NAME/                     # browse all files"
