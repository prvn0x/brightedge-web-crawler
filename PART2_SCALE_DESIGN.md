# Part 2 — Scale Design: Operationalizing Billions of URLs

**Goal:** Process billions of URLs per month on AWS with no single point of failure, independent scaling per processing stage, and cost-optimised instance selection per workload type.

See companion docs:

- https://excalidraw.com/#json=pnko1i9RkIaUwK_-r1LXR,t5VCsMM1wDJh1Q5TYJqYtg — end-to-end AWS pipeline with 4 dedicated fleets, inter-stage SQS queues, deduplication, and trade-off annotations

- Drive: https://drive.google.com/file/d/1LJVRck5luyA0HyG5gXOOBSMgItKKFOX1/view?usp=sharing 

- [`docs/database-schema.md`](docs/database-schema.md) — all data schemas: MySQL input, DynamoDB (`url_metadata` + `domain_metadata`), S3 layout, Aurora (`crawl_results` + `crawl_topics`)

---

## Functional Requirements (OA)

1. **Crawl the full web** starting from a set of seed URLs
2. **Extract text data** (title, description, body, metadata) from each page
3. **Store the metadata and content** in a unified, queryable schema
4. **Input:** Billions of URLs delivered via text file and/or MySQL table partitioned by year-month
5. **Output:** Structured metadata + classified topics stored across DynamoDB, S3, and Aurora

---

## Non-Functional Requirements

| Requirement | Target |
|---|---|
| **Fault tolerance** | Survive fleet crashes without losing progress or re-crawling completed URLs |
| **Politeness** | Respect `robots.txt` crawl delays; never exceed 1 req/sec per domain |
| **Scalability** | Handle 1 billion+ URLs per month |
| **Efficiency** | Complete a monthly batch within the target window; avoid duplicate work |
| **Cost** | Optimise instance selection per workload type; use spot/serverless where safe |
| **Reliability** | 99% of URLs complete all pipeline stages without landing in DLQ |

---

## Input Sources — How URLs Enter the System

### Source 1: Text File

A batch text file (one URL per line, up to billions of entries) is uploaded to S3. An **Enqueue Job** reads it line by line, deduplicates against DynamoDB, and pushes valid URLs to SQS Main Queue in batches of 10 (SQS batch limit).

```
text_file.txt (S3 upload)
      │
  [Enqueue Job]
      │  reads line by line
      │  dedup check → DynamoDB
      │  batch send → SQS Main Queue (10 per batch)
      ▼
SQS Main Queue (Frontier)
```

### Source 2: MySQL Table

URLs arrive pre-loaded in a MySQL table partitioned by `year_month`. The same Enqueue Job queries `status = 'PENDING'` rows for the target month, pushes them to SQS, and marks them `QUEUED`.

```sql
SELECT url FROM crawl_urls
WHERE year_month = '2025-07' AND status = 'PENDING'
ORDER BY priority ASC
LIMIT 10000;
-- then: UPDATE crawl_urls SET status='QUEUED' WHERE ...
```

See `docs/database-schema.md` for the full MySQL schema.

### Seed URLs — Frontier Bootstrap

For a fresh crawl, a small set of high-value seed URLs (e.g., homepages of top 1M domains from Tranco/Alexa) is loaded into SQS Main Queue at batch start. Every page the crawlers fetch adds new URLs back to the frontier — the crawl expands recursively from there.

---

## Core Design Principle: Decoupled Processing Fleets

The Part 1 monolith (`fastapi` app) handles Fetch → Extract → Classify → Store in a single synchronous request. That works for a REST API but fails at scale for three reasons:

| Problem | Monolithic Worker | Decoupled Fleets |
|---|---|---|
| Stage crash | All steps fail together | Only crashed fleet halts; others keep processing |
| Bottleneck scaling | Must scale whole worker for one slow stage | Scale only the bottleneck fleet |
| Instance cost | Same instance type for all work | Fetch = I/O instance, Classify = GPU instance |
| Changing requirements | Must re-crawl everything to re-parse | Re-run only the relevant fleet stage |

