# Knowledge Source Connectors

本文件定義企業既有文件來源接入 AI Box Knowledge 的共同規則。Release 必做範圍以 `docs/SPECIFICATION_AUTHORITY.md`、`docs/FIRST_HERO_DEMO.md` 與 `docs/SELLABLE_KNOWLEDGE_V1.md` 為準。

## Release Scope

### Hero Demo

```text
HERO_DEMO_MANDATORY_CAPABILITIES = MANUAL_UPLOAD, GOOGLE_DRIVE, NAS_SMB, LINE
HERO_DEMO_ACCEPTANCE_DIMENSIONS = DATA_ENTRY_OR_INGEST, INCREMENTAL_UPDATE, PERMISSION_DENIAL, QA, CITATION, AUDIT
HERO_DEMO_SCRIPT_REFERENCE_DURATION_MINUTES = 10..15
HERO_DEMO_ACCEPTANCE_DURATION_HARD_LIMIT = NONE
HERO_DEMO_ACCEPTANCE_RECORD_ACTUAL_DURATION = REQUIRED
HERO_DEMO_ACCEPTANCE_EVIDENCE = COMMIT_SHA, AUTOMATED_TEST_RESULTS, DEMO_ACCEPTANCE_RECORD
HERO_DEMO_VERTICAL_SLICE_REQUIRED = true
FORMAL_CONNECTOR_CERTIFICATION_STILL_SEPARATE = true
```

2026/11 必須完成四個可演示 vertical slice：

```text
Manual Upload
Google Drive selected Drive / Folder
NAS / SMB selected Share / Folder
LINE linked channel
```

每項都必須實際通過資料進入、增量更新、permission denial、Q&A、Citation 與 Audit。Google Drive／NAS-SMB
在 Hero 的 vertical slice requirement 不等同下文的完整 production Certification。

LINE 是 channel，不是 Knowledge Source：

```text
LINE_DATA_ENTRY_OR_INGEST = LINKED_USER_INBOUND_QUESTION
LINE_INCREMENTAL_UPDATE = LINKED_USER_QUERIES_AUTHORIZED_NEW_SOURCE_VERSION
LINE_IS_KNOWLEDGE_SOURCE = false
```

LINE 必須透過 linked identity 取得 Membership／ACL；Knowledge Source 增量產生正式新版本後，linked user 才能查到
授權的新版本。無權內容在 Retrieval 前 permission denial，並留下 Citation／Audit contract 所要求的結果或拒絕事件。

### Enterprise Knowledge Core / Paid Pilot

Core 的正式基礎 Source 是 Manual Upload。Paid Pilot 只要求該客戶實際使用且已通過 Certification 的 Source：

```text
Manual Upload
+ optional certified Google Drive or NAS / SMB required by that Pilot
```

### Standard Enterprise Knowledge Bundle

Standard Bundle 才同時要求 Manual Upload、Google Drive 與 NAS / SMB 全部通過 Certification。Google Drive 與 NAS / SMB 必須是可持續同步的正式 Knowledge Source，不能靠人工下載再 Upload 取代。

### Later / Optional

- NFS
- OneDrive
- SharePoint
- S3 / Object Storage
- Wiki / DMS / Future Source

這些屬後續能力，除非首批付費客戶需求正式提前，不得被其他 Domain 文件解讀成目前 Sellable Gate。

## Source of Truth

企業 NAS / Google Drive / Future Source 保持原始文件 Source of Truth：

```text
Enterprise Source
→ Source Connector
→ Change Detection
→ Evidence Normalize
→ ACL Mapping
→ Derived Runtime Ingest
→ Authorized Retrieval
```

AI Box 保存 Source Mapping、Metadata、Original（僅 AI Box-owned upload）、ACL、Version、Product Readiness 與 Runtime Mapping；chunk、embedding、keyword/vector index 等由 Derived Runtime 持有，可重建且不是 Product SOT。外部來源原始文件不因接入 AI Box 就失去權威地位。

Manual Upload 的原始檔若由 AI Box 持有，AI Box 對該 Upload Original 負責保存與 Backup。

## Stable Identity / Mapping

AI Box 使用自己的 `source_id / document_id / document_version`。Path、Google Drive Object ID 或其他第三方 ID 只作 Mapping。

每個 Source 至少追蹤：

```text
source_id
tenant_id
source_type
credential_ref
source_scope
sync_policy
acl_policy
health_status
freshness_status
last_scan_at
last_successful_sync_at
```

每個外部文件至少追蹤：

