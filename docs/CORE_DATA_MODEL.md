# Core Data Model / 核心產品資料模型

本文件定義 AI Box 的 Stable Identity、Tenant-bound relational integrity，以及 Enterprise Knowledge Core 需要長期掌握的 Product State。Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。

## 1. 核心關係

```text
Customer
  └─ Tenant
      └─ Deployment
          └─ Instance
```

`Customer` 是商務客戶物件；`Tenant` 是企業資料 / Identity / Permission Boundary；`Deployment` 是邏輯部署；`Instance` 是實際 Runtime Host / Partition / Node Mapping。這些概念不得混成一個 ID。

完整 Customer / Asset / Fleet Domain 依 Roadmap 後續建立，不阻塞 Enterprise Knowledge Core。

## 2. Stable IDs

AI Box 自己產生並掌握：

```text
customer_id when Customer domain exists
tenant_id
deployment_id
instance_id
user_id
membership_id
knowledge_base_id
source_id
document_id
document_version_id
conversation_id
message_id
```

第三方 Cloud Resource ID、Dify Workspace / Dataset / Document / Segment / App / WorkflowRun ID、Google Drive Object ID、LINE User ID、Queue Task ID 等只作 Mapping，不作 AI Box 永久主鍵。

## 3. Tenant

Tenant 是正式安全與資料邊界，至少約束：

- User / Membership。
- Department / Role / Permission。
- Knowledge / ACL。
- Conversation / Message / Citation。
- Connector Configuration / Source Mapping。
- Tenant Policy / Secret Reference。
- Event / Audit。

一般 SME 可一個 Customer 對一個 Tenant；Schema 不寫死 1:1。

## 4. Tenant-bound Relational Integrity

`tenant_id` 不能只作 Query Filter。凡 Tenant-owned Table 同時保存另一個 Tenant-owned Resource Reference，Database Schema 必須防止跨 Tenant 關聯。

典型要求：

```text
Membership.department_id
→ Department 同 tenant

MembershipRole
→ Membership / Role 同 tenant

KnowledgeSource.knowledge_base_id
→ KnowledgeBase 同 tenant

Document.knowledge_base_id / source_id
→ KnowledgeBase / Source 同 tenant

Document.created_by_membership_id
→ Membership 同 tenant

KnowledgeACL resource / subject
→ 同 tenant

RuntimeMapping.document_version_id
→ Document / Version 所屬 tenant 必須一致

Conversation.owner / Message.membership
→ 同 tenant

MessageCitation.message / document / source
→ 同 tenant
```

實作優先 Composite Foreign Key / Unique Constraint，必要時再加 Constraint / Trigger / Service Check。任何新 Tenant-owned Table 都要做 Cross-tenant FK Review。

## 5. Creator Identity

`PRIVATE_TO_CREATOR` 是 Tenant Membership 範圍，不以全域 `user_id` 單獨決定文件歸屬。

Manual Upload / User-created Document 使用：

```text
tenant_id
created_by_membership_id
```

External Source 文件可沒有 Creator Membership；權限由 Source / Knowledge ACL 決定。

## 5.1 LINE Channel / Account Link Security State

LINE使用官方 official Account Link flow；LINE User ID、Provider ID、Channel ID、bot destination與
official link token都只作外部mapping / transport data，不作AI Box Stable ID或Tenant authority。

第一個Sprint 3 schema foundation新增：

```text
line_channel_bindings
line_account_link_sessions
```

`line_channel_bindings`以Composite FK綁定Tenant與兩個不同的same-Tenant SecretStore credential refs；
public webhook以path Product `binding_id`先解析exact binding / Tenant / Channel Secret，globally unique bot
destination只在signature verification後作一致性確認，不作Tenant或credential selector。
`line_account_link_sessions`以Composite FK綁定同Tenant binding與exact Membership / User pair，並以
另一條Composite FK保證terminal `identity_link_id`屬於同一User；session只保存lowercase SHA-256
`nonce_digest`等不可逆digest、non-secret authorization timestamp、短效expiry與
`PENDING / CONSUMED / FAILED / EXPIRED` lifecycle。official link token與raw nonce不得持久化；terminal
completion不得早於session建立，`CONSUMED` completion不得晚於expiry。