The solution is 4 independent fleets, each consuming from its own SQS queue:

```
SQS Main Queue (Frontier)
      │
      ▼
[Fetch Fleet]  ─── SQS Fetch→Extract ───► [Extract Fleet]
                                                  │
                                        SQS Extract→Classify
                                                  │
                                                  ▼
                                        [Classify Fleet]
                                                  │
                                       SQS Classify→Store
                                                  │
                                                  ▼
                                         [Store Fleet]
                                        /     │      \
                                       S3  DynamoDB  Aurora
```

**Key benefit of 2-phase raw-store-first approach:** The Fetch Fleet writes raw HTML to S3 *immediately* before any downstream processing. If the Extract or Classify fleet crashes, the raw HTML is already safe — no re-crawl needed. Simply re-queue the S3 path.

---

## Fleet Details

### Fleet 1 — Fetch Fleet (I/O-bound)

**What it does:** Poll SQS Main Queue → check politeness rules → fetch URL (httpx or Playwright) → write raw HTML to S3 → hash HTML for content dedup → emit to Fetch→Extract Queue.

**Code reuse:** `app/services/fetcher.py` — two-tier fetch strategy (httpx → Playwright fallback) runs inside each worker unchanged.

**Instance type:** `c5.large` (2 vCPU, 4GB RAM). Network I/O bound — compute is minimal. Playwright adds ~250MB overhead per active browser context.

**Scaling trigger:** SQS Main Queue depth. Target: 1 task per 200 queued messages.

**Output message (Fetch → Extract Queue):**
```json
{
  "url":           "string",
  "s3_html_path":  "s3://crawler-data/raw-html/2025-07/amazon.com/abc123.html.gz",
  "content_hash":  "sha256:a3f9b12c...",
  "status_code":   200,
  "fetch_method":  "httpx | playwright",
  "depth":         3,
  "crawled_at":    "ISO 8601"
}
```

> **Why S3 path, not raw HTML in the message:** SQS messages have a 256KB size limit (configurable up to 256KB; S3-backed up to 2GB but adds cost and latency). Average web pages are ~2MB — far too large for the message body. The correct pattern is to store the payload in S3 (optimised for large objects) and pass only the pointer (S3 path) in the queue message. This keeps queue throughput high and message processing fast.

---

### Fleet 2 — Extract Fleet (CPU-light)

**What it does:** Read HTML from S3 path → run BeautifulSoup extraction → discover new URLs from HTML → write new URLs to DynamoDB (`status=PENDING`, `depth=parent_depth+1`) for the Smart URL Scheduler to enqueue → emit structured metadata to Extract→Classify Queue.

**URL discovery:** Every page parsed by the Extract Fleet may contain links to new pages. Those URLs are deduplicated against DynamoDB (URL as PK) before writing — if the URL already exists (already crawled or in-flight), it is skipped. If `depth > MAX_DEPTH` (20), it is discarded to prevent crawler traps. New URLs are written to DynamoDB with `status=PENDING`; the Smart URL Scheduler drip-feeds them to SQS Main Queue at a controlled per-domain rate.

**Code reuse:** `app/services/extractor.py` — unchanged.

**Instance type:** `t3.medium` (2 vCPU, 4GB RAM). Parsing HTML with lxml is fast and CPU-light (~10–50ms per page).

**Scaling trigger:** Fetch→Extract Queue depth.

**Output message (Extract → Classify Queue):**
```json
{
  "url":            "string",
  "canonical_url":  "string",
  "title":          "string",
  "description":    "string | null",
  "og_title":       "string | null",
  "og_description": "string | null",
  "og_image":       "string | null",
  "meta_keywords":  ["string"],
  "body_text":      "string  (≤ 2500 chars — classifier budget)",
  "word_count":     1842,
  "content_hash":   "sha256:a3f9b12c...",
  "depth":          3,
  "s3_html_path":   "string"
}
```

