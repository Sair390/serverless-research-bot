import base64
import json
import os
import re
import threading
import time
import urllib.parse
from datetime import datetime
from xml.etree import ElementTree

import functions_framework
import markdown as md_lib
import requests
from google.cloud import storage, secretmanager
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaInMemoryUpload

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
PROJECT_ID = os.environ.get("GCP_PROJECT", "your-project-id")
BUCKET_NAME = os.environ.get("RESEARCH_BUCKET", "research-agent-bucket")
BUCKET_LOCATION = os.environ.get("BUCKET_LOCATION", "asia-south1")

MODELS = [
    "deepseek/deepseek-v4-flash:free",
    "google/gemma-4-31b-it:free",
    "nvidia/nemotron-3-super-120b-a12b:free",
    "meta-llama/llama-3.3-70b-instruct:free",
]
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
ARXIV_API = "https://export.arxiv.org/api/query"

storage_client = storage.Client()
secret_client = secretmanager.SecretManagerServiceClient()

# ---------------------------------------------------------------------------
# Secrets
# ---------------------------------------------------------------------------
def get_secret(name):
    try:
        r = secret_client.access_secret_version(
            request={"name": f"projects/{PROJECT_ID}/secrets/{name}/versions/latest"}
        )
        return r.payload.data.decode("UTF-8").strip()
    except Exception as e:
        print(f"[ERROR] Secret '{name}': {e}")
        return None


OPENROUTER_KEY = get_secret("openrouter-api-key")
TELEGRAM_TOKEN = get_secret("telegram-bot-token")
TELEGRAM_CHAT_ID = get_secret("telegram-chat-id")
WEBHOOK_SECRET = get_secret("telegram-webhook-secret")
GDRIVE_FOLDER_ID = get_secret("gdrive-folder-id")
GDRIVE_SA_JSON = get_secret("gdrive-service-account")
FIRECRAWL_KEY = get_secret("firecrawl-api-key")  # optional; None disables web search

_MISSING_SECRETS = [
    name for name, val in (
        ("openrouter-api-key", OPENROUTER_KEY),
        ("telegram-bot-token", TELEGRAM_TOKEN),
        ("telegram-chat-id", TELEGRAM_CHAT_ID),
    ) if not val
]
if _MISSING_SECRETS:
    # Don't crash module load — IAM may still be propagating after first deploy.
    # Handlers below will fail explicitly and Cloud Logging will show the issue.
    print(f"[STARTUP-WARN] Missing required secrets: {_MISSING_SECRETS}. "
          f"Function will reject requests until secrets are accessible.")
if not WEBHOOK_SECRET:
    print("[WARN] 'telegram-webhook-secret' not set — webhook origin unverified")

TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}" if TELEGRAM_TOKEN else ""


def _require_secrets():
    """Re-fetch missing secrets lazily (handles IAM propagation delays)."""
    global OPENROUTER_KEY, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID, TELEGRAM_API
    global WEBHOOK_SECRET, GDRIVE_FOLDER_ID, GDRIVE_SA_JSON, FIRECRAWL_KEY
    if not OPENROUTER_KEY:
        OPENROUTER_KEY = get_secret("openrouter-api-key")
    if not TELEGRAM_TOKEN:
        TELEGRAM_TOKEN = get_secret("telegram-bot-token")
        if TELEGRAM_TOKEN:
            TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}"
    if not TELEGRAM_CHAT_ID:
        TELEGRAM_CHAT_ID = get_secret("telegram-chat-id")
    if not WEBHOOK_SECRET:
        WEBHOOK_SECRET = get_secret("telegram-webhook-secret")
    if not GDRIVE_FOLDER_ID:
        GDRIVE_FOLDER_ID = get_secret("gdrive-folder-id")
    if not GDRIVE_SA_JSON:
        GDRIVE_SA_JSON = get_secret("gdrive-service-account")
    if not FIRECRAWL_KEY:
        FIRECRAWL_KEY = get_secret("firecrawl-api-key")
    return all([OPENROUTER_KEY, TELEGRAM_TOKEN, TELEGRAM_CHAT_ID])

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def slugify(topic):
    # 57 chars max: longest callback prefix is "recall:" (7 chars), Telegram limit is 64
    slug = topic.lower().replace(" ", "-")[:57]
    slug = "".join(c for c in slug if c.isalnum() or c == "-")
    return slug or "unnamed-topic"


def sanitize_filename(topic):
    return "".join(c if c.isalnum() or c in " -_()" else "_" for c in topic)[:80]


def days_since(date_str):
    try:
        return (datetime.now() - datetime.strptime(date_str, "%Y-%m-%d")).days
    except Exception:
        return 999

# ---------------------------------------------------------------------------
# GCS — bucket, settings, memory
# ---------------------------------------------------------------------------
_bucket_cache = None

def get_bucket():
    global _bucket_cache
    if _bucket_cache is None:
        from google.cloud.exceptions import NotFound
        try:
            _bucket_cache = storage_client.get_bucket(BUCKET_NAME)
        except NotFound:
            print(f"[GCS] Creating bucket: {BUCKET_NAME}")
            _bucket_cache = storage_client.create_bucket(BUCKET_NAME, location=BUCKET_LOCATION)
    return _bucket_cache


def load_settings():
    defaults = {
        "usd_to_inr": 84,
        "min_citations": 0,
        "max_papers_per_source": 15,
        "research_cooldown_days": 3,
    }
    try:
        content = get_bucket().blob("config/settings.json").download_as_text()
        return {**defaults, **json.loads(content)}
    except Exception:
        return defaults


def load_memory():
    """Load memory + return (data, generation) for optimistic concurrency."""
    try:
        blob = get_bucket().blob("config/memory.json")
        blob.reload()
        content = blob.download_as_text()
        return json.loads(content), blob.generation
    except Exception:
        return {}, 0  # generation 0 = "object must not exist"