Product service session最多五分鐘；Web handoff completion expiry另受trusted provider deadline + bounded
webhook grace約束。以32-byte CSPRNG URL-safe Base64 raw nonce產生SHA-256 digest。service row-lock exact
session/binding/Membership/User；only exact duplicate可idempotent reuse既有
Identity Link，other-user / disabled / revoked Link不得silent rebind。terminal session與bounded Event在同一
transaction提交，raw nonce/digest與LINE subject不得進Event。

Account-Link Web handoff slice在同一session增加migration-compatible nullable `handoff_digest`與
`redirect_committed_at`。所有新production Web start都要求lowercase SHA-256 handoff digest，Database partial
unique index保證同一server-minted capsule最多綁定一個Membership/session；commit timestamp只有在handoff digest
存在時才可落在session生命週期內，handoff-backed `CONSUMED / FAILED`必須已有commit且commit不晚於
`completed_at`。accountLink completion拒絕未commit redirect authorization的session；timestamp不代表browser
已收到或LINE已接受，signed webhook才是proof。
Database另強制`status <> PENDING OR handoff_digest IS NOT NULL`，使舊binary在cutover後也無法新增
可被舊completion繞過redirect gate的live null-handoff session；歷史null terminal row仍可保留。
official link token、encrypted capsule/ticket與raw nonce仍不持久化；新增欄位只是ephemeral replay metadata，
不成為第二套Identity或browser session SOT。

切換採Gateway maintenance downtime：migration同transaction把所有legacy NULL-handoff `PENDING`轉
`EXPIRED`，歷史terminal row可保留NULL但新completion不選取。`start / mark_redirect_committed / complete`
統一使用handoff/context advisory lock後Tenant→User→Membership→Binding→Session鎖序，所有expiry/provider
deadline在final lock後重驗，避免互反deadlock與lock-wait越界。

完成link後仍只建立既有`identity_links` row；session是可到期的安全狀態，不是第二套User / Membership /
Identity SOT。LINE Provider作`IdentityLink.issuer` scope，LINE user ID只作`provider_subject`。

## 6. Safe Delete / Lifecycle

日常管理優先 Status / Lifecycle / Tombstone，避免直接 Hard Delete 破壞 ACL、Citation、Audit、Source Mapping、Historical Reference 與 Recovery。

例如：

```text
Department → DISABLED / INACTIVE
Role → DISABLED / INACTIVE
Knowledge Source → DISABLED / DEINDEXED
Document → lifecycle_status / delete-deindex flow
Membership → DISABLED
RuntimeMapping → RETIRED
```

Hard Delete / Cascade 只用於受控 Final Purge / Demo Cleanup 等明確流程，並遵守 Retention / Backup / Offboarding Policy。

Manual Upload creator cleanup 的正式 Document lifecycle：

```text
ACTIVE → DELETING → DELETED
```

進入 `DELETING` 的 Product transaction 必須先清除 active version pointer 並 enqueue durable
cleanup；普通 Retrieval 只讀 `ACTIVE`，所以 Derived Runtime cleanup 尚未完成也不會形成授權
旁路。Worker 等待 in-flight `BUILDING` mapping 結束，再刪除 remote object / Original，最後才
把 mapping `RETIRED`、UploadedFile `deleted_at` 與 Document `DELETED` 原子提交。`DELETED` 是
Product tombstone，不等於已改寫歷史 Backup，也不等於受控 Final Purge。

## 7. Deployment

正式欄位：

```text
deployment_mode
```

正式值：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