---

### Fleet 3 — Classify Fleet (CPU/GPU-bound)

**What it does:** Read extracted metadata → run topic classification → emit full crawl result to Classify→Store Queue.

**Code reuse:** `app/services/classifier/` — unchanged. Classifier selected by `CLASSIFIER` env var at fleet launch time.

**Instance type (KeyBERT):** `c5.2xlarge` (8 vCPU, 16GB RAM). all-MiniLM-L6-v2 is CPU-efficient; multiple workers per instance.

**Instance type (Ollama):** `g4dn.xlarge` (4 vCPU, 16GB RAM, 1× T4 GPU). Ollama drops from ~2s (CPU) to ~300ms (GPU). Isolated fleet means GPU instances are not wasted on Fetch/Extract work.

**Scaling trigger:** Extract→Classify Queue depth. This fleet is typically the bottleneck — it gets more instances allocated relative to others.

**Swapping classifiers:** `CLASSIFIER=keybert` vs `CLASSIFIER=ollama` is set as an ECS task environment variable. No code changes needed.

**Output message (Classify → Store Queue):**
```json
{
  "url":             "string",
  "canonical_url":   "string",
  "title":           "string",
  "description":     "string | null",
  "og_title":        "string | null",
  "og_description":  "string | null",
  "og_image":        "string | null",
  "meta_keywords":   ["string"],
  "topics":          [{"topic": "compact toaster", "score": 0.9134}],
  "word_count":      1842,
  "content_hash":    "sha256:a3f9b12c...",
  "depth":           3,
  "crawled_at":      "ISO 8601",
  "s3_html_path":    "string",
  "classifier_used": "keybert"
}
```

---

### Fleet 4 — Store Fleet (I/O-bound, parallel writes)

**What it does:** Read full crawl result → write concurrently to 3 storage sinks → ack SQS message → update URL status in DynamoDB to `DONE`.

**Code reuse:** New `worker/store.py` module (thin wrapper around 3 async write calls). Pydantic models reused unchanged.

**Instance type:** `t3.medium`. All 3 writes are async I/O — network-bound, not compute-bound.

**Scaling trigger:** Classify→Store Queue depth.

**Why 3 sinks?**

| Sink | Access Pattern | Why |
|---|---|---|
| DynamoDB | `GET /metadata?url=...` → O(1) lookup | Real-time API reads; 365-day TTL auto-expires old data |
| S3 | Archive + Athena queries | Raw HTML at ~$0.023/GB/month; Glue/Athena for analytics |
| Aurora | `GROUP BY domain`, joins, trend reports | SQL analytics; Serverless v2 scales to zero between batch runs |

---

## Politeness — Respecting robots.txt and Rate Limits

Politeness means never overloading any target server. Two layers of enforcement:

### Layer 1 — robots.txt Compliance

Every domain publishes a `robots.txt` file specifying:
- **Disallow paths** — URLs the crawler must not fetch
- **Crawl-delay** — minimum seconds between requests to that domain
- **User-agent rules** — which crawlers these rules apply to

```
# Example robots.txt
User-agent: *
Disallow: /private
Crawl-delay: 10
```

**Implementation:** The Fetch Fleet checks the `domain_metadata` DynamoDB table before every request:

```
1. Extract domain from URL
2. Check domain_metadata — record exists?
   NO  → fetch /robots.txt → write domain_metadata → proceed
   YES → check TTL (re-fetch if robots.txt is > 24h old)
3. Is this URL path in disallow list?
   YES → ack SQS message (skip URL silently)
   NO  → continue
4. Check crawl_delay + last_crawled_at
   If (now - last_crawled_at) < crawl_delay:
       → re-queue with SQS visibility_timeout = remaining delay
   Else → proceed to fetch → update last_crawled_at
```