```text
document_id
source_item_id
source_path
source_version / etag
content_hash
modified_at
last_seen_at
sync_status
parser_version
index_version
```

Rename / Move 應優先保留 AI Box `document_id`；無法可靠判定時寧可建立 lineage 關係，也不得猜錯後合併兩份不同文件。

## Sync Model

所有正式外部 Source 使用：

```text
INITIAL_SCAN
INCREMENTAL_SYNC
FULL_RECONCILE
```

變更語意至少包含：

```text
NEW
MODIFIED
RENAMED
MOVED
DELETED
ACL_CHANGED
UNCHANGED
```

只對新增或變更文件重新 Normalize / Runtime ingest。大量 Initial Scan / rebuild 屬 Background Workload，需遵守該 Release 啟用的 Scheduling / Concurrency / Rate Limit；不因此預先固定 Queue backend。

## Delete Safety / Last Known Good

`Source Unavailable` 與 `Confirmed Delete` 必須分開。

只有 Source Root 可達、Credential 有效、完整掃描成功且項目確定不存在時，才可標記 `SOURCE_ITEM_DELETED` 並退出 Active Retrieval。

NAS / Google Drive 暫時失聯、Authentication Failure、Timeout、Incomplete Scan 不得導致大量文件被誤刪。此時標記 Source Health / Freshness，保留 Last Known Good Index；若仍允許回答，Citation 必須保留最後成功同步時間。

Google Drive 的 `AUTH_REQUIRED` 是上述保留資料規則的 purpose-closed 檢索例外：Product 仍保留 Last Known Good
Document、active version 與 READY Runtime Mapping 作重新授權／恢復依據，但在重新授權前不得把該 Source 的
mapping 放入 Runtime allowlist。這不改變 `DEGRADED`、暫時不可達或一般 `UNAVAILABLE` 的既有 Last Known Good
政策，也不把 Provider authorization loss 誤記為使用者 ACL denial。

```text
GOOGLE_DRIVE_AUTH_REQUIRED_RETRIEVAL_ELIGIBLE = false
GOOGLE_DRIVE_AUTH_REQUIRED_PRESERVES_LAST_KNOWN_GOOD_STATE = true
GOOGLE_DRIVE_DEGRADED_LAST_KNOWN_GOOD_RETRIEVAL = UNCHANGED
GOOGLE_DRIVE_UNAVAILABLE_LAST_KNOWN_GOOD_RETRIEVAL = UNCHANGED
```

## NAS / SMB

Enterprise Knowledge v1 的 NAS 正式基線是 **SMB / CIFS Read-only**：

目前 Hero 的 cross-domain scope decision 允許 Customer admin 建立並明確核准一個不含無關資料的 Dedicated
Whole Share；Share namespace 是核准單位，但不宣稱 server backing filesystem path confinement。Product ingestion
只處理 Share root 的 direct regular-file children，recursive traversal 不在本 slice；credential permission 不得取代
AI Box-managed Knowledge ACL。完整 preconditions 與歷史 exact-folder blocker 邊界見
`KNOWLEDGE_SOURCE_CONNECTORS.md`。

本候選保留既有NAS transport與Product契約，但不含現場驗收或特定環境證據。Connector Certification、Customer entry及Deployment均須另以實際版本驗證，不從私有歷史狀態推定完成。


## Google Drive

Enterprise Knowledge v1 必須具備正式 Google Drive Connector。

v1 授權模型必須適用一般 SME：至少支援**受權使用者 OAuth**，讓管理員以一個已授權 Google 帳號連接其有權讀取、且明確選定的 My Drive / Shared Drive / Folder。不得要求所有客戶一定具備 Google Workspace Super Admin、Domain-wide Delegation 或完整 Organization IAM。

若客戶有 Google Workspace 管理能力，可另外支援 Admin-managed / Organization-level Authorization；這是可選授權模式，不是 Sellable v1 的唯一入口。

正式能力至少包含：

- Authorization / Reauthorization
- Least-privilege read-only OAuth / Credential Scope
- Drive / Folder Scope；Google Credential 能看見的檔案集合不等於 AI Box 自動納入的 Source Scope
- Official API / SDK
- Initial Scan
- Incremental Sync
- Full Reconcile
- Rename / Move / Modify / Delete
- Stable Object ID Mapping
- Source Version / Freshness
- Health / Error History
- Credential Revoke / Auth Failure / Reauth Required State
- ACL Mapping；來源 ACL 與 AI Box Identity / Group Mapping可靠時可 Source ACL Inherit