`SAAS` 是 Future / Reserved，不是目前合法值；若未來啟動必須用新的 forward migration 與 Specification Review 恢復，不回寫歷史 migration。

`deployment_type` 是淘汰名稱。

建議 environment：

```text
PRODUCTION
TEST
DR
MIGRATION
```

Tenant 與 Deployment 分離；Migration / DR / Test 期間同 Tenant 可以同時存在多個 Deployment。

## 8. Lifecycle 與 Health 分離

Deployment / Instance Lifecycle：

```text
PROVISIONING
ACTIVE
MAINTENANCE
MIGRATING
SUSPENDED
RETIRED
```

Deployment / Instance Health：

```text
HEALTHY
WARNING
CRITICAL
OFFLINE
UNKNOWN
```

Knowledge Source、Runtime Mapping、Backup、Credential 使用各自 Domain-specific status，不建立 Universal Status。

## 9. Instance

Instance 代表 VM / Node / Runtime Host 或受控 Runtime Partition Mapping，例如：

```text
instance_id
deployment_id
instance_type
hostname
runtime_role
release / gateway version
last heartbeat
external resource mapping
```

Container 重建不得無故產生新 `instance_id`；真正換 Host / Deployment / Partition 才按產品語意更新。

## 10. Knowledge Base / Source / Document

核心穩定關係：

```text
KnowledgeBase
  └─ KnowledgeSource
       └─ Document
            └─ DocumentVersion
```

`Document` 保存：

```text
document_id
tenant_id
knowledge_base_id
source_id nullable
title
lifecycle_status
active_document_version_id
created_by_membership_id nullable
```

`DocumentVersion` 保存產品需要的：

```text
document_version_id
document_id
version_number
source_version / modified metadata
content_hash
readiness_status
active_from
retired_at
created_at
```

Parser / embedding / vector internal status 不進長期 Product 欄位。第一個正式 Release 前已移除 `parse_status / index_status`；Product Logic 只依 `readiness_status` 與 Runtime Mapping 判斷可用性。

## 11. Uploaded Original File

Manual Upload 的 Original File 與 Document / Version 分離。

建議：

```text
uploaded_files
- uploaded_file_id
- tenant_id
- document_version_id
- storage_key
- original_filename
- mime_type
- size
- sha256
- lifecycle / retention metadata
```

Original Blob immutable；內容修改建立新 DocumentVersion / blob，不覆蓋歷史 Version。

## 12. Knowledge ACL

`knowledge_acl_entries` Own Product Authorization mapping。

最小 READ foundation：

```text
acl_entry_id
tenant_id
knowledge_base_id
document_id nullable
subject_type = TENANT / DEPARTMENT / ROLE / MEMBERSHIP
membership_id / department_id / role_id nullable by subject_type
status = ACTIVE / REVOKED
created_by_membership_id nullable for controlled system import
created_at / updated_at / revoked_at
```

ACL subject 可以依產品需要指向：

```text
creator / membership
role
department
tenant-wide
selected users
```

正式 Scope / defaults 見 `PRODUCT_DEFAULTS.md` / Identity Access Policy。

ACL Entry 必須 Tenant-safe；不得把另一 Tenant subject 綁到 Knowledge Resource。

Document-level active ACL 存在時是 KnowledgeBase ACL inheritance 的明確 override；沒有任何
matching active entry 時預設拒絕。`PRIVATE_TO_CREATOR` 是建立文件級 `MEMBERSHIP` grant 的
產品預設，不是 Runtime / Dify permission。

## 13. Knowledge Runtime Mapping