`domain_metadata` table stores: `domain`, `robots_disallow` (list), `robots_crawl_delay`, `robots_fetched_at`, `last_crawled_at`. See `docs/database-schema.md` for full schema.

### Layer 2 — Per-Domain Rate Limiting (1 req/sec)

Even when robots.txt specifies no crawl-delay, industry standard is a maximum of **1 request per second per domain**. Enforced via a Redis sliding window rate limiter:

```
Fetch Fleet → Redis rate limiter check (domain key, 1 req/sec window)
   ALLOWED  → proceed to fetch
   BLOCKED  → re-queue with SQS visibility_timeout = retry_after + jitter
```

**Jitter** — adding random milliseconds (0–500ms) to the retry time prevents multiple crawlers that hit the same blocked domain from all returning to the queue simultaneously and hammering it again in sync.

### Layer 3 — Smart URL Scheduler (optional, high-scale optimisation)

**Problem:** When the Extract Fleet pulls 500 URLs from amazon.com in one batch, all 500 hit the rate limiter, get re-queued, come back together again — wasting compute in a loop.

**Solution:** Extract Fleet writes new URLs to DynamoDB (`status=PENDING`) instead of directly to SQS. A dedicated **URL Scheduler** job (runs every 30s) queries PENDING URLs, groups by domain, respects each domain's crawl_delay, and drip-feeds URLs to SQS at a controlled per-domain rate.

```
Extract Fleet → DynamoDB (status=PENDING)
                    ↑
           URL Scheduler (every 30s)
              - group by domain
              - check crawl_delay per domain
              - enqueue at controlled rate with domain-aware priority
              → SQS Main Queue
```

This eliminates thundering herd on popular domains and makes crawl-delay compliance automatic.

---

## URL & Content Deduplication

### 1. URL Deduplication — Don't crawl the same URL twice

Before any URL is enqueued, check if it already exists in DynamoDB (URL is the partition key):

```
Extract Fleet finds new URL
        │
        ▼
DynamoDB: url exists?
   YES → skip (already crawled or in-flight)
   NO  → write {url, status=QUEUED, depth=parent_depth+1} → enqueue to SQS
```

DynamoDB point lookups are O(1) at single-digit millisecond latency. URL as partition key means no additional index needed.

> **Why not a Bloom filter?**
> A Bloom filter returns false positives — it can claim a URL was already crawled when it wasn't, causing us to permanently skip valid URLs. At 10B URLs, a Redis set holding URL hashes (~20 bytes each) costs ~200GB — fits in a single ElastiCache r6g.16xlarge. Given no memory constraint, DynamoDB is preferred: it is accurate, durable, and doubles as our URL status store. A Bloom filter is only worth considering under extreme memory constraints with explicit stakeholder sign-off on the false-positive loss rate.

### 2. Content Deduplication — Don't classify duplicate content

Different URLs often serve identical content (mirrors, pagination, duplicate listings). We skip the expensive Classify Fleet for content we've already processed.

**How:** The Fetch Fleet computes SHA-256 of raw HTML and includes it in the SQS message. The Extract Fleet checks DynamoDB via a GSI on `content_hash`:

```
Extract Fleet: check DynamoDB GSI(content_hash)
   MATCH FOUND → skip Classify Queue (content already classified)
   NO MATCH    → enqueue to Classify Queue
```

DynamoDB GSI lookup is O(log n). This check is negligible overhead compared to a Playwright fetch or NLP classification.

**Alternative considered — Redis Set:** O(1) lookups but ~320GB RAM (32 bytes × 10B hashes) needs a large cluster. DynamoDB GSI avoids extra infrastructure and is durable.

---

## Crawler Trap Prevention — Max Depth

Some sites generate endless unique URLs (calendar links, infinite scroll, self-referencing pages) designed to trap crawlers indefinitely.

**Solution:** Every URL record carries a `depth` integer — number of hops from the nearest seed URL. The Extract Fleet checks depth before enqueueing any discovered URL:

