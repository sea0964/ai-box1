# 系統架構

本文件定義 AI Box 正式架構與 Product / Runtime 邊界。Release Scope 與時序以 `docs/SPECIFICATION_AUTHORITY.md`、`docs/CURRENT_SCOPE.md`、目前 Release Gate 與 `docs/ROADMAP.md` 為準。

## 1. 正式交付模式

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

兩種目前模式共用 Application / Schema / Stable Identity / Identity / Permission / Knowledge / Conversation / Citation / Audit / Secret Contract。差異留在 Deployment、Infrastructure Ownership、Network / Storage、Backup / Operations Profile。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

目前 Dedicated Delivery 以 containerized runtime 為主；Future SaaS 只有在新的 Specification Review 通過後才可建立對應 Infrastructure-as-Code / shared topology。

## 2. 正式產品順序

```text
Hero Demo
→ Enterprise Knowledge Core v1
→ first Paid Pilot with required certified source
→ Connector Certification
→ Standard Enterprise Knowledge Bundle
→ Cloud Private / On-site repeatable delivery
→ ERP / CRM / Database Integration
→ Business Modules
→ fuller Governance / Operations
```

Connector 順序可依首批付費客戶調整，不改 Core Product Contract。

## 3. High-level Product Architecture

```text
Channels
├─ AI Box Web
└─ LINE
      ↓
AI Box Gateway / Product Services
├─ Tenant / Deployment / Instance Context
├─ Identity / Membership / Role / ACL
├─ Knowledge Domain
├─ PermissionScope
├─ ContextBuilder
├─ Conversation / Message / Citation
├─ Event / Audit / Alert
├─ Connector Product State
├─ Backup / Update / Health Product State
└─ SecretStore
      ↓
Replaceable Runtime Capabilities
├─ Authentication Runtime
├─ Evidence Normalizer / Parser
├─ Retrieval / Search Runtime
├─ Answer Workflow / Model Runtime
├─ Connector transport / official SDK
├─ Background Worker / Queue when needed
├─ Backup Engine
└─ Metrics Collector
```

AI Box Own Product Contract；Runtime Capability 可以替換。

## 4. Source of Truth / Stable Identity

AI Box PostgreSQL 掌握：

```text
Tenant / Deployment / Instance
User / Membership / Role / Identity Link
Knowledge Base / Source / Document / Version
ACL / Source Object Mapping
Runtime Binding / Runtime Mapping / Product Readiness
Conversation / Message / Historical Citation
Event / Audit / Alert
Connector / Backup / Update / Health metadata
```

SecretStore 掌握 Credential / Secret Authority；AI Box-owned Uploaded Original FileStore 掌握 Manual Upload 原檔。

第三方 Runtime 的 Workspace / Dataset / Document / Segment / Task / Vector / App / WorkflowRun ID 只作 Mapping。

## 5. Knowledge Ingestion Architecture

正式路徑：

```text
Manual Upload / External Source
→ AI Box Document + DocumentVersion
→ Original / Source mapping
→ EvidenceNormalizer
→ EvidenceChunk(text + locator)
→ ACTIVE Runtime Binding + backend SecretStore credential
→ Retrieval Runtime ingest
→ runtime segment IDs
→ Evidence Mapping
→ retrieval / citation validation
→ Product READY
→ promote active_document_version_id
```

Hero / Core 必做格式：

```text
PDF
DOCX
XLSX
PPTX
```

### EvidenceNormalizer Contract

AI Box 不自研 Office / PDF parser engine 或 chunk algorithm。成熟 parser / chunker 產生：

```text
EvidenceChunk
- text
- locator
- content_hash
```

locator 可包含：

```text
PDF   page / bbox
PPTX  slide
XLSX  sheet / row / column range
DOCX  heading / section / optional page
```

AI Box 保存 runtime segment → locator mapping，不保存第二套 chunk text / embedding / vector SOT。

### Active Version