> 2026-09-30 NAS ACL 修訂候選（Plan-Item: DEMO-NAS，Review 未完成）：§12 的一般 Document override
> 保持不變；有 effective Dedicated NAS Source policy 時適用下述更窄權威，不 fallback KB。
>
> `knowledge_source_acl_policies` 保存 policy_id、tenant_id、source_id、正整數 policy_version、
> DRAFT/ACTIVE/SUPERSEDED/REVOKED、legacy_resolution（NONE 或
> SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS）、created_by_membership_id 與生命週期時間。
> Tenant/Source、Tenant/actor composite FK；唯一 tenant/source/version，最多一 DRAFT、一有效
> ACTIVE-or-REVOKED。`knowledge_source_acl_policy_subjects` 只承載 MEMBERSHIP/DEPARTMENT/ROLE，
> subject shape constraint 與 same-Tenant composite FK，重複 subject 拒絕。
>
> `knowledge_source_acl_grant_provenance` 保存 tenant_id/source_id/policy_id/document_id/acl_entry_id、
> kind=SOURCE_POLICY_MANAGED|LEGACY_SUPERSEDED 與 created_at。DB 關聯須精確保護 same Tenant、
> Source、policy、Document 與 ACL row；可對既有 ACL 增加 tenant/acl_entry_id unique key，但不改一般
> ACL enum。未有 provenance 的 legacy 不從 row shape 回填。完整交易與有效權限見 Connector 同名契約。
> 這三表是 Product SOT，不是 Derived Runtime；目前只是候選，尚未新增 migration。
>
> 精確關聯：policy UNIQUE(tenant_id,source_id,policy_id)及UNIQUE(tenant_id,source_id,policy_version)；
> provenance FK(tenant_id,source_id,policy_id)→exact policy，FK(tenant_id,source_id,document_id)→exact Source
> document，FK(tenant_id,acl_entry_id,document_id)→exact document ACL，UNIQUE(tenant_id,acl_entry_id)。
> 必要的既有 composite unique key只供FK，不改一般ACL enum。SOURCE_POLICY_MANAGED的policy_id是建立該
> ACL的policy，subject必須屬該policy；只有current ACTIVE可授權。LEGACY_SUPERSEDED的policy_id是首次
> 明確取代它的policy，對應ACL必須REVOKED，永遠不授權。

### Runtime Binding

每個 Tenant / KnowledgeBase / Runtime Type 的正式 active generation / dataset / credential
解析由 AI Box Product mapping 保存：

```text
knowledge_runtime_bindings
- binding_id
- tenant_id
- knowledge_base_id
- runtime_type
- runtime_generation_id
- runtime_dataset_id
- credential_ref
- status
- last_validated_at
- last_error
```

Binding 狀態：

```text
PROVISIONING
ACTIVE
FAILED
RETIRED
```

同一 `tenant_id + knowledge_base_id + runtime_type` 最多一個 `ACTIVE` binding。`ACTIVE`
必須有 generation、dataset、同 Tenant SecretStore `credential_ref` 與 validation time；
Cross-tenant KnowledgeBase / Secret 關係由 Composite FK 拒絕。Dify Dataset / token 仍只是
Mapping / Runtime Credential，不作 Stable ID 或 Authorization Authority。

### Answer Runtime Binding

Answer Workflow 與 Knowledge Dataset 使用不同的 Dify Service API token scope，因此使用獨立
Product mapping，不得重用 Knowledge Runtime Binding：

```text
answer_runtime_bindings
- binding_id
- tenant_id
- runtime_type
- runtime_generation_id
- runtime_app_id
- runtime_workflow_id
- credential_ref
- status
- last_validated_at
- last_error
```

Binding 狀態同樣為 `PROVISIONING / ACTIVE / FAILED / RETIRED`。同一
`tenant_id + runtime_type` 最多一個 `ACTIVE` Answer binding；`ACTIVE` 必須有generation、
runtime App mapping、exact published Workflow mapping、同Tenant SecretStore `credential_ref`
與validation time。App / Workflow ID只作可替換Runtime mapping，不作Stable Product ID。

Answer binding是Tenant-scoped，不讓Workflow自行選KnowledgeBase、dataset或ACL scope；每次輸入
只能來自AI Box已完成PermissionScope與ContextBuilder的request-local authorized evidence。

### Document Runtime Mapping