def save_memory(memory, generation=None):
    """Save memory using generation-match. Returns True on success."""
    from google.api_core.exceptions import PreconditionFailed
    try:
        blob = get_bucket().blob("config/memory.json")
        kwargs = {"content_type": "application/json"}
        if generation is not None:
            kwargs["if_generation_match"] = generation
        blob.upload_from_string(json.dumps(memory, indent=2), **kwargs)
        return True
    except PreconditionFailed:
        print("[save_memory] generation conflict — another writer won, will retry")
        return False
    except Exception as e:
        print(f"[ERROR] save_memory: {e}")
        return False


def update_memory(slug, entry_update_fn):
    """Read-modify-write memory[slug] with retry on concurrent conflict.
    entry_update_fn(existing_entry_or_None) -> new_entry_dict
    """
    for attempt in range(5):
        memory, gen = load_memory()
        memory[slug] = entry_update_fn(memory.get(slug))
        if save_memory(memory, generation=gen):
            return True
        time.sleep(0.2 * (2 ** attempt))  # exponential backoff
    print(f"[ERROR] update_memory: failed after 5 retries for slug={slug}")
    return False


def save_pending(chat_id, topic, questions, intent="literature"):
    def _set(existing):
        return {"topic": topic, "questions": questions, "current_index": 0, "answers": [], "intent": intent}
    update_memory(f"_pending_{chat_id}", _set)


def load_pending(chat_id):
    memory, _ = load_memory()
    return memory.get(f"_pending_{chat_id}")


def clear_pending(chat_id):
    def _remove(existing):
        return None
    memory, gen = load_memory()
    key = f"_pending_{chat_id}"
    if key in memory:
        del memory[key]
        save_memory(memory, generation=gen)


def save_to_gcs(content_bytes, gcs_path, content_type="text/markdown; charset=utf-8"):
    try:
        get_bucket().blob(gcs_path).upload_from_string(
            content_bytes, content_type=content_type
        )
        url = f"gs://{BUCKET_NAME}/{gcs_path}"
        print(f"[GCS] Saved: {url}")
        return url
    except Exception as e:
        print(f"[ERROR] GCS save '{gcs_path}': {e}")
        return None

# ---------------------------------------------------------------------------
# arXiv
# ---------------------------------------------------------------------------
def fetch_arxiv_papers(topic, max_results=15):
    query = urllib.parse.quote(topic)
    url = f"{ARXIV_API}?search_query=all:{query}&max_results={max_results}&sortBy=relevance&sortOrder=descending"
    try:
        resp = requests.get(url, timeout=60)
        root = ElementTree.fromstring(resp.content)
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        def _author_name(a):
            el = a.find("atom:name", ns)
            return el.text if el is not None and el.text else "Unknown"

        papers = []
        for entry in root.findall("atom:entry", ns):
            t_el = entry.find("atom:title", ns)
            s_el = entry.find("atom:summary", ns)
            i_el = entry.find("atom:id", ns)
            p_el = entry.find("atom:published", ns)
            if not all([t_el, s_el, i_el, p_el]):
                continue
            papers.append({
                "title": t_el.text.strip().replace("\n", " "),
                "authors": [_author_name(a) for a in entry.findall("atom:author", ns)],
                "abstract": s_el.text.strip().replace("\n", " "),
                "url": i_el.text.strip(),
                "published": p_el.text[:10],
                "citations": 0,
                "pdf": "",
            })
        print(f"[arXiv] {len(papers)} papers")
        return papers
    except Exception as e:
        print(f"[ERROR] arXiv: {e}")
        return []

# ---------------------------------------------------------------------------
# Semantic Scholar
# ---------------------------------------------------------------------------
def fetch_semantic_scholar(topic, max_results=15, min_citations=0):
    params = {
        "query": topic,
        "limit": max_results,
        "fields": "title,authors,abstract,year,url,openAccessPdf,citationCount",
    }
    try:
        resp = requests.get(
            "https://api.semanticscholar.org/graph/v1/paper/search",
            params=params, timeout=30
        )
        if resp.status_code != 200:
            print(f"[SemanticScholar] {resp.status_code}")
            return []
        papers = []
        for item in resp.json().get("data", []):
            if not item.get("abstract"):
                continue
            citations = item.get("citationCount") or 0
            if citations < min_citations:
                continue
            papers.append({
                "title": item.get("title", "").strip(),
                "authors": [a.get("name", "Unknown") for a in item.get("authors", [])],
                "abstract": item.get("abstract", "").replace("\n", " "),
                "url": item.get("url") or f"https://www.semanticscholar.org/paper/{item.get('paperId', '')}",
                "published": str(item["year"]) if item.get("year") else "unknown",
                "citations": citations,
                "pdf": (item.get("openAccessPdf") or {}).get("url", ""),
            })
        print(f"[SemanticScholar] {len(papers)} papers")
        return papers
    except Exception as e:
        print(f"[ERROR] SemanticScholar: {e}")
        return []


def merge_papers(arxiv_papers, ss_papers):
    seen = {p["title"].lower()[:60] for p in arxiv_papers}
    unique_ss = [p for p in ss_papers if p["title"].lower()[:60] not in seen]
    merged = arxiv_papers + unique_ss
    merged.sort(key=lambda p: p.get("citations", 0), reverse=True)
    return merged


# ---------------------------------------------------------------------------
# Firecrawl — general web search (optional)
# ---------------------------------------------------------------------------
def fetch_firecrawl_results(topic, max_results=5):
    if not FIRECRAWL_KEY:
        return []
    try:
        resp = requests.post(
            "https://api.firecrawl.dev/v1/search",
            headers={"Authorization": f"Bearer {FIRECRAWL_KEY}", "Content-Type": "application/json"},
            json={"query": topic, "limit": max_results},
            timeout=30,
        )
        if resp.status_code != 200:
            print(f"[Firecrawl] {resp.status_code}: {resp.text[:200]}")
            return []
        items = resp.json().get("data", [])
        results = []
        for item in items:
            meta = item.get("metadata", {})
            title = meta.get("title") or item.get("url", "")
            abstract = meta.get("description") or (item.get("markdown") or "")[:500]
            if not title or not abstract:
                continue
            results.append({
                "title": title.strip(),
                "authors": [],
                "abstract": abstract.strip().replace("\n", " "),
                "url": item.get("url", ""),
                "published": "web",
                "citations": 0,
                "pdf": "",
                "source": "web",
            })
        print(f"[Firecrawl] {len(results)} web results")
        return results
    except Exception as e:
        print(f"[ERROR] Firecrawl: {e}")
        return []