`Document.active_document_version_id` 是 Product Last Known Good pointer。新 Version 建置失敗時舊 Active Version 繼續服務；不另建立平行 `active_index_version` Product Domain。

## 6. Secure Retrieval Architecture

```text
Question
→ Tenant / User / Membership
→ PermissionScope
→ allowed active DocumentVersions
→ READY RuntimeMappings
→ Retrieval Runtime metadata filter
→ ranked authorized segments only
→ ContextBuilder
→ request-local Evidence labels E1/E2/...
→ Answer Workflow / Model Runtime
→ structured response
→ Response Contract Validation
→ Citation Integrity
→ Answer Status
→ Assistant Message + Message Citations
```

硬規則：

- 無權 Document / Segment 在 Retrieval Candidate 前排除。
- Runtime / Dify / LLM 不具有 Authorization Authority。
- Workflow 不重新做 Knowledge Retrieval；它只接收已授權 Evidence。
- LLM 不輸出真正 Citation locator，只能引用本次 Evidence label。
- Historical Citation 映射到 AI Box stable Document / Version / Source / locator snapshot。

## 7. Retrieval Runtime Boundary

目前可使用 Dify Dataset / Retrieval Service 作 replaceable retrieval runtime，但不得成為 Knowledge / ACL / Conversation SOT。

AI Box PermissionScope 先取得目前允許的 `runtime_mapping_id`，再以 metadata filter 限制 Dify retrieval candidate。至少要有：

```text
aibox_runtime_mapping_id
```

作為安全 filtering key。

任何 Dify upgrade / retrieval configuration / metadata mapping 變更都要重跑：

```text
authorized positive test
unauthorized negative test
cross-tenant negative test
empty-scope returns empty
citation mapping test
```

Keyword / Vector / Hybrid / Rerank 實作由 Retrieval Runtime 負責；AI Box 不自行維護平行 FTS + pgvector + RRF pipeline，除非未來 Benchmark / Security Requirement 證明 Runtime 無法滿足 Product Contract。

## 8. Answer Workflow Architecture

AI Box Own Conversation；Dify / Approved Workflow Runtime 只執行 stateless Answer Job。

最小 Answer Workflow：

```text
Start
→ LLM with structured output
→ End
```

正式 input：

```text
question
evidence_context
conversation_context optional
```

正式 structured output：

```text
answer_text
used_evidence_ids[]
insufficient_evidence
```

Response Contract只接受bounded non-empty answer、unique non-empty request-local `E#`與strict boolean；
extra field、unknown / duplicate / malformed label、模型自報status或locator一律fail closed。

Dify 1.17正式answer path使用獨立App Service API token與exact published Workflow version：

```text
Tenant-scoped ACTIVE answer_runtime_binding
→ same-Tenant SecretStore App token
→ POST /v1/workflows/{runtime_workflow_id}/run (blocking)
→ data.outputs
→ Product Response Contract
```

App token與Knowledge Dataset token為不同scope，不得共用credential。DSL import、publish、Model
Credential與App token issuance只在受控Bootstrap / Operator boundary處理，不進一般Query path。
傳給Dify的`user`使用不含Tenant / User / Membership / Conversation等Product identity的opaque
backend runtime subject，不能作Authorization。

不得把 Tool / Agent / HTTP / Knowledge Retrieval Node 放進 Enterprise Knowledge v1 Answer Workflow，除非正式 Release 明確需要。這同時降低文件 Prompt Injection 的 Side-effect 風險。

## 9. Answer Decision / Citation Integrity

Answer Status 正式值：

```text
ANSWERED
PARTIAL
UNVERIFIED
NO_SOURCE
TOOL_FAILED
DENIED
UNANSWERED
```

狀態由 AI Box deterministic logic 決定。例如：

```text
Permission denied           → DENIED
Authorized retrieval empty  → NO_SOURCE
Runtime/model failure       → TOOL_FAILED
Invalid output / evidence id→ UNVERIFIED
Post-model mapping stale     → UNVERIFIED
Post-model permission revoke→ DENIED
Valid evidence + insufficient=true → PARTIAL
Valid evidence + sufficient → ANSWERED
```

