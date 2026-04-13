# Database Schema

This document covers all data schemas used in the pipeline — from the MySQL input source through the three-tier output storage (DynamoDB, S3, Aurora), including the domain metadata table used for robots.txt enforcement and per-domain rate limiting.

---

## Domain Metadata Table (DynamoDB)

Stores per-domain robots.txt rules and crawl state. Consulted by the Fetch Fleet **before every request** to enforce politeness rules.

```
Table name: domain_metadata

Partition key: domain (String)   — e.g. "amazon.com"

Attributes:
  robots_user_agent   String           — which bots these rules apply to (* = all)
  robots_disallow     List<String>     — paths disallowed by robots.txt (e.g. ["/private", "/admin"])
  robots_crawl_delay  Number           — seconds to wait between requests (0 = no restriction)
  robots_fetched_at   String (ISO8601) — when robots.txt was last fetched (TTL for refresh)
  last_crawled_at     String (ISO8601) — last time ANY URL on this domain was successfully fetched
  is_blocked          Boolean          — true if domain returned 403/robots disallow for all paths
```

**How it's used by the Fetch Fleet:**

```
1. Extract domain from URL
2. Check domain_metadata — does record exist?
   NO  → fetch robots.txt → write domain_metadata record → proceed
   YES → check robots_fetched_at TTL (refresh if > 24h old)
3. Check robots_disallow — is this URL path blocked?
   YES → ack SQS message (skip URL), done
   NO  → continue
4. Check robots_crawl_delay + last_crawled_at
   If (now - last_crawled_at) < crawl_delay → re-queue with SQS visibility timeout = remaining delay
   Else → proceed to fetch
5. After successful fetch → update last_crawled_at
```

**Why DynamoDB and not Redis?**
- Domain metadata must be durable — if Redis restarts, re-fetching robots.txt for every domain on cold start would hammer target servers
- Domain count is bounded (~hundreds of millions) — DynamoDB handles this easily
- Redis is still used for the **rate limiter** (sliding window, 1 req/sec per domain) — a separate, fast, non-durable check

---

## Input — MySQL (URL Source)

The OA specifies that billions of URLs arrive via a text file **and/or** a MySQL table partitioned by year-month. Below is the input schema for the MySQL case.

```sql
CREATE TABLE crawl_urls (
    id            BIGINT       NOT NULL AUTO_INCREMENT,
    url           VARCHAR(2048) NOT NULL,
    domain        VARCHAR(255)  NOT NULL,          -- extracted from URL for partitioning + dedup
    year_month    CHAR(7)       NOT NULL,           -- e.g. "2025-07" — used for partition pruning
    status        ENUM('PENDING', 'QUEUED', 'DONE', 'FAILED') NOT NULL DEFAULT 'PENDING',
    priority      TINYINT       NOT NULL DEFAULT 5, -- 1 (high) to 10 (low) — controls SQS batch order
    submitted_at  DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    queued_at     DATETIME      NULL,               -- set when pushed to SQS Main Queue
    completed_at  DATETIME      NULL,               -- set by Store Fleet on successful write
    error_message VARCHAR(512)  NULL,               -- populated on failure for triage

    PRIMARY KEY (id),
    UNIQUE KEY uq_url_month (url(512), year_month), -- prevent duplicate submissions per month
    INDEX idx_status_month (status, year_month),    -- fast scan for PENDING rows per batch
    INDEX idx_domain (domain)                       -- used for per-domain rate limiting queries
)
-- Partition by year_month so each monthly batch can be scanned/dropped independently
PARTITION BY LIST COLUMNS (year_month) (
    PARTITION p_2025_07 VALUES IN ('2025-07'),
    PARTITION p_2025_08 VALUES IN ('2025-08'),
    PARTITION p_2025_09 VALUES IN ('2025-09')
    -- add new partition at the start of each month
);
```

### How the pipeline reads from MySQL

A lightweight **Enqueue Job** (runs once at batch start, not a fleet) scans `status = 'PENDING'` rows for the target `year_month`, pushes each URL to SQS Main Queue in batches of 10 (SQS batch send limit), and marks rows as `QUEUED`. The Store Fleet marks them `DONE` on successful completion.

```
MySQL (PENDING rows)
       │
  [Enqueue Job]  ← runs at batch start, not a continuous fleet
       │
  SQS Main Queue
       │
  [Fetch Fleet] → ... → [Store Fleet] → marks MySQL row DONE
```

---

## Output — DynamoDB (Real-time Metadata Lookup)

**Access pattern:** `GET /metadata?url=<url>` → O(1) point lookup by URL.

```
Table name: url_metadata

Partition key:  url (String)          — full URL is the primary key
Sort key:       crawled_at (String)   — ISO 8601, allows range queries per URL

Attributes:
  canonical_url    String
  title            String
  description      String
  og_title         String
  og_description   String
  og_image         String
  meta_keywords    List<String>
  topics           List<Map>          — [{"topic": "...", "score": 0.91}]
  word_count       Number
  classifier_used  String
  s3_html_path     String             — pointer to raw HTML in S3
  content_hash     String             — SHA-256 of raw HTML body, used for content deduplication
  depth            Number             — hops from seed URL (0 = seed); used to prevent crawler traps
  status           String             — QUEUED | FETCHED | PARSED | FAILED
  ttl              Number (epoch)     — DynamoDB TTL: auto-delete after 365 days

GSI (Global Secondary Index):
  content_hash-index  — partition key: content_hash
                        used by Fetch Fleet to detect duplicate content before enqueuing to Parse Queue
                        if hash already exists → skip Parse Queue (content already classified)
```