# ---------------------------------------------------------------------------
# LLM — model rotation + token/cost tracking
# ---------------------------------------------------------------------------
def call_llm(prompt, max_tokens=3000):
    for model in MODELS:
        try:
            print(f"[LLM] Trying: {model}")
            resp = requests.post(
                OPENROUTER_URL,
                headers={
                    "Authorization": f"Bearer {OPENROUTER_KEY}",
                    "HTTP-Referer": f"https://research-agent-{PROJECT_ID}.a.run.app",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens,
                    "temperature": 0.5,
                },
                timeout=90,
            )
            if resp.status_code == 200:
                data = resp.json()
                choices = data.get("choices", [])
                if not choices:
                    print(f"[LLM] {model} returned 0 choices")
                    continue
                result = choices[0].get("message", {}).get("content", "")
                if not result:
                    print(f"[LLM] {model} returned empty content")
                    continue
                usage = data.get("usage", {})
                in_tok = usage.get("prompt_tokens", 0)
                out_tok = usage.get("completion_tokens", 0)
                cost_usd = float(usage.get("cost", 0) or 0)
                print(f"[LLM] OK {model}: {len(result)} chars | {in_tok}+{out_tok} tok | ${cost_usd:.6f}")
                return result, model, in_tok, out_tok, cost_usd
            print(f"[LLM] {model} => {resp.status_code}: {resp.text[:150]}")
        except Exception as e:
            print(f"[LLM] {model} error: {e}")
    return None, None, 0, 0, 0.0


def detect_intent(message):
    """Returns 'learning' or 'literature' based on user message."""
    prompt = f"""Classify this research request into one of two modes:
- "learning": user wants to learn, understand basics, career guidance, roadmap, tutorials, how-to
- "literature": user wants academic papers, scientific articles, research findings, studies

Message: "{message}"

Reply with ONLY one word: learning OR literature"""
    result, _, _, _, _ = call_llm(prompt, max_tokens=10)
    if result and "learn" in result.lower():
        return "learning"
    return "literature"


def generate_clarifying_questions(topic, intent="literature"):
    if intent == "learning":
        focus = "their current skill level, what specific skills or concepts they want to master, and their goal (career change, upskilling, certification, project)"
    else:
        focus = "their research angle (theory/applications/recent breakthroughs), depth level, and specific subtopics or use cases of interest"
    prompt = f"""You are a research assistant. A user wants to explore: "{topic}"
Mode: {"learning guide" if intent == "learning" else "academic literature"}

Generate exactly 3 short, specific clarifying questions tailored to this topic to understand what they need.
Focus on: {focus}

Return ONLY a numbered list. No intro, no explanation.
1. [question]
2. [question]
3. [question]"""
    result, _, _, _, _ = call_llm(prompt, max_tokens=300)
    if not result:
        return [
            "What aspect interests you most — theory, applications, or recent breakthroughs?",
            "What is your background level with this topic?",
            "Is this for a specific project, general learning, or research work?",
        ]
    questions = []
    for line in result.strip().split("\n"):
        line = line.strip()
        if line and line[0].isdigit():
            q = line.split(".", 1)[-1].strip()
            if q:
                questions.append(q)
    return questions[:5] if questions else [
        "What aspect interests you most?",
        "Theory or practical applications?",
        "Any specific subtopics to focus on?",
    ]

# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------
def prompt_summary(topic, papers, context=None, intent="literature"):
    context_block = f"\n\nUser context:\n{context}" if context else ""
    sources_block = "\n\nSources:\n" + "\n\n".join(
        f"Title: {p['title']}\nAbstract: {p['abstract']}" for p in papers[:12]
    ) if papers else "\n\nNo external sources available — use your training knowledge."
    knowledge_note = "" if papers else "\n\n> _Note: Based on model training knowledge — no external sources found._"

    mode = "learning guide" if intent == "learning" else "research analysis"

    return f"""You are an expert analyst and educator. Your task: produce a rich, deeply useful {mode} on "{topic}".{context_block}

## MANDATORY elements (always include):
- **TL;DR** — 3 bullet points at the very top summarising the whole response
- **At least one concrete real-world example** per major concept (code snippet, analogy, case study — whatever fits best)
- **Action Plan** — explicit First / Middle / Last pipeline with realistic time estimates
- **Sources & References** — always at the end; list every source title, authors, URL/DOI if available; if model knowledge only, list known foundational works on the topic

## TOOLKIT — pick what fits this topic (do NOT force sections that don't apply):
| Block | Use when |
|-------|----------|
| What is X? | Topic needs definition |
| Core Concepts | Foundational ideas exist |
| How it works | Mechanism or process matters |
| Key Findings / Research | Literature mode with papers |
| Tools & Technologies | Practical stack needed |
| Learning Roadmap | Skill-building path needed |
| Common Mistakes | Failure patterns exist |
| Comparison / Trade-offs | Multiple approaches exist |
| Code Example | Topic is technical |
| Real-world Case Study | Concrete application helps |
| Difficulty Tags | `[Beginner]` `[Intermediate]` `[Advanced]` on each section |
| Open Questions / Gaps | Research mode |
| Action Plan | Always include |

## RULES:
1. NEVER use a fixed template — decide section order and selection based on what THIS topic needs
2. Each section: explain → example → so what (why it matters)
3. Use difficulty tags `[Beginner]` / `[Intermediate]` / `[Advanced]` on section headings
4. Action Plan must have: First (days 1-7), Middle (weeks 2-4), Last (month 2-3+)
5. Write for someone who is smart but new to this topic
6. Be specific — no vague advice like "learn the basics first"
7. Cite source titles inline where relevant
8. ALWAYS end with a ## Sources & References section — every paper/article/URL used, numbered list{knowledge_note}
{sources_block}"""