Citation Integrity 驗證：Evidence label 是否屬本次authorized context、Runtime Mapping是否有效、
DocumentVersion / ACL / lifecycle / source state是否仍有效。Model call不跨Product DB transaction；回傳後
以新snapshot重新核對current PermissionScope與selected mapping / segment / locator / content hash。
v1不要求額外建立LLM Judge / self-confidence service。

## 10. Conversation / Audit Architecture

Product Conversation：

```text
Conversation
├─ User Message
└─ Assistant Message
    ├─ answer_status
    └─ message_citations[]
```

Dify WorkflowRun / node log 是短期 Debug Runtime Data，可清理或隨 Runtime 重建；AI Box Conversation / Message / Citation 依 Product Retention 保存。

第一個public Query orchestration使用三段式transaction boundary：

```text
Product DB PermissionScope preflight只判斷初始NOT_FOUND
→ short transaction: lock/create owner Conversation + USER + UNANSWERED ASSISTANT placeholder
→ no Product DB transaction: Secure Retrieval / Answer Workflow external I/O
→ short transaction: exact placeholder finalize + Historical Citations + optional denied Event
```

這不是新的Async Job系統；`UNANSWERED`只是同步request的durable incomplete state。History讀取一律從
Product Message / Citation snapshot，不從Dify run log或Runtime segment回補。

Detailed Retrieval Candidate / Evidence 原文預設不作長期 Business Table，避免形成額外敏感資料副本。

## 11. Identity

```text
External Identity / Channel
→ Identity Link
→ AI Box user_id
→ Tenant Membership
→ Department / Role / Permission / ACL
```

Authentication Runtime 負責登入協議；AI Box PostgreSQL 作 User / Membership / Authorization SOT。LINE 使用安全 Account Linking。

Sprint 3採LINE Messaging API official Account Link：`line_channel_bindings`只保存Tenant-safe Provider /
Channel / destination與SecretStore refs，`line_account_link_sessions`保存Membership、short-lived
`nonce_digest` / Web handoff `handoff_digest`、non-secret `redirect_committed_at`與one-time lifecycle。
official link token / raw nonce不持久化；exact raw webhook body先做
HMAC verification，成功事件才可建立既有`identity_links` mapping。LINE User ID不作Tenant或權限輸入。

Product service分成三個短transaction：authenticated Web `start`重新驗證active context並只保存bounded
SHA-256 nonce/handoff digest；`mark_redirect_committed`原子消耗redirect authorization；adapter-owned verified
`complete`以統一鎖序做expiry/replay/context/subject檢查，atomically建立或idempotently reuse既有Identity
Link、terminal session與bounded Event。三者固定advisory→Tenant→User→Membership→Binding→Session鎖序，
避免start / redirect / complete互反deadlock。HTTP raw-body HMAC、
在Product service slice中，HTTP raw-body HMAC、official payload parsing、link-token issuance與public route
仍被隔離；本節下方的current inbound adapter只接前兩項與public webhook，link-token issuance仍延後。

Inbound LINE Adapter使用per-binding route：

```text
POST /api/v1/integrations/line/{binding_id}/webhook
→ Product DB resolve ACTIVE binding / Tenant / channel_secret_ref
→ require ACTIVE LINE_CHANNEL_SECRET and same-Tenant SecretStore read
→ 256 KiB bounded exact raw-byte HMAC verification
→ strict payload / destination / accountLink mapping
→ existing LineAccountLinkService.complete
```

`binding_id`只是不可信locator；unverified `destination`不能選Tenant或credential。Secret resolver transaction
持有binding / Secret lock直到HMAC完成後才結束，整份payload再strict mapping，接著作每筆短Product
completion；durable outcome後繼續處理後續event，
只有persistence failure中止並回503。partial success後重送依existing idempotency收斂，不新增Queue或
Webhook Event Store。