```
Seed URL          → depth = 0
├── Linked URL    → depth = 1
│   └── Link      → depth = 2
│       ...
│           └── depth > MAX_DEPTH (e.g. 20) → DISCARD, do not enqueue
```

One integer field, one comparison — zero overhead, eliminates the trap entirely.

---

## Fault Tolerance

### SQS Visibility Timeout — No Message Loss

When a Fetch Fleet worker pulls a URL from SQS, SQS hides the message from all other workers for the **visibility timeout** duration. If the worker crashes mid-fetch, the timeout expires and the message reappears — another worker picks it up. No data is ever lost.

### Exponential Backoff + Dead Letter Queue

Failed messages are retried with exponential backoff:

```
Attempt 1: visibility_timeout = 30s
Attempt 2: visibility_timeout = 2min
Attempt 3: visibility_timeout = 5min
Attempt 4: visibility_timeout = 15min
Attempt 5: visibility_timeout = 30min
           ↓ (maxReceiveCount = 5)
Dead Letter Queue → SNS Alert → PagerDuty / Slack
```

DLQ messages represent genuinely unreachable URLs (site down, domain gone, permanent 4xx). Retained 14 days for manual triage. Not retried automatically.

> **Kafka vs SQS:** Kafka requires manual implementation of exponential backoff (separate retry topic + timestamp in message). SQS provides it natively via `ApproximateReceiveCount` and configurable visibility timeouts — chosen here for operational simplicity.

### Partial Failure Isolation

If the Classify Fleet crashes entirely:
- Fetch and Extract fleets keep running, filling the Extract→Classify Queue
- SQS retains messages for up to 14 days — acts as a buffer
- When Classify Fleet recovers, it drains the backlog — **no data loss, no re-crawl**

This is the core advantage of decoupled fleets over a monolith.

### Redis Failure

Redis handles rate limiting and DNS caching. If unavailable:
- Rate limiting is bypassed (crawl runs slightly faster than politeness prefers — acceptable short-term)
- DNS cache misses fall through to DNS providers directly
- **Processing continues** — Redis is an optimisation, not a hard dependency

---

## DNS Optimisation

At 1B+ URLs/month, DNS resolution is a hidden bottleneck. Third-party DNS providers impose rate limits.

### 1. DNS Caching in Redis

Cache `domain → IP` with a TTL (e.g., 5 minutes). Same Redis cluster used for rate limiting — no new infrastructure.

```
Fetch Fleet: resolve domain
      │
      ▼
Redis: domain → IP cached?
  YES → use cached IP (< 1ms)
  NO  → query DNS provider → cache result with TTL → use IP
```

For a domain like amazon.com with thousands of crawled pages, DNS is queried once per TTL window instead of once per URL.

### 2. Multiple DNS Providers — Round Robin

Configure 3 DNS providers and round-robin between them on cache miss:
- AWS Route 53
- Google Public DNS (8.8.8.8)
- Cloudflare (1.1.1.1)

Benefits: distributes rate-limit exposure, provides redundancy if one provider is degraded. No additional cost — all three are free at this query volume. This practical solution avoids paying a single provider for higher rate limits.

---

## Scalability — Capacity Planning

**Target:** 1 billion URLs in one month (~30 days).

**Estimation (hand-wavy, to be validated with a load test):**

- Top AWS network-optimised instances: ~400 Gbps bandwidth
- Average page size: ~2MB → theoretical max ~25,000 pages/sec per machine
- Real-world utilisation ~25–30% (DNS delays, rate limiting, crawl-delay, retries, Playwright overhead)
- Effective throughput: ~6,000–8,000 pages/sec per machine

```
1B URLs / (7,000 pages/sec × 86,400 sec/day) ≈ 1.65 days on 1 machine
→ 1 machine comfortably handles 1B URLs/month with headroom
→ Run 3–5 machines for redundancy and to handle burst
```