def prompt_mindmap(topic, summary):
    return f"""Convert this summary into a Markmap mind map hierarchy.

Rules:
- Use # for root (topic name), ## for main branches, ### for sub-topics, #### for details
- Branches should reflect the ACTUAL structure of this summary — not a fixed template
- 4-7 main branches based on what matters most for this topic
- 3-4 items per branch minimum
- No prose, only the markdown hierarchy

Topic: {topic}

Summary:
{summary}

Output ONLY the markdown hierarchy."""


def prompt_diagrams(topic, summary):
    return f"""Create two Mermaid diagrams for "{topic}" research.

First: concept relationship map using graph TD
Second: field development timeline using timeline

Format exactly:
```mermaid
graph TD
    A[Central Concept] --> B[Sub-concept]
    B --> C[Detail]
```

```mermaid
timeline
    title Development of {topic}
    section Early Stage
        Year : Discovery
    section Recent
        Year : Advancement
```

Be specific to the actual content. Use real concepts from the summary below.

Summary:
{summary}

Output ONLY the two mermaid code blocks."""

# ---------------------------------------------------------------------------
# Output builders
# ---------------------------------------------------------------------------
def build_papers_md(papers):
    lines = ["# Papers & References\n"]
    for i, p in enumerate(papers, 1):
        authors = ", ".join(p["authors"][:3])
        if len(p["authors"]) > 3:
            authors += " et al."
        entry = [
            f"## {i}. {p['title']}",
            f"**Authors:** {authors}  ",
            f"**Published:** {p['published']}  ",
            f"**URL:** {p['url']}  ",
        ]
        if p.get("citations"):
            entry.append(f"**Citations:** {p['citations']}  ")
        if p.get("pdf"):
            entry.append(f"**Open Access PDF:** {p['pdf']}  ")
        entry += ["", p["abstract"], ""]
        lines += entry
    return "\n".join(lines)


def extract_mermaid_blocks(text):
    if not text:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return re.findall(r'```mermaid[ \t]*\n(.*?)\n[ \t]*```', text, re.DOTALL)


def mermaid_to_png(mermaid_code):
    """Render mermaid to PNG via mermaid.ink. Falls back to pako-compressed format on length errors."""
    try:
        encoded = base64.urlsafe_b64encode(mermaid_code.encode()).decode()
        url = f"https://mermaid.ink/img/{encoded}"
        if len(url) > 7000:
            # URL likely to hit server limits; use pako (deflate) encoding for compression
            import zlib
            compressed = zlib.compress(mermaid_code.encode(), 9)
            pako = base64.urlsafe_b64encode(compressed).decode()
            url = f"https://mermaid.ink/img/pako:{pako}"
        resp = requests.get(url, timeout=30)
        if resp.status_code == 200:
            return resp.content
        print(f"[Mermaid] {resp.status_code} (url_len={len(url)}, diagram_len={len(mermaid_code)})")
        return None
    except Exception as e:
        print(f"[ERROR] mermaid_to_png: {e}")
        return None


def _extract_tldr(summary):
    import re
    m = re.search(r'##\s*TL[;:\s]*DR.*?\n(.*?)(?=\n##|\Z)', summary, re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).strip()[:800]
    return summary[:800]


def build_pdf_report(topic, date_str, model_used, summary, footer_text):
    from fpdf import FPDF
    import re as _re

    def _safe(text):
        text = _re.sub(r'\*{1,3}([^*]+)\*{1,3}', r'\1', text)
        text = _re.sub(r'`{1,3}[^`\n]*`{1,3}', lambda m: m.group(0).strip('`'), text)
        text = _re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)
        return text.encode('latin-1', errors='replace').decode('latin-1')

    pdf = FPDF(font_cache_dir="/tmp")
    pdf.set_auto_page_break(auto=True, margin=15)
    pdf.add_page()

    # Title block
    pdf.set_font('Helvetica', 'B', 15)
    pdf.multi_cell(0, 9, _safe(topic), align='C')
    pdf.set_font('Helvetica', '', 8)
    pdf.multi_cell(0, 5, _safe(f"{date_str}  |  {model_used}"), align='C')
    pdf.ln(5)

    pdf.set_font('Helvetica', '', 10)
    for line in summary.split('\n'):
        s = line.strip()
        if not s:
            pdf.ln(3)
            continue
        heading_m = _re.match(r'^(#{1,3})\s+(.*)', s)
        if heading_m:
            level = len(heading_m.group(1))
            sizes = {1: 13, 2: 11, 3: 10}
            pdf.ln(2)
            pdf.set_font('Helvetica', 'B', sizes.get(level, 10))
            pdf.multi_cell(0, 7, _safe(heading_m.group(2)))
            pdf.set_font('Helvetica', '', 10)
        elif _re.match(r'^[-*]\s+', s):
            item = _re.sub(r'^[-*]\s+', '', s)
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(0, 5, _safe('• ' + item), new_x='LMARGIN', new_y='NEXT')
        elif _re.match(r'^\d+\.\s+', s):
            pdf.set_x(pdf.l_margin + 4)
            pdf.multi_cell(0, 5, _safe(s), new_x='LMARGIN', new_y='NEXT')
        elif s.startswith('---'):
            pdf.ln(2)
            pdf.set_draw_color(180, 180, 180)
            pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
            pdf.ln(2)
        else:
            pdf.multi_cell(0, 5, _safe(s))

    pdf.ln(4)
    pdf.set_font('Helvetica', 'I', 7)
    pdf.multi_cell(0, 4, _safe(footer_text))

    return bytes(pdf.output())


def build_md_report(topic, date_str, model, num_papers, elapsed, summary, mindmap, diagrams, papers_md):
    parts = [
        f"# Research Report: {topic}\n*{date_str} | Model: {model} | {num_papers} papers | LLM: {elapsed}s*",
        summary,
        f"## Mind Map\n\n{mindmap}" if mindmap else None,
        f"## Concept Diagrams\n\n{diagrams}" if diagrams else None,
        papers_md,
    ]
    return "\n\n---\n\n".join(p for p in parts if p)


