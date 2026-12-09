# Enterprise Knowledge Own vs Integrate

本文件定義 AI Box Enterprise Knowledge 哪些能力由 AI Box 自己掌握 Product Contract，哪些能力優先整合成熟、可替換的外部元件。

正式交付模式為：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

兩種目前模式共用 Product Contract；外部元件採 Dedicated / Managed Topology 時依 Delivery Mode 做 Security、License、Data Boundary 與 Recovery Review。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

核心原則：

> **盡量不開發 Commodity Infrastructure，只開發客戶願意付錢、且需要由 AI Box 長期掌握的那一層。**

## 1. AI Box 必須 Own

Enterprise Knowledge Core 至少掌握：

- Tenant / Deployment / Instance Stable Identity。
- User / Tenant Membership / Role / Department / Identity Link。
- Tenant-bound Relational Integrity。
- Knowledge Base / Source / Document / Document Version。
- Source Object Mapping / Sync State / Freshness / Health。
- AI Box-owned Uploaded Original File metadata / lifecycle。
- Knowledge ACL / PermissionScope / ACL-before-retrieval。
- Runtime Mapping / Runtime Generation / Product Readiness。
- Evidence locator mapping / Citation Integrity Contract。
- Conversation / Message / Historical Citation / Answer Status。
- Event / Alert / Audit Contract。
- Web / Admin 正式客戶體驗。
- Backup / Restore、Update、Health / Alert 的 Product Policy、State、Evidence 與 Acceptance。
- SecretStore / Credential Reference / Runtime Secret Rebind Boundary。

成熟 Library / Runtime 可以負責執行，但正式 Stable ID、安全決策與客戶可見語意由 AI Box 控制。

## 2. 優先 Integrate 的 Commodity Capability

| 能力 | 預設策略 |
|---|---|
| PDF / DOCX / PPTX / XLSX Parsing | Mature parser；目前優先 Docling |
| OCR | Mature selective OCR；目前可用 RapidOCR profile |
| Chunking | Mature chunker / parser capability；AI Box 不自研 chunk algorithm |
| Embedding | Retrieval Runtime / approved provider |
| Keyword / Vector / Hybrid Retrieval | Approved Retrieval Runtime |
| Reranker | Runtime / provider，只有 Evaluation 有收益才啟用 |
| AI Workflow / Model Orchestration | Dify / approved replaceable runtime |
| Authentication Runtime | Keycloak / approved OIDC runtime |
| Google Drive Protocol | Google 官方 API / SDK |
| SMB / CIFS Protocol | mature SMB transport / client |
| LINE Messaging | LINE 官方 Messaging API |
| Reverse Proxy / TLS | Caddy 或同類成熟元件 |
| Background Queue / Scheduler | 有真實 async job 後再做 Recon 選型 |
| Backup Execution | restic；必要時 rclone transport |
| Metrics Collection | Prometheus 或同類成熟 collector |
| Operator Dashboard | Optional Grafana or equivalent |
| Model Router | Optional external capability；AI Box 不自建複雜 router |

整合第三方元件前仍需 Version-specific License / Distribution / Hosting / Security Review。

## 3. Secure Retrieval：AI Box Own Permission，Runtime Own Search

正式路徑：

```text
LINE / Web
→ AI Box Gateway
→ Identity / Tenant Membership
→ Knowledge ACL / PermissionScope
→ active DocumentVersions
→ READY RuntimeMappings
→ approved metadata-filtered Retrieval Runtime
→ AI Box ContextBuilder
→ authorized Evidence only
→ Answer Workflow / Model Runtime
→ AI Box Citation Integrity / Answer Status
```

AI Box 不再把以下能力作為 v1 自研責任：

```text
custom PostgreSQL FTS retrieval service
custom pgvector retrieval service
custom RRF merge
custom chunk/index domain
custom embedding store
custom vector record management
```

如果未來 Evaluation / Security / Product Requirement 證明現有 Runtime 無法滿足 Contract，再按 Build / Adopt / Extend 重新決策。

## 4. Dify Boundary

Dify 目前可同時承擔：

```text
Dataset / Segment Runtime
Embedding / Search / Retrieval
Hybrid / Rerank capability when configured
Answer Workflow / Model Runtime
```

但 Dify 不 Own：

```text
Tenant / Membership / Role
AI Box ACL
Stable Document Identity
Product Readiness
Conversation SOT
Historical Citation
Security / Audit SOT
Secret SOT
```

AI Box User 不取得 Dify API token。PermissionScope 先在 AI Box 計算，再用 runtime mapping metadata filter 約束 Retrieval。

Dify Frontend 不作 AI Box Customer UI；AI Box-managed runtime document 不允許人工在 Dify Console Reprocess 成為新的正式版本來源。

## 5. Evidence Normalization Boundary

Citation 要求 PDF Page、PPTX Slide、XLSX Sheet / Row 等定位資訊，因此 AI Box 需要 Own **Evidence Contract**，但不 Own parser engine。

```text
Original / External Source
→ Mature Parser / Chunker
→ EvidenceChunk(text, locator, content_hash)
→ Retrieval Runtime Segment
→ runtime segment ↔ locator mapping
```

AI Box 不長期保存第二套 chunk text / embedding / vector SOT。

## 6. Google Drive Boundary

Google Drive 使用官方 API / SDK，不自行重做 OAuth / HTTP protocol。

AI Box Own：

