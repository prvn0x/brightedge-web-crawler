from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from datetime import datetime, timezone

from app.models.schemas import CrawlRequest, CrawlResponse
from app.services.fetcher import fetch
from app.services.extractor import extract
from app.services.classifier.factory import get_classifier

# Rate limiter — keyed by client IP address.
# In production, key by API token instead: get_remote_address → get_api_key
# Limits: 10 crawl requests/minute per IP (crawling is expensive — Playwright + NLP)
limiter = Limiter(key_func=get_remote_address)

app = FastAPI(
    title="URL Metadata Crawler API",
    description=(
        "Fetch any URL, extract structured metadata, and classify topics "
        "using pluggable NLP classifiers (KeyBERT or Ollama)."
    ),
    version="1.0.0",
)

# Register rate limit exceeded handler — returns 429 with a clear error message
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    # allow_origins=["*"] is intentional for this demo/POC — any browser origin can call the API.
    # In production, replace "*" with a whitelist of trusted origins:
    #   allow_origins=["https://your-dashboard.com", "https://internal-tool.company.com"]
    # Keeping "*" here since this is an internal data pipeline API with no user-facing browser client.
    allow_origins=["*"],
    allow_methods=["POST", "GET"],  # restrict to only the methods the API actually uses
    allow_headers=["Content-Type", "Authorization"],
)


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@app.post("/crawl", response_model=CrawlResponse)
@limiter.limit("10/minute")  # 10 requests per minute per IP — crawl is expensive (Playwright + NLP)
async def crawl(request: Request, body: CrawlRequest):
    url = str(body.url)

    try:
        html = await fetch(url)
    except ValueError as e:
        raise HTTPException(status_code=415, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch URL: {e}")

    try:
        metadata = extract(html, url)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to extract metadata: {e}")

    try:
        classifier = get_classifier()
    except ValueError as e:
        raise HTTPException(status_code=500, detail=str(e))

    topics = await classifier.classify(
        text=metadata["body_text"],
        title=metadata.get("title", ""),
    )

    return CrawlResponse(
        url=url,
        canonical_url=metadata["canonical_url"],
        title=metadata["title"],
        description=metadata["description"],
        og_title=metadata["og_title"],
        og_description=metadata["og_description"],
        og_image=metadata["og_image"],
        meta_keywords=metadata["meta_keywords"],
        topics=topics,
        word_count=metadata["word_count"],
        crawled_at=datetime.now(timezone.utc),
        classifier_used=classifier.name,
    )