def build_html_report(md_content, mermaid_blocks):
    content = md_content.replace("\r\n", "\n").replace("\r", "\n")
    placeholders = {}
    for i, block in enumerate(mermaid_blocks):
        key = f"MERMAID_BLOCK_{i}"
        encoded = base64.urlsafe_b64encode(block.encode()).decode()
        img_tag = f'<p><img src="https://mermaid.ink/img/{encoded}" alt="Diagram {i+1}" style="max-width:100%;"></p>'
        # Use same regex as extract_mermaid_blocks to avoid whitespace mismatch
        content = re.sub(r'```mermaid\s*\n' + re.escape(block) + r'\s*\n```', key, content)
        placeholders[key] = img_tag
    html = md_lib.markdown(content, extensions=["tables", "fenced_code"])
    for key, img_tag in placeholders.items():
        html = html.replace(f"<p>{key}</p>", img_tag).replace(key, img_tag)
    return html

# ---------------------------------------------------------------------------
# Google Drive
# ---------------------------------------------------------------------------
def get_drive_service():
    if not GDRIVE_SA_JSON:
        return None
    try:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(GDRIVE_SA_JSON),
            scopes=["https://www.googleapis.com/auth/drive.file"],
        )
        return build("drive", "v3", credentials=creds, cache_discovery=False)
    except Exception as e:
        print(f"[ERROR] Drive service: {e}")
        return None


def upload_to_drive(html_content, filename):
    if not GDRIVE_FOLDER_ID:
        print("[Drive] No folder ID — skipping")
        return None, None
    service = get_drive_service()
    if not service:
        return None, None
    try:
        file = service.files().create(
            body={
                "name": filename,
                "mimeType": "application/vnd.google-apps.document",
                "parents": [GDRIVE_FOLDER_ID],
            },
            media_body=MediaInMemoryUpload(html_content.encode("utf-8"), mimetype="text/html"),
            fields="id,webViewLink",
        ).execute()
        print(f"[Drive] Created: {file.get('webViewLink')}")
        return file.get("webViewLink"), file.get("id")
    except Exception as e:
        print(f"[ERROR] Drive upload: {e}")
        return None, None

# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------
def _telegram_post(endpoint, *, max_retries=3, **kwargs):
    """POST to Telegram with 429 backoff handling. Returns Response or None."""
    for attempt in range(max_retries):
        try:
            resp = requests.post(f"{TELEGRAM_API}/{endpoint}", timeout=kwargs.pop("timeout", 10), **kwargs)
            if resp.status_code == 429:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 1))
                wait = min(retry_after, 30)
                print(f"[Telegram] 429 — sleeping {wait}s")
                time.sleep(wait)
                continue
            if resp.status_code >= 500:
                time.sleep(0.5 * (2 ** attempt))
                continue
            return resp
        except Exception as e:
            print(f"[ERROR] Telegram {endpoint} attempt {attempt + 1}: {e}")
            time.sleep(0.5 * (2 ** attempt))
    return None


def telegram_send(chat_id, text, parse_mode="Markdown"):
    if len(text) <= 4000:
        chunks = [text]
    else:
        chunks = []
        remaining = text
        while len(remaining) > 4000:
            split_at = remaining.rfind("\n", 0, 4000)
            if split_at == -1:
                split_at = 4000
            chunks.append(remaining[:split_at])
            remaining = remaining[split_at:].lstrip("\n")
        if remaining:
            chunks.append(remaining)
    for i, chunk in enumerate(chunks):
        _telegram_post("sendMessage",
                       json={"chat_id": chat_id, "text": chunk, "parse_mode": parse_mode})
        if i < len(chunks) - 1:
            time.sleep(0.3)


def telegram_send_file(chat_id, content_bytes, filename, caption=""):
    _telegram_post(
        "sendDocument",
        data={"chat_id": chat_id, "caption": caption[:1024], "parse_mode": "Markdown"},
        files={"document": (filename, content_bytes, "text/markdown")},
        timeout=60,
    )


def telegram_send_photo(chat_id, photo_bytes, caption=""):
    _telegram_post(
        "sendPhoto",
        data={"chat_id": chat_id, "caption": caption[:1024]},
        files={"photo": ("diagram.png", photo_bytes, "image/png")},
        timeout=30,
    )


def telegram_send_inline(chat_id, text, buttons):
    _telegram_post(
        "sendMessage",
        json={
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "Markdown",
            "reply_markup": {"inline_keyboard": buttons},
        },
    )

# ---------------------------------------------------------------------------
# Memory helpers
# ---------------------------------------------------------------------------
def send_recalled_report(chat_id, entry, topic_slug):
    try:
        gcs_path = entry.get("gcs_md_path", "")
        if gcs_path:
            content_bytes = get_bucket().blob(gcs_path).download_as_bytes()
            filename = gcs_path.split("/")[-1]
            telegram_send_file(chat_id, content_bytes, filename,
                               caption=f"📂 Recalled: {entry.get('topic', topic_slug)}")
        else:
            telegram_send(chat_id, f"⚠️ No file stored for `{entry.get('topic', topic_slug)}` — metadata only.")

        settings = load_settings()
        cost_inr = entry.get("total_cost_usd", 0) * settings.get("usd_to_inr", 84)
        doc_url = entry.get("google_doc_url", "")
        msg_parts = [
            f"📚 *{entry.get('topic', topic_slug)}*",
            f"Last run: {entry.get('last_run', 'unknown')} | {entry.get('run_count', 1)} runs",
            f"Total cost: ₹{cost_inr:.2f} (${entry.get('total_cost_usd', 0):.4f})",
        ]
        if doc_url:
            msg_parts.append(f"📄 [Open Google Doc]({doc_url})")
        telegram_send(chat_id, "\n".join(msg_parts))
    except Exception as e:
        telegram_send(chat_id, f"❌ Recall error: {e}")