Google Docs / Sheets / Slides 透過官方 Export / Conversion 能力轉成 Parser 可處理的中立內容，Google Drive 仍保持 Source of Truth。

## ACL

### Dedicated NAS 資料區 ACL（正式驗收另列）

`Plan-Item: DEMO-NAS`，狀態 `REVIEW_REQUIRED`。範圍限一個既有同 Tenant NAS_SMB Source 與已核
Dedicated Whole Share；不新增 NAS 原生 ACL 繼承、逐檔 editor、Identity directory 或通用 Connector 平台。
AI Box Product DB 是 policy、subject 與受管 grant provenance 的唯一權威；Dify、NAS credential 或 Share
可讀性均不授權 Product 使用者。沒有 effective policy／只有首次 DRAFT 時保持既有最小可見性。

最小 entity 與 Tenant-safe relation 見 `CORE_DATA_MODEL.md` §12：versioned policy、既有三類 subject、
purpose-closed grant provenance。狀態為 DRAFT／ACTIVE／SUPERSEDED／REVOKED；每 Tenant/Source 最多
一個 DRAFT 及一個 effective ACTIVE-or-REVOKED。DRAFT 完全不影響權限，舊 effective policy 在後續草稿
編輯期間繼續生效；mutation 使用 expected_version，subject 上限100，拒絕多餘欄位與跨 Tenant subject。

policy_version 為每 Tenant/Source 不可變且單調遞增的版本。PUT 的 expected_version：尚無 policy 時為0；
有 DRAFT 時為目前 DRAFT 版本；否則為 effective ACTIVE/REVOKED 版本。鎖 Source 後重新核對，成功時
原 DRAFT→SUPERSEDED，建立 max(policy_version)+1 的新 DRAFT 與新 subject set，不原地覆寫舊草稿。
版本不符回 HTTP409 SOURCE_ACL_POLICY_VERSION_CONFLICT，零 mutation。ACTIVATE 必須指定 exact
current DRAFT 版本，舊 ACTIVE 或 REVOKED→SUPERSEDED，再 DRAFT→ACTIVE；REVOKE 指定 exact ACTIVE
版本。DRAFT允許0..100個唯一subject，ACTIVATE必須1..100；重複subject拒絕，不靜默去重，deny-all只走revoke。

首次啟用若有無 provenance 的 active grant，全部視為 LEGACY_UNCLASSIFIED；不得按 creator/row shape
猜測或盲目撤銷。管理員必須在啟用時明確指定
`legacy_resolution=SUPERSEDE_ALL_CURRENT_SOURCE_DOCUMENT_ACLS`，表示此 Source 全部現有文件 ACL
由資料區 policy 取代。沒有明確選擇時零 mutation。首次 activation 共用鎖序：Source → exact draft/effective
policy → 按 stable ID 排序的 active Document／ACL/provenance → 再驗 active subjects。在同一交易內將既有
grant 記 LEGACY_SUPERSEDED／撤銷、建立 document×subject 的 SOURCE_POLICY_MANAGED grant/provenance、
取代舊 effective policy、啟用新 policy 並寫 Audit；失敗全部 rollback，不出現 union 授權窗口。

後續 activation 只取代已證明為前版 managed 的 grant；effective policy 已存在時發現 active unmanaged
grant，回 SOURCE_ACL_PROVENANCE_DRIFT，不再自動吞併。同步新／更新文件在建立之前鎖同一 Source：
ACTIVE policy 只建當前 managed grant／provenance，不另建 creator grant；REVOKED 不建 creator grant，
文件仍可同步但查詢拒絕。其他 Source／無 effective policy 的既有建立路徑不變。

檢索對 ACTIVE policy 只承認 exact current policy、SOURCE_POLICY_MANAGED provenance 與 matching ACTIVE
document ACL，且重驗 subject／Tenant／Source／Document 關聯；缺失或不一致只收窄／拒絕，不 fallback KB，
legacy 或 unmanaged grant 不具授權效果。REVOKED 一律 deny，不 fallback。撤銷 subject 以新 DRAFT→activation
原子替換；整區 revoke 將 ACTIVE→REVOKED、當前 managed grant→REVOKED、存在的 DRAFT→SUPERSEDED。
重新開放必須再建草稿並正常啟用；歷史 Citation 不改写。

