# Reliability / Capacity / Resource Limits

本文件定義容量與可靠性原則。所有 Hardware Size、User Count、Concurrency、Upload Limit 與 Capacity Profile 數字在正式 Benchmark 前都是 `SIZING GUIDELINE`，不是已批准商品規格、SLA 或 Guaranteed Capacity。

正式容量數字須由實際負載、資源與驗收證據決定，未驗證的數字不作承諾。規則目前適用 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. Capacity 判斷

容量至少考慮：

```text
Registered / Active Users
Concurrent Interactive Requests
Document ingestion / OCR
Knowledge original storage growth
Product PostgreSQL growth
Retrieval Runtime data / rebuild time
Background Jobs when enabled
Connector traffic / initial scan / reconcile
Model Provider rate limits
Backup / Restore / Update workload
```

SaaS 另外看 Tenant-level Usage、Shared Dependency Saturation、Noisy-neighbor、Partition / Cluster Headroom 與單 Tenant Blast Radius。

## 2. Workload Class

產品至少區分：

```text
INTERACTIVE
BACKGROUND
MAINTENANCE
```

Interactive Q&A 不應被大量 ingestion / source sync / backup / rebuild 拖垮。

這是 Capacity / Scheduling Contract，不代表第一版必須自建完整 Queue Platform。

## 3. Background Runtime

Manual Upload 的 Evidence normalization / Runtime ingest 已形成第一個真實 Background
Work，因此 Technical BOM 啟用 background worker / Queue；後續 Connector / Backup workload
仍須各自定義 Product state 與 concurrency/retry semantics。

應能表達：

```text
max_concurrency
timeout
retry_policy
queue/backlog limit when applicable
cancellation / reconciliation when needed
```

Queue backend 可替換；持久 Job / Source Sync / Backup Product State 必須在 AI Box PostgreSQL，不能因 broker / worker runtime 清空就失去正式狀態。

**Valkey / Celery 不是固定 Reliability Contract。** 目前 PgQueuer 也只是 Technical BOM
中的可替換 Runtime implementation；替換它不改 Customer capability、Product state 或 Stable
ID。

目前 background ingestion 以 at-least-once 執行，normalizer concurrency baseline 為 `1`。
retry 若可由同一 transaction 保存的 remote document ID + Evidence mappings 證明 ingest 已
完成，必須冪等回傳既有結果；其餘 stale job recovery 必須以 RuntimeMapping status fencing
阻止舊 attempt 回寫。Queue heartbeat 本身不能被當成 exactly-once 保證。Queue full
traceback/log 只允許 bounded safe code，並須監看 backlog、stale picked jobs、held failures 與
log retention/growth。

## 4. Customer-facing Health

Customer / Admin View 使用 capability semantics：

```text
Application
Identity
Knowledge Runtime
Model Provider
Manual Upload Storage
Knowledge Source / Connector
LINE（僅於該加購已採購並啟用時）
Backup
Database / Storage
```

Operator View 才展開底層 component：

```text
Dify API / worker / Redis / plugin daemon
parser worker
AI Box queue backend when enabled
vector backend
host process / disk / network
```

不能因某個內部 component 被替換，就要求 Customer Health Contract 改名。

## 5. Knowledge Capacity

Product-level 主要追蹤：

```text
document_count
active_document_version_count
original_storage_bytes
database_size
conversation/message growth
citation growth
source object count
daily / monthly growth
```

Operator / Runtime telemetry 可追蹤：

```text
runtime segment count
runtime vector / index size
runtime DB / storage size
rebuild duration
retrieval latency
```

**chunk_count / vector_count 是 Runtime capacity metric，不是 AI Box Product Domain metric。**

Derived Runtime 仍需納入容量與重建時間規劃，但不因此變成 Product SOT。

## 6. Storage Watermark

初始營運參考：

```text
< 70%   NORMAL
70-80%  NOTICE
80-90%  WARNING
> 90%   CRITICAL
```

正式 threshold 依實際 Storage / Filesystem / cloud backend Benchmark 調整，不能當固定 SLA。

SaaS 除 partition / cluster watermark 外，還需 Tenant Growth / Quota / shared capacity guardrail。

## 7. Retrieval Runtime Capacity

至少觀察：

```text
retrieval requests
p50 / p95 latency
error / timeout rate
metadata filter latency
candidate / top-k behavior
runtime storage growth
index rebuild time
```

Runtime 升級或 vector backend change 要同時看 ACL regression 與容量，不只看 relevance。

Exact SKU /繁中/表格 recall 是品質指標；latency / CPU / RAM / disk / rebuild duration 是容量指標，兩者分開。

## 8. Parser / Evidence Normalizer Capacity

至少觀察：