# ---------------------------------------------------------------------------
# Core pipeline
# ---------------------------------------------------------------------------
def run_research(topic, chat_id, context=None, intent="literature"):
    t0 = datetime.now()
    topic_slug = slugify(topic)
    date_str = datetime.now().strftime("%Y-%m-%d")
    filename_base = f"{date_str} - {sanitize_filename(topic)}"
    settings = load_settings()

    telegram_send(chat_id, f"🔬 *Research started*: `{topic}`\n⏳ Checking sources...")

    # 1. Fallback chain — try each source, report pass/fail
    source_status = []

    arxiv_papers = fetch_arxiv_papers(topic, settings["max_papers_per_source"])
    source_status.append(f"arXiv: {'✅ ' + str(len(arxiv_papers)) if arxiv_papers else '❌ 0'}")

    ss_papers = fetch_semantic_scholar(topic, settings["max_papers_per_source"], settings["min_citations"])
    source_status.append(f"SS: {'✅ ' + str(len(ss_papers)) if ss_papers else '❌ 0'}")

    web_results = fetch_firecrawl_results(topic)
    source_status.append(f"Web search: {'✅ ' + str(len(web_results)) if web_results else '❌ 0'}")

    papers = merge_papers(arxiv_papers, ss_papers)
    seen_titles = {p["title"].lower()[:60] for p in papers}
    unique_web = [w for w in web_results if w["title"].lower()[:60] not in seen_titles]
    papers = papers + unique_web

    model_knowledge_only = not papers
    if model_knowledge_only:
        source_status.append("🧠 Model knowledge: ✅ fallback")
        telegram_send(chat_id,
            f"📊 Sources: {' | '.join(source_status)}\n"
            "⚠️ No external sources found — generating from model knowledge...")
    else:
        telegram_send(chat_id,
            f"📊 Sources: {' | '.join(source_status)}\n"
            f"📄 *{len(papers)} total*. Synthesizing...")

    papers_md = build_papers_md(papers) if papers else "# Sources\n\n_No external sources — generated from model knowledge._"

    # 2. LLM calls — accumulate tokens + cost
    total_in_tok = total_out_tok = 0
    total_cost_usd = 0.0

    summary, model_used, in_t, out_t, cost = call_llm(prompt_summary(topic, papers, context, intent), max_tokens=3000)
    total_in_tok += in_t
    total_out_tok += out_t
    total_cost_usd += cost

    if not summary:
        telegram_send(chat_id, "❌ All models failed. Try again in a few minutes.")
        return

    mindmap, _m, in_t, out_t, cost = call_llm(prompt_mindmap(topic, summary), max_tokens=1500)
    total_in_tok += in_t
    total_out_tok += out_t
    total_cost_usd += cost

    diagrams, _d, in_t, out_t, cost = call_llm(prompt_diagrams(topic, summary), max_tokens=1500)
    total_in_tok += in_t
    total_out_tok += out_t
    total_cost_usd += cost

    elapsed = int((datetime.now() - t0).total_seconds())

    # 3. Render mermaid diagrams
    mermaid_blocks = extract_mermaid_blocks(diagrams)
    diagram_pngs = [mermaid_to_png(b) for b in mermaid_blocks]

    # 4. Build report formats
    md_report = build_md_report(
        topic, date_str, model_used, len(papers), elapsed,
        summary, mindmap, diagrams, papers_md
    )
    html_report = build_html_report(md_report, mermaid_blocks)

    # 5. Save to GCS
    gcs_md_path = f"{date_str}/{topic_slug}/{filename_base}.md"
    save_to_gcs(md_report.encode("utf-8"), gcs_md_path)
    for i, png in enumerate(diagram_pngs):
        if png:
            save_to_gcs(png, f"{date_str}/{topic_slug}/diagram_{i + 1}.png", "image/png")

    # 6. Upload to Google Drive
    doc_url, _ = upload_to_drive(html_report, filename_base)

    usd_to_inr = settings["usd_to_inr"]
    cost_inr = total_cost_usd * usd_to_inr
    footer = f"⏱ {elapsed}s | {model_used} | {len(papers)} papers | {cost_inr:.2f} INR"
    doc_line = f"\nGoogle Doc: {doc_url}" if doc_url else ""

    # 7. Deliver via Telegram — PDF as primary report
    try:
        pdf_bytes = build_pdf_report(topic, date_str, model_used, summary, footer + doc_line)
        telegram_send_file(chat_id, pdf_bytes, f"{filename_base}.pdf",
                           caption=f"📄 *{topic}*\n\n{footer}", )
    except Exception as pdf_err:
        print(f"[WARN] PDF build failed: {pdf_err} — falling back to .md")
        telegram_send_file(chat_id, md_report.encode("utf-8"), f"{filename_base}.md",
                           caption=f"📄 {topic}")

    for i, png in enumerate(diagram_pngs):
        if png:
            telegram_send_photo(chat_id, png, caption=f"Diagram {i + 1}: {topic}")

    tldr = _extract_tldr(summary)
    doc_link = f"\n📄 [Open Google Doc]({doc_url})" if doc_url else ""
    telegram_send(chat_id,
        f"✅ *Research Complete*: `{topic}`\n\n*TL;DR*\n{tldr}{doc_link}")

    # 8. Update memory (with optimistic concurrency to handle parallel runs)
    def _build_entry(existing):
        existing = existing or {
            "run_count": 0, "total_input_tokens": 0,
            "total_output_tokens": 0, "total_cost_usd": 0.0,
        }
        return {
            **existing,
            "topic": topic,
            "last_run": date_str,
            "run_count": existing.get("run_count", 0) + 1,
            "total_input_tokens": existing.get("total_input_tokens", 0) + total_in_tok,
            "total_output_tokens": existing.get("total_output_tokens", 0) + total_out_tok,
            "total_cost_usd": existing.get("total_cost_usd", 0.0) + total_cost_usd,
            "model_used": model_used,
            "google_doc_url": doc_url or existing.get("google_doc_url", ""),
            "gcs_md_path": gcs_md_path,
        }
    update_memory(topic_slug, _build_entry)
    print(f"[DONE] {topic} | {elapsed}s | ${total_cost_usd:.4f}")