Web前半段採stateless encrypted handoff + Product replay metadata：future verified LINE initiation與outbound
adapter產生official link token/provider deadline後，以三個domain-separated AEAD purpose分別保護outbound
capsule、browser handoff cookie與redirect cookie。Web在pre-React階段清除fragment；bootstrap產生只供分頁
correlation的non-secret flow ID並把它authenticated bind入cookie，跨Keycloak只保存fixed flow enum + flow ID。
authenticated explicit confirm呼叫Product `start`，只持久化unique `handoff_digest`與`nonce_digest`，session
completion expiry為`min(start+300s, provider deadline+60s)`；raw link token / nonce再封成最多60秒HttpOnly
redirect ticket，ticket不得晚於provider deadline-30s且至少為signed webhook保留60秒session window。
same-origin top-level form只送fixed intent + flow ID，precompute fixed LINE URL後原子標記exact session
`redirect_committed_at`再303。該欄只代表one-time authorization commit；signed webhook才是LINE acceptance proof。

Capsule / ticket以validated `AI_BOX_PUBLIC_ORIGIN`作audience與AAD；production只接受canonical HTTPS origin，
browser mutation另外要求exact Origin / Fetch Metadata。不同origin的deployment即使共享key也不能開封；
若Migration沿用同origin與任一Source-accepted handoff key，因ephemeral replay row不進package，Target必須在
cutover後套用non-rollback 305秒fence，不能只靠audience宣稱隔離。

Point-in-time restore會先expire所有restored PENDING row並以non-restored runtime fence封鎖bootstrap /
inspect / cancel / confirm / redirect與future issuer至少305秒，避免rollback後unclaimed capsule或used
ticket重放。此stop-all-Gateways mechanism只批准Cloud Private / On-site；SaaS需tenant/partition-scoped Gate。

此hand-off codec依existing MasterKeyProvider做HKDF purpose separation與AES-GCM；startup預載bounded immutable
derived-key cache，公開request不呼叫KMS / `get_key`。它不新增session service、
Redis、Queue、Container或Port；ciphertext可跨instance驗證，replay / Tenant / Membership authority仍由Product
PostgreSQL row/constraint負責。outbound LINE issuance / reply與public deployment仍是後續slice。

## 12. Knowledge Source Connectors

Connector Product Contract：

```text
Authorization / Credential State
Selected Source Scope
Stable Source Object Mapping
Initial Scan / Incremental Sync
Full Reconcile
Confirmed Delete
Rename / Move / Modify
ACL Mapping
Health / Freshness
Sync Evidence
```

Transport / protocol 不自研：Google Drive 優先官方 API / SDK；NAS / SMB 使用成熟 SMB transport / client。Source 不可達不得被解讀為 Confirmed Delete。

Connector Certification 與 Core Product Gate 分離。

## 13. Background Work

Sprint 0 在沒有真實 AI Box async product job 時，不需要獨立 AI Box Broker / Worker。

Manual Upload Evidence normalization / Runtime ingest 已成為第一個真實 Background Work，
因此依 Technical BOM 啟用可替換的 AI Box Worker / Queue。Connector Sync、Backup
Orchestration 等進入時仍各自定義 scheduling / cancellation / reconciliation；持久 Product
State 仍在 PostgreSQL，不由 Queue row 取代。

Worker 的 generation / dataset / credential 只由 Tenant / KnowledgeBase scoped Product
Runtime Binding + SecretStore resolver 取得；Dify list、workspace token scope、Queue state
或 global environment variable 都不作 binding SOT。

Dify 內部 Redis / Celery / worker 屬 Dify Runtime implementation detail。

## 14. Model Boundary

```text
Authorized Context
→ Data Protection Hook (Standard = pass-through)
→ Enterprise-approved BYOK Endpoint
→ Optional Router
→ Provider / Local Model
→ Response Contract Validation
```