```text
files processed
file type / size
processing duration
OCR usage rate
failure rate
CPU / memory peak
worker backlog when async enabled
model preflight / cold-start duration
normalizer concurrency / timeout / memory-limit termination
```

固定版 Docling PDF baseline 需要 local layout model，但必須隔離在 Evidence
Normalizer capability，不進 Gateway 常駐 process。Reference baseline 先以
`normalizer concurrency = 1` 驗證，再依 Linux Customer Artifact 與實際硬體的
CPU / RAM / latency Benchmark 調整；不能把 macOS probe 當 Customer SLA。

額外 VLM、formula、picture description 或更重 model 的 enhanced profile 只有在品質
收益大於資源成本時才 promotion；不預設所有 Dedicated Host 啟用所有 enhancement。

## 9. External Model Capacity

至少分開觀察：

```text
requests_per_minute
tokens_per_minute
429_count
latency
timeout_count
provider_error_rate
```

Provider Rate Limit 不應被誤判為 AI Box Hardware Failure。

Shared Provider / Router 場景需要 Tenant attribution / abuse protection；BYOK 仍要保護 AI Box shared gateway / runtime 不被單 Tenant 打滿。

## 10. Connector Protection

Connector 可設定：

```text
max_concurrency
requests_per_second
timeout
retry_policy
circuit_breaker when useful
scan / reconcile batch size
```

Google Drive / NAS initial scan 不得壓垮 Interactive Q&A。

Source unavailable / auth failure 是 Connector Health 問題，不得觸發大量 Confirmed Delete。

## 11. Dify / Runtime Logs

Workflow Run / Node Trace / retrieval debug log 屬短期 Runtime Data。需要管理 retention / cleanup，避免 Debug Runtime 無限制增長成另一個敏感 Data Store。

Product Conversation / Message / Citation 使用正式 Product Retention，不依賴 Dify log retention。

## 12. Capacity 與 Entitlement 分離

Commercial Entitlement 與實際 Capacity Safety 是不同概念。User Entitlement 不等於 Concurrent Capacity Guarantee；Runtime 有餘裕也不能繞過 Entitlement。

SaaS Quota 可以同時受 Capacity Safety 與 Commercial Policy 影響，但原因 / event 必須可區分。

## 13. Benchmark Requirement

正式商品化 Capacity Matrix 前建立可重跑 Benchmark，至少涵蓋：

- Concurrent Knowledge Query。
- Manual Upload / Evidence Normalization / Runtime ingest。
- PDF / OCR representative workload。
- Google Drive Initial / Incremental Sync。
- NAS / SMB Scan / Reconcile。
- Mixed Interactive + Background Workload。
- Backup / Restore Test。
- Runtime rebuild / generation replacement representative duration。

每次保存：

```text
Release Version
Hardware / VPS / SaaS profile
CPU / RAM / Storage
Runtime / Parser versions
Dataset / document scale
Concurrency
Latency / error rate
background wait when applicable
resource usage
rebuild duration
```

## 14. SaaS Benchmark

SaaS Delivery 另測：

- 多 Tenant 同時 Interactive Query。
- Heavy Tenant + 多 Normal Tenant。
- 大型 ingestion / sync 對其他 Tenant latency 的影響。
- Worker fairness when shared worker exists。
- Shared DB / Storage / Retrieval saturation。
- Tenant rate limit 生效後其他 Tenant 保持可用。
- Partition / dependency degradation blast radius。

## 15. Historical Size Profiles

過去 SMALL / STANDARD / LARGE、固定 CPU/RAM/SSD 數字只作測試起點，不是 Commercial SKU / SLA。

## 16. Model Execution Profile

目前 Enterprise Knowledge 以 External BYOK Model 為主要方向；Local Model / GPU 不阻塞 Core / Paid Pilot。未來 SaaS 可依 Packaging 提供 Platform-managed Provider 或 BYOK，但仍保持 Tenant Cost / Rate / Permission Boundary。

## 17. SaaS Delivery Gate

SaaS Ready 前至少要有：

```text
Tenant-scoped rate limit
Tenant-scoped background guardrail when shared
Noisy-neighbor protection
Shared dependency capacity metrics
Storage / DB growth attribution
partition / cluster headroom
failure blast-radius evidence
repeatable multi-tenant benchmark
```

Billing 尚未完成也不能省略 Capacity Safety。

## 18. 正式摘要

- Capacity 以 Product Capability + Runtime workload 看，不以固定員工數單獨判斷。
- Queue backend / vector backend 是可替換 Runtime，不是 Product Contract。
- Customer Health 用 capability semantics；component detail 留 Operator View。
- chunk/vector/index size 是 Runtime telemetry，不是 Product schema requirement。
- Dedicated / SaaS 正式 capacity 數字都必須經可重跑 Benchmark。