def _start_clarifying(chat_id, topic):
    """Detect intent, generate questions, store pending state, ask first question."""
    intent = detect_intent(topic)
    questions = generate_clarifying_questions(topic, intent)
    save_pending(chat_id, topic, questions, intent)
    mode_label = "📖 learning guide" if intent == "learning" else "🔬 literature research"
    telegram_send(chat_id,
        f"*Mode detected:* {mode_label}\n\n"
        f"Before I dive into *{topic}*, a few quick questions.\n\n"
        f"1. {questions[0]}\n\n_Send `/skip` to research without context._")

# ---------------------------------------------------------------------------
# Cloud Function: Telegram webhook
# ---------------------------------------------------------------------------
@functions_framework.http
def telegram_webhook(request):
    try:
        if not _require_secrets():
            print("[ERROR] telegram_webhook: required secrets still missing — rejecting request")
            return {"ok": True}, 200  # silent 200 to Telegram; check logs
        if WEBHOOK_SECRET:
            token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if token != WEBHOOK_SECRET:
                return {"ok": True}, 200

        data = request.get_json(silent=True) or {}

        # Inline button callbacks
        callback = data.get("callback_query", {})
        if callback:
            cb_data = callback.get("data", "")
            cb_chat_id = str(callback.get("from", {}).get("id", ""))
            cb_id = callback.get("id", "")

            if cb_chat_id != TELEGRAM_CHAT_ID:
                return {"ok": True}, 200

            try:
                requests.post(f"{TELEGRAM_API}/answerCallbackQuery",
                              json={"callback_query_id": cb_id}, timeout=5)
            except Exception as e:
                print(f"[ERROR] answerCallbackQuery: {e}")

            if cb_data.startswith("recall:"):
                slug = cb_data[len("recall:"):]
                memory, _ = load_memory()
                entry = memory.get(slug)
                if entry:
                    send_recalled_report(cb_chat_id, entry, slug)
                else:
                    telegram_send(cb_chat_id, "Memory entry not found.")
            elif cb_data.startswith("fresh:"):
                slug = cb_data[len("fresh:"):]
                memory, _ = load_memory()
                mem_entry = memory.get(slug, {})
                topic = mem_entry.get("topic", slug.replace("-", " "))
                telegram_send(cb_chat_id, f"🔄 Starting fresh research: `{topic}`")
                threading.Thread(target=run_research, args=(topic, cb_chat_id), daemon=False).start()

            return {"ok": True}, 200

        # Regular messages
        message = data.get("message", {})
        text = (message.get("text") or "").strip()
        chat_id = str(message.get("chat", {}).get("id", ""))

        if not text or not chat_id:
            return {"ok": True}, 200
        if chat_id != TELEGRAM_CHAT_ID:
            return {"ok": True}, 200  # silent ignore

        # Check for pending clarifying answers (non-command reply)
        pending = load_pending(chat_id)
        if pending and not text.startswith("/"):
            questions = pending["questions"]
            answers = pending.get("answers", [])
            answers.append(text)
            idx = pending.get("current_index", 0) + 1

            if idx < len(questions):
                # More questions — ask next one
                def _advance(existing):
                    if not existing:
                        return None
                    existing["answers"] = answers
                    existing["current_index"] = idx
                    return existing
                update_memory(f"_pending_{chat_id}", _advance)
                telegram_send(chat_id, f"{idx + 1}. {questions[idx]}")
            else:
                # All answered — run research with collected context
                clear_pending(chat_id)
                intent = pending.get("intent", "literature")
                context = "\n".join(f"Q: {questions[i]}\nA: {answers[i]}" for i in range(len(questions)))
                threading.Thread(target=run_research, args=(pending["topic"], chat_id, context, intent), daemon=False).start()
            return {"ok": True}, 200

        # /research [-f] <topic>
        if text.startswith("/research ") or text == "/research":
            raw = text[len("/research"):].strip()
            force = raw.startswith("-f ")
            topic = raw[3:].strip() if force else raw

            if not topic:
                telegram_send(chat_id,
                    "Usage: `/research <topic>`\nForce re-run: `/research -f <topic>`")
            elif force:
                threading.Thread(target=run_research, args=(topic, chat_id), daemon=False).start()
            else:
                _start_clarifying(chat_id, topic)

        # /skip — run research without answering clarifying questions
        elif text == "/skip":
            pending = load_pending(chat_id)
            if pending:
                clear_pending(chat_id)
                intent = pending.get("intent", "literature")
                threading.Thread(target=run_research, args=(pending["topic"], chat_id, None, intent), daemon=False).start()
            else:
                telegram_send(chat_id, "No pending research. Use `/research <topic>` to start.")

        # /recall <topic>  |  /get <topic>
        elif text.startswith("/recall ") or text.startswith("/get "):
            prefix = "/recall " if text.startswith("/recall ") else "/get "
            topic = text[len(prefix):].strip()
            memory, _ = load_memory()
            entry = memory.get(slugify(topic))
            if entry:
                send_recalled_report(chat_id, entry, slugify(topic))
            else:
                telegram_send(chat_id,
                    f"No memory of: `{topic}`\nUse `/research {topic}` first.")

        # /forget <topic>
        elif text.startswith("/forget "):
            topic = text[len("/forget "):].strip()
            if not topic:
                telegram_send(chat_id, "Usage: `/forget <topic>`")
            else:
                slug = slugify(topic)
                # Use update_memory for atomic delete (handles concurrent writes)
                def _delete(_existing):
                    return None  # signal: removed below
                memory, gen = load_memory()
                if slug in memory:
                    del memory[slug]
                    if save_memory(memory, generation=gen):
                        telegram_send(chat_id, f"✅ Forgotten: `{topic}`\n_(GCS files retained — delete manually if needed)_")
                    else:
                        telegram_send(chat_id, f"⚠️ Forget conflicted with concurrent write. Try again.")
                else:
                    telegram_send(chat_id, f"Not in memory: `{topic}`")

        # /memory
        elif text == "/memory":
            memory, _ = load_memory()
            settings = load_settings()
            usd_to_inr = settings.get("usd_to_inr", 84)
            if not memory:
                telegram_send(chat_id, "No research in memory yet.")
            else:
                lines = ["📚 *Research Memory:*\n"]
                for slug, entry in sorted(memory.items(),
                                          key=lambda x: x[1].get("last_run", ""), reverse=True):
                    cost_inr = entry.get("total_cost_usd", 0) * usd_to_inr
                    lines.append(
                        f"• `{entry.get('topic', slug)}`\n"
                        f"  Last: {entry.get('last_run')} | {entry.get('run_count', 1)} runs | ₹{cost_inr:.2f}"
                    )
                telegram_send(chat_id, "\n".join(lines))

        # /stats
        elif text == "/stats":
            memory, _ = load_memory()
            settings = load_settings()
            usd_to_inr = settings.get("usd_to_inr", 84)
            total_runs = sum(e.get("run_count", 1) for e in memory.values())
            total_usd = sum(e.get("total_cost_usd", 0) for e in memory.values())
            total_tok = sum(
                e.get("total_input_tokens", 0) + e.get("total_output_tokens", 0)
                for e in memory.values()
            )
            model_counts = {}
            for e in memory.values():
                m = e.get("model_used", "unknown")
                model_counts[m] = model_counts.get(m, 0) + e.get("run_count", 1)
            model_lines = "\n".join(
                f"  • `{m}`: {c} runs"
                for m, c in sorted(model_counts.items(), key=lambda x: -x[1])
            )
            top = sorted(memory.items(), key=lambda x: x[1].get("run_count", 1), reverse=True)[:5]
            topic_lines = "\n".join(
                f"  • `{e.get('topic', s)}` ({e.get('run_count', 1)} runs)" for s, e in top
            )
            telegram_send(chat_id, f"""📊 *Research Agent Stats*

Topics researched: {len(memory)}
Total runs: {total_runs}
Total tokens: {total_tok:,}
Total cost: ₹{total_usd * usd_to_inr:.2f} (${total_usd:.4f})

*Models used:*
{model_lines or '  none yet'}

*Top topics:*
{topic_lines or '  none yet'}""")

        # /list
        elif text in ("/list", "/list@researchbot"):
            try:
                blobs = list(storage_client.list_blobs(BUCKET_NAME, prefix="20"))
                by_date = {}
                for blob in blobs:
                    parts = blob.name.split("/")
                    if len(parts) >= 2 and parts[0].startswith("20"):
                        by_date.setdefault(parts[0], set()).add(parts[1])
                if not by_date:
                    telegram_send(chat_id, "Nothing stored yet.")
                else:
                    lines = ["📁 *Stored Research:*\n"]
                    for date_key in sorted(by_date.keys(), reverse=True)[:7]:
                        topics_str = ", ".join(f"`{t}`" for t in sorted(by_date[date_key]))
                        lines.append(f"*{date_key}*: {topics_str}")
                    telegram_send(chat_id, "\n".join(lines))
            except Exception as e:
                telegram_send(chat_id, f"❌ Error: {e}")

        # /help | /start
        elif text in ("/help", "/start"):
            telegram_send(chat_id, """🔬 *Research Agent*

*Commands:*
• `/research <topic>` — Research any topic
• `/research -f <topic>` — Force re-run (skip questions + cooldown)
• `/skip` — Skip clarifying questions, research immediately
• `/recall <topic>` — Re-send stored report from memory
• `/forget <topic>` — Remove topic from memory
• `/memory` — All remembered topics + cost breakdown
• `/stats` — Total usage, cost, model stats
• `/list` — Browse stored files by date
• `/help` — This message

*What you get per research run:*
📄 `.md` file attachment (Obsidian-ready, Markmap mind map)
📊 Mermaid diagrams rendered as photos
📝 Google Doc (editable, embedded diagrams)
📁 All saved to Google Cloud Storage

*Sources:* arXiv + Semantic Scholar + Web
*Models:* DeepSeek V4 → Gemma 4 → Nemotron 120B → Llama 3.3 (fallback chain)
_Just type anything to start researching — no command needed._""")

        # Free text → auto research (catch-all for non-command messages)
        elif not text.startswith("/"):
            lines = [l.strip() for l in text.splitlines()
                     if l.strip() and not l.strip().startswith("http")]
            clean_topic = lines[0] if lines else text
            _start_clarifying(chat_id, clean_topic)

        return {"ok": True}, 200

    except Exception as e:
        print(f"[ERROR] Webhook: {e}")
        return {"ok": True}, 200