```text
source_id
selected Drive / Folder Scope
stable Google object mapping
change cursor / sync state
Document / Source Version
rename / move / modify / confirmed delete
ACL mapping
health / freshness
credential / reauthorization state
```

Dify / Marketplace Google Drive plugin 可以作內容存取或 Reference，但只有在其增量、錯誤、ACL、delete/reconcile semantics 通過 Product Contract 時才能接管對應責任；目前不得把它當正式 Source Sync SOT。

## 7. NAS / SMB Boundary

AI Box 不實作 SMB protocol stack。Transport 可使用成熟 SMB client / rclone SMB backend / OS capability。

AI Box Own：

```text
Source / Share / Folder Scope
Credential Reference
Object Mapping
scan / reconcile state
confirmed delete
ACL mapping
health / freshness
last known good state
```

SMB path 本身不是永久 `document_id`。若底層 protocol 無穩定 file ID，產品不得假裝 rename/move 一定能跨所有 NAS 保留同一 source object identity；實際能力由 Connector Certification 測試與文件說明。

## 8. Background Work Boundary

沒有真實 AI Box async product job 前，不部署 AI Box Broker / Worker 只為未來可能需求。

Manual Upload 的 Evidence normalization / Runtime ingest 已形成第一個真實 Background Work，
Queue Recon 已完成並由 Technical BOM 固定目前 implementation。Connector Sync、Backup
Orchestration 等新 workload 仍須各自做 Product-state / scheduling semantics review。AI Box Own
持久 Product State；Task ID / Queue Key 只是 Runtime Mapping。

Dify 自己的 Redis / Celery 屬 Dify internal runtime，不因此成為 AI Box Queue Contract。

## 9. Conversation / Answer Boundary

AI Box Own Conversation / Message；Dify Workflow 只執行 stateless Answer Job。

模型可輸出：

```text
answer_text
used_evidence_ids[]
insufficient_evidence
```

AI Box 依 request-local Evidence mapping 產生真正 Citation，並 deterministic 決定 Answer Status。

不為 v1 自建 LLM Judge、Groundedness Service、Confidence Engine 或另一套 answer record domain。

## 10. Backup Boundary

AI Box 決定：

```text
Backup Scope
Policy / Retention
Credential Reference
Product Status
Restore Test
Recovery Evidence
Failure / Alert
Runtime Rebuild Contract
```

restic / rclone 等成熟工具負責 execution / transport。

Authoritative Scope 優先：AI Box PostgreSQL、Identity security state、AI Box-owned Originals、Secret recovery/rebind、Release Manifest。Dify DB / Vector / Runtime storage 可作 Accelerator Backup，但產品必須能重建。

## 11. Monitoring Boundary

成熟工具收 Metrics；AI Box Own Customer-facing capability health：

```text
Application
Identity
Knowledge Runtime
Model Provider
Manual Upload Storage
Connector
LINE
Backup
Database / Storage
```

底層 component health 只進 Operator View。

## 12. Replaceability / License Gate

採用任何外部元件前至少確認：

1. License / Commercial Use / Distribution / Hosting / Multi-tenant Mode。
2. Target Delivery Mode 是否安全可支持。
3. Credential / Secret 是否保持 AI Box / Tenant Boundary。
4. 是否有 Stable API / Adapter Boundary。
5. 是否有 Backup / Rebuild / Replacement Path。
6. Runtime 替換是否迫使重建 AI Box Stable Product State。
7. Provider-specific ID / SDK Type 是否隔離。
8. Shared Runtime 是否通過 Tenant Isolation / Blast Radius / Capacity Review。
9. 專案 Maintenance / Security Patch 狀態是否可接受。

Dedicated Review 結論不自動等於 Shared SaaS Approval。

## 13. Build / Adopt / Extend

較大的新能力先做 GitHub / OSS Recon，再依：

| 可復用程度 | 預設決策 |
|---|---|
| `>=80%` | Adopt |
| `50–80%` | API / Plugin / Adapter Extend |
| `30–50%` | 優先抽取成熟核心能力 |
| `<30%` | 才考慮 Build |

Fork 預設最後手段。

## 14. v1 Custom Code 優先順序

```text
Gateway / Product API
Tenant / Deployment / Instance Identity
Identity / Membership / ACL
Tenant-safe Relational Model
Knowledge Base / Source / Document / Version
Source Mapping / Sync State
PermissionScope
Runtime Mapping / Evidence Mapping
ContextBuilder
Conversation / Message / Citation / Answer Status
LINE Identity Mapping
Google Drive Product Adapter
NAS Source Product Adapter
Admin UI
Event / Audit / Alert
Backup / Health Product Contract
```

不優先投入自製 Parser、OCR、Chunker、Embedding Store、Vector DB、Retrieval Engine、Workflow Engine、OAuth Protocol、SMB Protocol、Queue Broker、Monitoring Stack、Backup Engine 或複雜 Model Router。

## 15. 正式摘要

1. AI Box Own Product Contract / Stable State / Permission / Evidence / Conversation。
2. Dify 是可替換 Retrieval + Workflow Runtime，不作 Product SOT / Authorization Authority。
3. EvidenceNormalizer Own locator contract，不 Own parser engine。
4. Queue / Worker 在有真實 async product job 後才加入。
5. Google Drive / NAS Own Mapping / ACL / Sync / Health，Protocol 優先復用成熟能力。
6. Backup / Monitoring execution 優先整合成熟工具。
7. Third-party Runtime 必須通過 Version-specific、Delivery-mode-specific Review。
