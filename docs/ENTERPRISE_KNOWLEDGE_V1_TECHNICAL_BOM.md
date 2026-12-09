# Enterprise Knowledge Technical BOM

目前模式為`CUSTOMER_OWNED_CLOUD_PRIVATE`與`ON_SITE`；SaaS / Billing / Multi-tenant SaaS為Future / Reserved。本文件列出Customer Data Plane元件責任，不代替exact Artifact授權、安全或Customer Release批准。實際Pin以`deploy/runtime.env`、`gateway/constraints.txt`與`web/package-lock.json`為準。

## 核心角色

| Capability | Runtime / Adapter | AI Box Own |
| --- | --- | --- |
| Product Database | PostgreSQL | Stable ID、Tenant relation、Product State、安全Constraint |
| Identity | Keycloak / OIDC | User、Membership、Role、Department、Identity Link及PermissionScope |
| Web / API | React / Vite / Ant Design / FastAPI | Customer-facing操作、Message、Citation、Admin最小能力 |
| Ingestion | Docling / OCR / Office parser適配 | Original File、Document / Version、ACL、Evidence locator mapping與Readiness |
| Retrieval / Answer | Dedicated Dify與核准metadata-filtered Runtime | ACL-before-retrieval、ContextBuilder、deterministic Answer / Citation validation |
| Background work | PgQueuer / PostgreSQL | Product job狀態、Tenant scope、Recovery與Failure semantics |
| Google Drive | 官方Drive API / google-auth適配 | Selected scope、Mapping、Cursor、Reconcile、ACL、Freshness與Credential state |
| NAS / SMB | Dedicated transport / scanner | Scope、Mapping、Reconcile、ACL、Health與Delete safety |
| LINE | 官方Messaging API / SDK適配 | Identity Link、Membership、Permission與Message lifecycle |
| Backup | restic與Product operator適配 | Authoritative restore範圍、實際Restore evidence、Runtime rebuild path |
| Secret | 加密SecretStore與MasterKeyProvider | `credential_ref`、Tenant boundary、Recovery / Rebind與Redaction |

## Runtime與產品邊界

無權Document / Segment不得進入Retrieval Candidate、Reranker或LLM Context。Dify User／Dataset RBAC不是AI Box正式ACL，Dify Service／App token只由backend adapter持有。Token及Provider payload不進Queue、普通Log、Event、前端或Prompt。

Runtime Dataset／App／Segment ID只作Mapping；Historical Conversation／Message／Citation Snapshot依Product資料保留。Chunk／Embedding／Vector／Runtime Log為Derived State；`READY`表示有權使用者可實際檢索，不是Parser或Container單步成功。

## Ingestion與Evidence

使用成熟Parser／Normalizer產生text與locator，保留必要Runtime segment ↔ Evidence locator mapping，不重建第二套AI Box Chunk Store。Original Files、Active Version、ACL與Lifecycle由Product DB與File Store掌握。

## Connector與Async

Google OAuth使用官方library，state／staged credential由SecretStore保管，callback不能自行改Source；finalize需目前有效Identity／Membership／Tenant Admin。NAS scope、rename／move／delete與ACL依實際後端能力驗證，不能將暫時離線當大量Delete。

Queue / Scheduler只服務已有Product async workload，Product狀態不由runtime job ID取代。Health使用capability語意，內部服務拓樸屬Operator telemetry。

## 可恢復性與第三方門檻

Product DB、Identity Security State、Original Files、Secret Recovery／Rebind與Release Metadata屬不可省略的Authoritative Restore範圍。Derived Runtime另驗Rebuild；Update / Migration先保Recovery Point，再核相容性與回復。

所有實際發布或代管的Component仍須核exact version／digest、License／Notice、模型權重、商標、Security、Data Boundary、Hosting限制、provenance與可重現Build。尚未完成的項目維持`REVIEW_REQUIRED`；不能把過去特定環境或Hero fixture的局部接受推廣為套件一般安全或正式Customer Release。

未進產品的n8n、完整SaaS Shared Platform、Staff管理及其他私有Management Runtime不屬本候選，也不是Customer Data Plane啟動依賴。後續新增大型commodity能力須先做Build / Adopt / Extend recon。

## Product Binding生命週期

`knowledge_runtime_bindings`與`answer_runtime_bindings`分別由Product DB及各自SecretStore reference決定，狀態包括`PROVISIONING / ACTIVE / FAILED / RETIRED`。Token scope、Runtime list或environment variable不能取代同Tenant的Product Binding；Dataset token與App token不可混用。

Manual Upload使用可重跑的lightweight cleanup worker處理durable `DELETING` lifecycle與Derived Runtime清理，不能以吞錯、直接刪Product事實或擴張ACL換取完成。