# ---------------------------------------------------------------------------
# Cloud Function: Scheduled research
# ---------------------------------------------------------------------------
@functions_framework.http
def scheduled_research(request):
    try:
        if not _require_secrets():
            return {"status": "error", "message": "required secrets missing"}, 500
        try:
            content = get_bucket().blob("config/scheduled_topics.txt").download_as_text(encoding="utf-8")
            topics = [
                line.strip() for line in content.splitlines()
                if line.strip() and not line.startswith("#")
            ]
        except Exception:
            print("[Scheduler] No config/scheduled_topics.txt in GCS")
            telegram_send(TELEGRAM_CHAT_ID,
                "⚙️ *Scheduler*: No topics configured.\n"
                f"Upload: `gsutil cp scheduled_topics.txt gs://{BUCKET_NAME}/config/scheduled_topics.txt`"
            )
            return {"status": "no_config"}, 200

        settings = load_settings()
        memory, _ = load_memory()
        cooldown = settings.get("research_cooldown_days", 3)
        skipped = []
        due_topic = None

        for topic in topics:
            entry = memory.get(slugify(topic))
            if entry and days_since(entry.get("last_run", "")) < cooldown:
                skipped.append(f"{topic} ({days_since(entry.get('last_run', ''))}d ago)")
            else:
                due_topic = topic
                break  # one topic per invocation — scheduler fires 2x daily

        print(f"[Scheduler] Due: {due_topic or 'none'}, Skipped: {skipped}")
        if due_topic:
            run_research(due_topic, TELEGRAM_CHAT_ID)
        return {"status": "ok", "ran": [due_topic] if due_topic else [], "skipped": skipped}, 200

    except Exception as e:
        print(f"[ERROR] Scheduler: {e}")
        return {"status": "error", "message": str(e)}, 500