建議 Product-level mapping：

```text
knowledge_runtime_mappings
- mapping_id
- tenant_id
- knowledge_base_id
- document_version_id
- runtime_type
- runtime_generation_id
- runtime_dataset_id
- runtime_document_id
- status
- last_validated_at
- last_error
```

狀態：

```text
BUILDING
READY
FAILED
RETIRED
```

安全 Retrieval 只使用目前 Active DocumentVersion 對應的 `READY` mapping。

`runtime_generation_id` 表示可由同一 Tenant 多個 Runtime Mapping 共享的 Product-controlled
generation；它本身不是單一 Runtime object identity。完整 remote object identity 使用
`tenant_id + runtime_type + runtime_dataset_id + runtime_document_id`，且只在 dataset /
document ID 都存在時要求唯一。

Runtime ID 可隨 rebuild 改變；`document_id / document_version_id` 不變。Binding
`ACTIVE` 只代表 ingestion target 可被安全解析，不代表任何 DocumentVersion 已通過
Retrieval / Citation validation 或成為 `READY`。

`BUILDING → READY` 只能在 candidate PermissionScope、bounded retrieval probe 與 Citation
Evidence integrity 全部通過後發生。Promotion transaction 重新核對 current binding / ACL，
寫入 mapping `last_validated_at`、DocumentVersion `READY / active_from`，最後更新
`documents.active_document_version_id`；候選失敗不得改動既有 Last Known Good pointer。

同一 DocumentVersion / runtime 做 generation rebuild 時，promotion transaction 可把舊
`READY` mapping 轉為 `RETIRED` 後再啟用候選 mapping。不同舊 active DocumentVersion 的
mapping 不因新版本 validation failure 被提前退休。

## 14. Citation Evidence Mapping

Runtime Segment → locator 使用薄 Derived Mapping：

```text
citation_evidence_mappings
- runtime_mapping_id
- runtime_segment_id
- locator_json
- content_hash
```

此表不是 Chunk Store，不保存 embedding / vector，也不要求保存完整 chunk text。

Runtime generation rebuild 後這些 mapping 可以重新建立。

已存在 remote document ID 與 CitationEvidenceMapping 但 mapping 仍為 `BUILDING`，表示可能
在 activation 前中斷，不是成功狀態。At-least-once recovery 必須從 authoritative Original
重新驗證 deterministic Evidence hashes 與 retrieval/citation probe。

## 15. Conversation / Message

Product Conversation 由 AI Box Own：

```text
conversations
- conversation_id
- tenant_id
- owner_membership_id required for current Hero / Enterprise Knowledge v1
- origin_channel = WEB / LINE
- visibility = OWNER_ONLY
- status = ACTIVE / ARCHIVED
- created_at / updated_at
```

目前只建立 employee-owned Conversation；Auditor / Compliance 依授權查看是 read policy，
不改寫 owner。`tenant_id + owner_membership_id` 必須由 Composite FK 保護。

```text
messages
- message_id
- tenant_id
- conversation_id
- ordinal
- role
- membership_id nullable
- channel
- content according to retention/privacy policy
- answer_status nullable
- trace_id
- runtime_metadata_json
- created_at
```

同一 Conversation 的 `ordinal` 唯一且大於零。`USER` Message 必須有 same-Tenant
Membership、必須匹配 Conversation owner，且沒有 Answer Status；`ASSISTANT` Message 不把
Membership 偽裝成 actor，且必須使用正式 Answer Status。`runtime_metadata_json` 只允許 bounded
provider / model / policy metadata，
不得保存 token、prompt、retrieved text、Runtime Segment ID 或 raw provider payload。

Answer 是 Assistant Message，不需要平行 `answer_records` Product Domain。