**Parsing/Extract/Classify fleets** scale dynamically based on SQS queue depth — they just need to keep up with the Fetch Fleet throughput.

| Fleet | Scaling Metric | Target | Min Tasks | Max Tasks |
|---|---|---|---|---|
| Fetch | SQS Main Queue depth | 200 msgs/task | 5 | 500 |
| Extract | Fetch→Extract Queue depth | 500 msgs/task | 3 | 200 |
| Classify | Extract→Classify Queue depth | 100 msgs/task | 3 | 200 |
| Store | Classify→Store Queue depth | 500 msgs/task | 3 | 100 |

**Classify gets the tightest target** (100 msgs/task) — classification is the slowest step (~300ms–2s/URL). Scale-in cooldown: 5 minutes to prevent thrashing.

---

## Deep Dives

### Dynamic Content (JavaScript-rendered pages)

Many modern sites (React, Angular, Vue) render content via JavaScript — the raw HTML is an empty shell. `httpx` returns ~200 bytes of JS bundle, not the actual page content.

**Handled in Part 1:** `fetcher.py` uses a two-tier strategy:
1. `httpx` fast path — returns content for static pages
2. Playwright (headless Chromium) fallback — renders JS, waits for `networkidle`, returns fully rendered HTML

At scale (Part 2), Playwright workers are resource-heavy (~250MB RAM per browser context). The Fetch Fleet detects pages needing JS rendering (short 2xx response < 1500 chars) and routes them to a dedicated **Playwright sub-fleet** with larger instance types, keeping httpx workers lean.

### Large Pages

Some pages (PDFs, data dumps, generated content) are extremely large and not useful for text extraction.

**Mitigation:** Check `Content-Length` header in the HTTP response before downloading the body. If `Content-Length > threshold` (e.g., 10MB), skip the page — acknowledge the SQS message and log the skip. No wasted bandwidth, no bloated S3 objects.

### Continual Updates (Re-crawl Strategy)

For a system that re-crawls the web monthly (e.g., to retrain the model with fresh data):

- `last_crawled_at` field on every URL in DynamoDB tracks when it was last fetched
- URL Scheduler queries DynamoDB for URLs where `last_crawled_at < (now - 30 days)` and re-enqueues them
- No need to re-download the entire seed list — the existing URL metadata table is the authoritative frontier
- Changed content is detected via content hash comparison: if `new_hash == stored_hash`, skip the Classify Fleet (content unchanged)

### System Health Monitoring

| Signal | Tool | Alert Condition |
|---|---|---|
| Queue depth per fleet | CloudWatch Metrics | > 10,000 msgs → warn; > 100,000 → page |
| DLQ depth | CloudWatch Alarms | > 0 messages → page immediately |
| Fleet task count | CloudWatch | < min tasks → page |
| Crawl success rate | Custom metric (`CrawlSuccessRate`) | < 95% → warn |
| End-to-end latency | X-Ray traces | P99 > 45s → warn |
| Redis availability | ElastiCache Metrics | Connection errors → warn (non-critical) |
| DNS resolution rate | Custom metric | > 5% DNS failures → warn |

Monitoring tools: AWS CloudWatch + X-Ray for infrastructure, Datadog or New Relic for application-level dashboards, PagerDuty for on-call escalation.

---

## Auto-scaling

Each fleet scales independently via CloudWatch ECS auto-scaling:

- **Scale-out trigger:** SQS queue depth exceeds target msgs/task
- **Scale-in trigger:** queue depth falls below target for > 5 minutes (cooldown prevents thrashing)
- **Min tasks:** keep warm — avoid cold start latency (especially Playwright and KeyBERT model load)

---

## SLOs and SLAs

### Service Level Objectives (internal targets)