**Why DynamoDB?**
- Serverless, no provisioning — scales automatically with URL volume
- Single-digit millisecond reads for the real-time API
- TTL handles data expiry automatically — no manual cleanup job needed

---

## Output — S3 (Raw HTML Archive + Metadata JSON)

**Access pattern:** Archive storage + Athena batch analytics.

```
Bucket layout:

s3://crawler-data/
├── raw-html/
│   └── {year_month}/
│       └── {domain}/
│           └── {url_hash}.html.gz       ← raw HTML, gzipped (~5–15KB average)
│
└── metadata/
    └── {year_month}/
        └── {domain}/
            └── {url_hash}.json          ← full CrawlResponse JSON

Example paths:
  s3://crawler-data/raw-html/2025-07/amazon.com/a3f9b12c.html.gz
  s3://crawler-data/metadata/2025-07/amazon.com/a3f9b12c.json
```

**Metadata JSON schema** (mirrors `CrawlResponse` Pydantic model):
```json
{
  "url": "https://www.amazon.com/...",
  "canonical_url": "https://www.amazon.com/...",
  "title": "Cuisinart CPT-122 Compact 2-Slice Toaster",
  "description": "...",
  "og_title": null,
  "og_description": null,
  "og_image": null,
  "meta_keywords": ["toaster", "kitchen"],
  "topics": [
    {"topic": "compact toaster", "score": 0.9134},
    {"topic": "kitchen appliance", "score": 0.8721}
  ],
  "word_count": 1842,
  "crawled_at": "2025-07-15T10:23:45Z",
  "classifier_used": "keybert",
  "s3_html_path": "s3://crawler-data/raw-html/2025-07/amazon.com/a3f9b12c.html.gz"
}
```

**Why S3?**
- Cheapest storage: ~$0.023/GB/month — raw HTML archive is cost-effective at petabyte scale
- Athena can query metadata JSON files directly (no ETL needed for ad-hoc analytics)
- Glue crawler can auto-discover schema from JSON files and create Athena tables

---

## Output — Aurora Serverless v2 (SQL Analytics)

**Access pattern:** Batch analytics — `GROUP BY domain`, joins across months, topic trend reports.

```sql
CREATE TABLE crawl_results (
    id              BIGINT        NOT NULL AUTO_INCREMENT,
    url             VARCHAR(2048) NOT NULL,
    canonical_url   VARCHAR(2048),
    domain          VARCHAR(255)  NOT NULL,
    year_month      CHAR(7)       NOT NULL,
    title           TEXT,
    description     TEXT,
    word_count      INT,
    classifier_used VARCHAR(50),
    s3_metadata_path VARCHAR(512),          -- pointer to full JSON in S3
    crawled_at      DATETIME      NOT NULL,

    PRIMARY KEY (id),
    INDEX idx_domain_month (domain, year_month),
    INDEX idx_crawled_at (crawled_at)
)
PARTITION BY LIST COLUMNS (year_month) (
    PARTITION p_2025_07 VALUES IN ('2025-07'),
    PARTITION p_2025_08 VALUES IN ('2025-08')
);

-- Topics stored in a separate normalized table (one row per topic per URL)
CREATE TABLE crawl_topics (
    crawl_id   BIGINT       NOT NULL,
    topic      VARCHAR(255) NOT NULL,
    score      DECIMAL(5,4) NOT NULL,
    INDEX idx_topic (topic),
    INDEX idx_crawl_id (crawl_id),
    FOREIGN KEY (crawl_id) REFERENCES crawl_results(id)
);
```

**Example analytics queries:**
```sql
-- Top 10 topics across all Amazon pages this month
SELECT ct.topic, COUNT(*) as frequency, AVG(ct.score) as avg_score
FROM crawl_results cr
JOIN crawl_topics ct ON cr.id = ct.crawl_id
WHERE cr.domain = 'amazon.com' AND cr.year_month = '2025-07'
GROUP BY ct.topic
ORDER BY frequency DESC
LIMIT 10;

-- How many pages crawled per domain this month
SELECT domain, COUNT(*) as pages_crawled
FROM crawl_results
WHERE year_month = '2025-07'
GROUP BY domain
ORDER BY pages_crawled DESC;
```

**Why Aurora Serverless v2?**
- Scales to zero between batch runs — analytics are not continuous, saving ~70% vs always-on RDS
- Full SQL support for complex joins between `crawl_results` and `crawl_topics`
- DynamoDB cannot do GROUP BY or multi-table joins — Aurora fills that gap

---

## Schema Summary

| Store | Key | Best For | Retention |
|---|---|---|---|
| MySQL (input) | url + year_month | Batch job queue, status tracking | Until batch complete |
| DynamoDB (output) | url | Real-time API lookups | 365 days (auto TTL) |
| S3 (output) | year_month/domain/hash | Raw archive, Athena analytics | Indefinite |
| Aurora (output) | domain + year_month | SQL GROUP BY, trend reports | Rolling 12 months |