同步public Query使用既有`UNANSWERED`作durable placeholder，而不是另建Job / Turn table。以短交易在
Conversation row lock下原子建立相鄰USER與ASSISTANT Message；Assistant先使用bounded pending content
與`UNANSWERED`，外部I/O期間不持有Product DB transaction，完成後再鎖定exact placeholder並原子
更新正式Answer Status / content與Message Citations。Crash / finalize failure保留`UNANSWERED`，不得
把未完整持久化的結果標成`ANSWERED`。同一placeholder只能從`UNANSWERED` finalize一次。

## 16. Historical Message Citation

```text
message_citations
- citation_id
- tenant_id
- message_id
- message_role = ASSISTANT relation guard
- ordinal
- document_id
- document_version_id
- source_id nullable
- locator_json
- display_snapshot_json
- source_snapshot_json object for source version / freshness; empty object when unavailable
```

Historical Citation 必須用 Composite FK 保證 Message / Document / Version / Source 都屬同一
Tenant、optional Source 匹配 cited Document，且只能關聯 `ASSISTANT` Message。JSON snapshot
必須是 object；不保存 chunk text、
embedding、vector、Runtime Mapping / Dataset / Document / Segment ID。Historical Citation 不依賴
第三方 Runtime Segment 永久存在。

## 17. Retrieval Debug / Knowledge Gap

以下不作 Enterprise Knowledge Core 必建長期 Product Table：

```text
retrieval_runs
retrieval_evidence
knowledge_chunks
embedding_records
vector_records
knowledge_index_versions
```

需要 Debug 時可使用短期 trace / runtime log。

`knowledge_gaps` 只有在正式 Gap Lifecycle / Admin workflow 進入 Release 時建立；早期可從 Message Answer Status / Event 聚合 Candidate。

## 18. Event / Audit

`events` 保存必要 Operational / Security Evidence。Permission Denied、Backup / Restore、Update、重要 Configuration Change 等依 Domain Policy記錄。

Audit 不因追蹤需求複製不必要 Query / Evidence / Secret 明文。

## 19. Secret Boundary

Cloud / SSH / Database / Connector / Model Credential 不直接存一般 Product Table，只保存：

```text
credential_ref
```

實際 Secret 由 SecretStore 管理。

## 20. Migration

近期：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

Future / Reserved（未批准實作）：

```text
SAAS ↔ CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE
```

Migration 保持 `tenant_id`；Target 建立新的 `deployment_id`，需要時新 `instance_id / runtime mapping`。Runtime rebuild 不改 AI Box Business / Knowledge Stable ID。

## 21. Enterprise Knowledge Core 最低 Schema

目前優先：

```text
tenants
deployments
instances
users
tenant_memberships
departments
roles
membership_roles
identity_links
line_channel_bindings
line_account_link_sessions
knowledge_bases
knowledge_sources
documents
document_versions
uploaded_files
knowledge_acl_entries
knowledge_runtime_bindings
answer_runtime_bindings
knowledge_runtime_mappings
citation_evidence_mappings
conversations
messages
message_citations
events
```

Connector 進入時再加必要 Source Object Mapping / Sync Run State；Gap / Reporting / Case / Fleet 等表只有對應 Product Workflow 進入 Release 時建立。

所有 Tenant-owned FK / Mapping 遵守 Tenant-bound Relational Integrity。

## 22. Future / Reserved SaaS Data Model Boundary

若未來正式啟動 SaaS，可以增加必要：

```text
tenant provisioning state
region / residency metadata
runtime / partition mapping
subscription / entitlement reference
quota / rate-limit policy reference
offboarding state
```

即使未來啟動，也不能建立另一套 SaaS Tenant ID 取代 AI Box `tenant_id`。Shared Infrastructure 的 ID 只作 Mapping。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 additive state

line_account_link_intents 是 bounded Product security state，用於保存 Tenant-bound long-lived intent、一次性 issuance reservation、server-authoritative deadlines、terminal outcome及 replay/recovery證據。它不取代 completion session或 IdentityLink，不 backfill V1，且同Tenant關係須以 composite constraint保護。