沿既有 Tenant Admin NAS surface，精確路徑為 GET/PUT `.../nas-smb/acl-policy`、POST
`.../nas-smb/acl-policy/activate` 與 POST `.../nas-smb/acl-policy/revoke`（完整前綴
`/api/v1/admin/knowledge-sources`）。Tenant 只取 authenticated context，Source 為既有唯一 same-Tenant
NAS_SMB；每次 mutation 重验 current TENANT_ADMIN。GET 只提供 effective/draft state/version/subjects、
未分類 active grant count／是否需首次取代，及同 Tenant active subject 的 ID＋display name/name；不回
email、檔名、credential 或其他 Tenant 資料。UI 限既有 NAS Card「資料區存取」：選 subject、存草稿、
明確啟用及停止查詢；首次 legacy 取代說明整區影響，不建逐檔 UI。Caddy 只增精確 method/path/body limit，
不得 wildcard 開放 admin 路徑。Audit 只記 actor、Source/policy/version、操作/result/count，不帶檔名或秘密。

三 entity 為 authoritative Product DB backup scope。Restore 只承認 restored current-policy managed
provenance；ACTIVE 缺失／不一致 managed relation 時，受影響文件 DENY，不合成grant、不fallback KB。
active unmanaged ACL 不授權，後續policy mutation回 SOURCE_ACL_PROVENANCE_DRIFT。
REVOKED 對全部 Source 文件拒絕，不論還原的ACL rows；Dify Rebuild／NAS credential 不得建立或修復policy/provenance。
PIT restore 的舊 ACL 語意沿既有全域 Identity/ACL recovery policy，不新增 NAS-only non-rollback authority。
Migration 只從已審部署0a45 lineage實際 head（目前0023）前進；不得依賴未結案 LINE V3 0024。
目前只是修訂候選，尚未 schema/code／部署／客戶驗收 PASS。

合法Department／Role subject目前零成員仍可ACTIVE；BUILDING→READY另要求current eligible Membership
witness。零witness不改policy，只令candidate fail closed、Runtime不呼叫、既有LKG不變；之後沿正常
NAS sync/reconcile重試，不增加Identity-triggered promotion。詳細規則見Retrieval Activation Probe。

兩種主要模式：

- `AI_BOX_MANAGED_ACL`
- `SOURCE_ACL_INHERIT`

只有來源 ACL 與 Identity / Group Mapping 都可靠時才能 Inherit。Service Account、OAuth User 或其他 Connector Identity 能讀取某檔案，只代表 Connector 具備來源讀取能力，**不代表 Tenant 使用者都能讀取**。

無法可靠映射時使用 AI Box ACL；沒有安全 Mapping 時不得擴大可見範圍。

Retrieval 必須 ACL-before-retrieval，無權 Chunk 不進 Candidate / Reranker / LLM Context。

## Credential / Security

所有 Source Credential 只保存 `credential_ref`，預設 Least Privilege / Read-only。Credential 不進 Prompt、一般 Log、Workflow JSON 或 Vendor Control Plane。

OAuth Scope、AI Box Source Scope、Knowledge ACL 是三個不同控制層：

```text
OAuth / Credential Scope
→ Connector 能從 Provider 讀什麼

AI Box Source Scope
→ 哪些 Drive / Folder / Item 被納入這個 Knowledge Source

Knowledge ACL
→ 哪些 AI Box User / Role / Department 能 Retrieval
```

不得因任一層較寬就自動放寬另外兩層。

## Health / Evidence

Source 至少呈現：

```text
HEALTHY / DEGRADED / AUTH_REQUIRED / UNAVAILABLE / DISABLED
Freshness
Last Successful Sync
Pending Documents
Failed Documents
Last Error Class
```

這是 Knowledge Source Domain 的 Health State，不與 Deployment / Instance Health Enum 混用。

Vendor Control Plane 可收必要 Health / Freshness Metadata，但不集中收企業文件內容與 Source Credential。

## 正式原則

- Hero Demo 必須有 Manual Upload、Google Drive、NAS／SMB 與 LINE 四條實際 vertical slice，且各自通過六維矩陣。
- Core 固定包含 Manual Upload；Paid Pilot 只要求實際使用的 certified source。
- Standard Bundle 才同時要求 Manual Upload + NAS/SMB + Google Drive。
- Google Drive v1 支援受權使用者 OAuth，不要求 Workspace Super Admin；組織級授權可選。
- NFS / OneDrive / SharePoint 等不阻塞 Sellable v1。
- 外部來源維持 Source of Truth；AI Box 管理穩定 Mapping / ACL / Version / Product Readiness，Derived Index 留在可重建 Runtime。
- Sync 使用 Initial + Incremental + Reconcile。
- Source Failure 不得誤判 Delete。
- ACL 在 Retrieval 前執行。
- External Source Credential 採 Least Privilege / SecretStore。