| Objective | Target | Measurement |
|---|---|---|
| Pipeline success rate | ≥ 99% of URLs complete all 4 stages without DLQ | Rolling 24h |
| End-to-end latency P50 | ≤ 8s per URL (httpx path) | Rolling 1h |
| End-to-end latency P99 | ≤ 45s per URL (Playwright path) | Rolling 1h |
| Monthly throughput | ≥ 1B URLs processed per calendar month | Monthly |
| Data freshness | URL crawled within 48h of being enqueued | Rolling 7d |
| Storage availability | DynamoDB + S3 readable 99.9% of the time | Rolling 30d |
| Deduplication accuracy | < 0.01% duplicate content stored | Monthly audit via content_hash GSI scan |

### Service Level Agreements (commitments to stakeholders)

| SLA | Commitment | Breach Consequence |
|---|---|---|
| Monthly throughput | 95% of submitted URLs crawled within the target month | Re-crawl batch at no extra cost next cycle |
| API availability (Part 1) | 99.5% uptime per calendar month | Incident report + RCA within 48h |
| Data retention | Metadata stored ≥ 365 days (DynamoDB TTL-protected) | Restore from S3 archive within 24h |
| DLQ response | All DLQ messages triaged within 4 business hours | Escalation to engineering lead |

### How SLOs are monitored

- **CloudWatch Dashboards** — queue depths, task counts, DLQ depth across all fleets
- **X-Ray Traces** — P50/P99 latency per URL, broken down per fleet stage
- **Custom CloudWatch Metric** — `CrawlSuccessRate` emitted by Store Fleet on every write
- **`/health` endpoint** — external uptime monitor (UptimeRobot / Render health checks) pings every 60s
- **Monthly audit** — content_hash GSI scan on a sample of 10K records to verify deduplication accuracy

---

## How Part 1 Code Maps to Part 2

The Part 1 services are **pure Python modules with no framework coupling**. Each becomes the core of one fleet worker:

| Part 1 Module | Part 2 Fleet | Change Required |
|---|---|---|
| `app/services/fetcher.py` | Fetch Fleet worker | None — wrap in SQS poll loop |
| `app/services/extractor.py` | Extract Fleet worker | None — wrap in SQS poll loop |
| `app/services/classifier/` | Classify Fleet worker | None — wrap in SQS poll loop |
| `app/models/schemas.py` | All fleets | None — Pydantic models reused for message validation |
| `app/main.py` | Retired | Replaced by 4 worker entry points |
| *(new)* `worker/store.py` | Store Fleet worker | New — 3 concurrent async writes to DynamoDB + S3 + Aurora |

The entry point changes from `POST /crawl` HTTP to SQS message poll. Business logic — fetch, extract, classify — is identical.

---

## Cost Estimate at 1 Billion URLs/Month

| Component | Assumption | Monthly Cost |
|---|---|---|
| ECS Fargate — Fetch | 100 tasks × 730h × c5.large | ~$7,000 |
| ECS Fargate — Extract | 30 tasks × 730h × t3.medium | ~$700 |
| ECS Fargate — Classify (KeyBERT) | 80 tasks × 730h × c5.2xlarge | ~$9,000 |
| ECS Fargate — Store | 30 tasks × 730h × t3.medium | ~$700 |
| SQS (5 queues × 1B messages) | $0.40 per 1M messages | ~$2,000 |
| S3 storage (HTML + metadata) | ~500TB at $0.023/GB + PUT costs | ~$12,000 |
| DynamoDB (1B writes + reads) | On-demand pricing | ~$3,000 |
| Aurora Serverless v2 | Batch analytics, scales to zero | ~$500 |
| ElastiCache Redis | cache.r6g.large | ~$200 |
| CloudWatch + X-Ray | Metrics, logs, traces | ~$500 |
| **Total (KeyBERT)** | | **~$35,600/month** |
| **Total (Ollama/GPU)** | Replace CPU classify with g4dn.xlarge | **~$42,000/month** |

> KeyBERT saves ~$6,400/month vs Ollama at this scale. The Strategy pattern makes this a one-line env var change — switch based on quality requirements and budget.
