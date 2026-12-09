# Development Plan / 產品工程順序

本文件保留 Customer Data Plane 的工作分層，不包含內部任務歷史、特定部署或發布時程。實際需求與驗收以 [CURRENT_SCOPE.md](CURRENT_SCOPE.md) 和 [SPECIFICATION_AUTHORITY.md](SPECIFICATION_AUTHORITY.md) 為準；文件不授權繞過 `REVIEW_REQUIRED`。

目前合法部署模式為 `CUSTOMER_OWNED_CLOUD_PRIVATE`、`ON_SITE`；SaaS / Billing / Multi-tenant SaaS 為 Future / Reserved。

## 共通要求

每個工作單元都需要明確 Scope、Happy Path、Permission / Negative Case、Failure Case 與可追溯測試結果。跨 Tenant Relation 應有可表達安全關係的 Composite FK / Constraint，相關 invariant 用真實隔離 PostgreSQL 驗證。

Tenant / Identity / ACL / Evidence / Product State 由 AI Box 持有；第三方 Protocol / Parser / Retrieval / Workflow / Queue 等能力優先 Adopt / Extend。第三方 Runtime 的 ID、內部資料或 API 不可取代 Product SOT。

## 1. 基礎與資料模型

Tenant、Deployment、Instance、User、Membership、Role、Department、Identity Link 與相應穩定 ID；Product DB、SecretStore、API / Web Skeleton 與可重現依賴。使用正式 `deployment_mode` 名稱。

## 2. Manual Upload 與 Evidence

保存 AI Box-owned original、Document / Version / ACL 與 Runtime Mapping。透過成熟 Normalizer / Parser 提供 Evidence locator，支援 PDF / DOCX / XLSX / PPTX。`READY` 只表示有權使用者可實際檢索；刪除、清理、reprocess 與失敗重試不得擴張 ACL 或失去原始資料追溯。

## 3. Retrieval、Conversation 與 Citation

PermissionScope 在 Retrieval Candidate 前形成；只將 allowed active DocumentVersions 與 READY mappings 送進核准 Runtime。ContextBuilder、Answer Workflow 與 deterministic Response / Citation Integrity 驗證分工。AI Box Own Conversation / Message / Citation Snapshot，沒有另一套平行 Answer Record SOT。

## 4. Identity 與 Web / LINE

沿用核准 OIDC、Identity Link、Membership 與 Role 權威。Webhook 使用原始 body 驗簽；Nonce / State 一次性、Hash 或加密保管，Flow／Browser／Provider capability 不可互換。每個確認與副作用前核對目前有效身分與 Tenant 權限，避免 stale permission 與 replay。

## 5. Security Event 與管理最小能力

保留 `DENIED`、`permission.denied`、必要 Security Alert / Admin View 及去敏 Audit。Alert 由 deterministic rule 決定；模型不能擴權、創造 Citation locator 或自行宣告正式 Answer Status。

## 6. 來源與核心維運

Google Drive 與 NAS / SMB 各自驗證 selected scope、incremental update、rename / move / delete、ACL、Credential、Freshness 與Failure semantics。來源暫時不可達或Auth Failure不能當成大量Delete。

Backup / Restore 至少保護Product DB、Identity Security State、Original Files與Secret Recovery／Rebind路徑。Derived Runtime有可驗證rebuild path；更新前保存可用Recovery Point，重大邊界改變需要獨立Migration與回復驗證。

## 7. 驗收與後續

Hero接受矩陣涵蓋資料進入、更新、Permission Denial、QA、Citation與Audit；完整操作記錄實際耗時及人工介入。Core、Connector、Paid Pilot與Delivery各有Gate，不能互相替代或以Container Running推定完成。

ERP / CRM、Business Modules與完整Governance / Operations依[ROADMAP.md](ROADMAP.md)另外審查。公開內容分離、單元測試或Build不是Customer Release Approval。

## 8. 現有Product contract摘要

`CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`是目前Dedicated Deployment Bootstrap的合法模式；SaaS、Billing、Multi-tenant SaaS 是 Future / Reserved，Bootstrap必須明確拒絕 `SAAS`。

### Runtime Binding與Readiness

Product `knowledge_runtime_bindings`與`answer_runtime_bindings`分別使用`PROVISIONING / ACTIVE / FAILED / RETIRED`。Dataset Service API token與App token分離；Token 只供 backend，不作 ACL。App Service API呼叫`POST /v1/workflows/{workflow_id}/run`後仍需驗證structured output，無法驗證的引用或結果不得升為`ANSWERED`，依deterministic contract可回`UNVERIFIED`。

Activation只允許ACL-scoped candidate scope與單一`BUILDING` mapping作probe；它不代表一般query可讀取未READY資料，也不進模型。Last Known Good pointer在新mapping驗證完成前保持，At-least-once recovery不得產生權限或generation旁路。

Upload狀態端點不呼叫 Retrieval Runtime，不要求文件已READY，但仍驗Identity、Tenant與Document scope，不回storage key、Runtime ID或raw technical error。active creator-only刪除進入Product lifecycle與durable cleanup，不直接抹除失敗事實；對應lightweight cleanup worker須可重跑且fail closed。

### Conversation與Query

```text
POST /api/v1/chat/query
GET  /api/v1/conversations/{id}/messages
```

Conversation／Message／Citation不保存 Runtime ID 或 chunk text作產品永久來源。正常Query在Product DB transaction內保存User與`ASSISTANT` Message；外部Runtime I/O在transaction外執行，後續以新snapshot重新驗權。`UNANSWERED`等狀態由deterministic Answer Decision決定，owner-only可見性不由client Tenant selector或舊Conversation文字擴權。

### LINE產品接縫

`line_channel_bindings`與`line_account_link_sessions`是Tenant-safe Product relations；official Account Link使用一次性raw nonce，Product保存`nonce_digest`，不把raw nonce放入Event／Log。必要nonce使用`secrets.token_urlsafe(32)`等成熟CSPRNG；處理已驗的`VerifiedLineAccountLinkEvent`必須idempotent，拒絕silent rebind並驗current Tenant／Membership與destination。

```text
POST /api/v1/integrations/line/{binding_id}/webhook
```

Webhook先對raw body驗Provider signature，再解析已驗事件；未知或無權actor不呼叫模型、不產生未授權Citation。Provider副作用、replay、timeout與結果不明需保持各自的bounded failure語意，不由UI或LLM宣告完成。

LINE webhook以`ACTIVE LINE_CHANNEL_SECRET`對exact raw bytes驗HMAC，讀取上限為256 KiB；驗簽前不parse或normalize。驗簽後的JSON仍拒絕duplicate keys與NaN/Infinity等non-finite值，不把已驗簽誤當成內容無歧義。

Web handoff以非敏感flow ID（`flow_id`）與browser capability綁定；`redirect_committed_at`只記錄一次性的授權redirect提交，不代表LINE accountLink已接受。subject／Tenant／Membership仍由目前Product authority核對，不能由client提供或因舊history而自動放寬。