完整 DLP / PII / Classification / Redaction 後續依客戶需求加入。Output validation 不取代前置 PermissionScope。

## 15. Backup / Restore / Runtime Rebuild

Authoritative Backup / Restore 優先保護：

```text
AI Box PostgreSQL
Authentication security state
AI Box-owned Original FileStore
Secret ciphertext / metadata + recovery/rebind path
Release / Runtime Manifest
```

Derived Dify DB / Vector / Runtime storage 可作 Recovery Accelerator，但不能成為唯一恢復路徑。

Runtime Rebuild：

```text
pinned runtime
→ plugin / workflow artifacts
→ credential rebind
→ rebuild active DocumentVersions
→ ACL / retrieval / citation regression
→ READY
```

普通 Runtime patch/minor 可以 upstream migration + smoke；重大版本 / vector backend / security boundary change 可用 Generation Replacement。

## 16. Update

```text
Version / Runtime Profile
→ Pre-check
→ Backup / Recovery Point
→ Update / Migration
→ Smoke
→ ACL / Citation Regression when relevant
→ Observation
→ Stable / Recover / Rollback
```

Container Running 不代表更新成功。

## 17. Health / Monitoring

Customer-facing capability health：

```text
Application
Identity
Knowledge Runtime
Model Provider
Manual Upload Storage
Knowledge Source / Connector
LINE
Backup
Database / Storage
```

Operator View 才展開：Dify API / worker / Redis / plugin daemon、parser worker、queue backend、vector backend、host metrics 等。

Metrics Collection 使用成熟工具；Customer UI 不要求理解底層監控產品。

## 18. Deployment Topology

Cloud Private / On-site：Dedicated Customer Data Plane。

Future SaaS（非目前 Requirement）：Shared / partitioned AI Box application tier + tenant-isolated Product State / Data + approved tenant-safe Runtime boundary。若未來啟動，任何 Shared Layer 必須重新通過 Isolation、Capacity、Backup / Restore、Secret、Operations 與 License Review。

## 19. Own vs Integrate

AI Box Own：

```text
Stable Identity
Identity / Permission
Knowledge Metadata / ACL / Version
Evidence / Citation Contract
Conversation / Answer Status
Connector Product Contract
Event / Audit / Alert
Backup / Update / Health Product State
```

Integrate：

```text
Authentication Runtime
Parser / OCR / Chunker
Embedding / Search / Vector / Rerank Runtime
Workflow / Model Runtime
OAuth / SMB / Storage protocol
Queue / Scheduler
Backup Engine
Metrics Collector
```

正式 Customer Release 前，所有 bundled / hosted Third-party Component 依 pinned Version 完成 License / Security / Distribution / Hosting Review。

## 20. 正式摘要

- AI Box Own Product Contract，不 Own Commodity Runtime internals。
- Knowledge ingestion 使用 EvidenceNormalizer + runtime segment mapping。
- Retrieval 使用 AI Box PermissionScope + runtime metadata filtering；不再以自建 FTS/pgvector/RRF 作 v1 Product Baseline。
- Conversation / Historical Citation 由 AI Box 持久保存；Dify logs 是 Derived Debug Data。
- Queue / Worker 只有出現真實 AI Box async product job 後才加入；Manual Upload ingestion
  已滿足此條件，實際選型只在 Technical BOM 固定。
- Knowledge / Answer Runtime Binding 由 Product DB + 各自同Tenant SecretStore reference 決定；
  Dataset / App token scope不同且都不作 ACL。
- Connector Certification 與 Core / Paid Pilot Gate 分離。
- Runtime 可原地升級或 Generation Replacement，但不得迫使重建 Stable Product State。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 runtime boundary

V2 只延後 Provider issuance，不建立第二套 Identity authority。Gateway／Product DB擁有 intent、deadline、reservation與結果；官方 LINE SDK只執行 Provider protocol；只有 signature-verified completion可寫入既有 IdentityLink lifecycle。
