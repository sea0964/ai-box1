# Runtime / Source of Truth Policy

本文件定義 AI Box 與 Dify、Parser、Search / Vector、Queue、Model Provider、SecretStore、Connector Runtime 等第三方能力的責任邊界，以及哪些資料屬正式 Product Source of Truth。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Release Gate 與 `docs/ROADMAP.md` 為準。規則目前適用 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. 正式原則

- AI Box Product State 由 AI Box PostgreSQL、SecretStore，以及 AI Box-owned Original FileStore（適用時）掌握。
- Enterprise Source（Google Drive、NAS / SMB、ERP / CRM 等）仍是其原始業務資料的 Source of Truth。
- Dify、Parser、Chunker、Embedding、Vector / Keyword Index、Queue、Workflow Run、Runtime Log 等屬可替換 Runtime / Derived State。
- Runtime / Provider / Source Object ID 只能作 Mapping，不作 AI Box Stable ID。
- Product Disaster Recovery 不得只依賴 Derived Runtime Backup；必須存在可驗證 Rebuild / Rebind Path。
- 第三方 License / Distribution / Hosting Constraint 改變時，可以改 Runtime / Topology，不改 AI Box Product Contract。

## 2. AI Box 正式 Product State

AI Box 至少掌握目前已進產品的：

```text
Tenant / Deployment / Instance Stable Identity
User / Identity Link / Tenant Membership / Department / Role
Knowledge Base / Source / Document / Document Version
Knowledge ACL / Permission Scope
Source Object Mapping / Sync State / Freshness / Health
AI Box-owned Uploaded Original File metadata
Runtime Mapping / Runtime Generation / Product Readiness
Conversation / Message
Historical Message Citation / Answer Status
Provider / Endpoint Configuration Metadata
Event / Audit / Alert
Backup / Restore / Update / Health Product State
Secret / Credential Reference
```

Tenant-owned Reference 必須符合 `docs/CORE_DATA_MODEL.md` 的 Tenant-bound Relational Integrity。

## 3. Original / External Source Boundary

### Manual Upload

```text
AI Box Original FileStore
= authoritative original
```

Parser / Dify 內部 upload、temporary extraction、segment text、embedding、index 都是 Derived Copy。

### External Source

Google Drive、NAS / SMB 等原始內容仍由來源系統持有。AI Box 保存：

```text
source_id
external object mapping
source version / modified time
sync / reconcile state
ACL mapping
freshness / health
Document / Version mapping
```

來源失聯或 Credential Failure 不得被誤判成大量 Confirmed Delete。

## 4. Runtime Mapping

第三方 ID 只透過 Mapping 使用：

```text
AI Box stable product object
→ runtime_mapping_id
→ runtime_generation_id
→ runtime object ids
```

### Runtime Binding

AI Box 以 `knowledge_runtime_bindings` 保存 Tenant / KnowledgeBase scoped active Runtime
target：

```text
binding_id
tenant_id
knowledge_base_id
runtime_type
runtime_generation_id
runtime_dataset_id
credential_ref
status = PROVISIONING / ACTIVE / FAILED / RETIRED
last_validated_at
last_error
```

只有完整且已驗證的 `ACTIVE` binding 可供 background ingestion 解析。Binding resolver
只查 AI Box Product DB + SecretStore reference，不從 Dify list 猜 dataset、不把 global
environment variable 當唯一 SOT，也不把 secret plaintext 放入 Queue payload。

`credential_ref` 必須透過 Tenant-safe DB relation 指向同 Tenant SecretStore record。
同一 Tenant / KnowledgeBase / Runtime Type 最多一個 `ACTIVE` binding。Runtime generation
replacement 建立新 binding / derived dataset，原子 retire 舊 binding；binding promotion
本身不宣告 DocumentVersion `READY`。

### Document Runtime Mapping

Enterprise Knowledge 的建議最小 Mapping：

```text
mapping_id
tenant_id
knowledge_base_id
document_version_id
runtime_type
runtime_generation_id
runtime_dataset_id
runtime_document_id
status
last_validated_at
last_error
```

同一個 `runtime_generation_id` 可包含多個 DocumentVersion mapping；Runtime Generation
Replacement 正是用同一 generation 重建一組 active DocumentVersions。單一 remote
object 的唯一 identity 是 `tenant_id + runtime_type + runtime_dataset_id +
runtime_document_id`，不是 generation ID 本身。

最小狀態：

```text
BUILDING
READY
FAILED
RETIRED
```

任何終端使用者 / Chat Retrieval 只允許使用目前 Product State 指向的 `READY` Runtime
Mapping。FAILED、舊 Version、舊 Generation、abandoned runtime object 即使仍存在於第三方
Runtime，也不得進 Candidate Set。

唯一例外是 Product readiness activation probe：它可在 Product DB 確認 active Membership +
matching ACL + current Runtime Binding 後，以只含單一 `BUILDING` mapping ID 的 candidate
scope 呼叫 Retrieval Runtime，驗證該 mapping 是否能安全檢索並映射 Citation Evidence。
candidate scope 不得進一般 PermissionScope、ContextBuilder、Answer Workflow 或任何使用者
回應；probe 成功也必須經 Product DB atomic promotion 後，該 mapping 才能供正式 Retrieval。

Manual Upload creator cleanup 先以 Product Document `ACTIVE → DELETING` 與 clear active pointer
立即退出普通 PermissionScope，再以 durable job 呼叫 Runtime official DELETE；Derived cleanup
不是 Authorization Gate。Worker 必須等待 in-flight `BUILDING` mapping 結束、以 exact historical
Runtime Binding 清理所有 persisted remote document，最後才把 mapping `RETIRED` 與 Document
`DELETED` 原子提交。Remote 404 只在 retirement 視為 idempotent success。

## 5. Citation Evidence Mapping

Runtime Segment 與產品 Evidence locator 使用薄 Mapping，不建立第二套 AI Box Chunk Store：

```text
runtime_mapping_id
runtime_segment_id
locator_json
content_hash
```

`locator_json` 可描述：

```text
PDF   → page / optional bbox
PPTX  → slide
XLSX  → sheet / row / column range
DOCX  → heading / section / optional page
```

Runtime Segment ID 可隨 Runtime Generation 重建而改變。

Historical Citation 必須在 Assistant Message 產生時保存 Product-level snapshot，例如：`document_id / document_version_id / source_id / locator / freshness/version metadata`，不能依賴舊 Dify Segment 永久存在。

### Existing Connector Runtime Reconciliation

若 Google Drive 或 NAS / SMB 的既有 active `DocumentVersion` 仍為 `READY`，但唯一
`READY` Runtime Mapping 指向已 `RETIRED` generation，普通 unchanged sync 不得藉由
重寫 Source cursor、建立新 DocumentVersion 或直接更新 mapping ID 來繞過安全邊界。允許的
最小恢復路徑是獨立、顯式授權的一次性 reconciliation：

```text
read-only exact inventory
→ bind tenant / deployment / knowledge base / source / sync cursor / active binding
→ fingerprint active Connector + Runtime credential metadata
→ fingerprint existing source item + DocumentVersion + ACL + citation evidence
→ re-read immutable source bytes
→ normalize + ingest into current ACTIVE generation
→ authorized retrieval + citation probe
→ atomic READY mapping promotion and previous mapping retirement
```

此路徑只重建 Derived Runtime Mapping。它不得改動 Source cursor / sync generation、
`KnowledgeSourceItem`、Document / active DocumentVersion、`active_from`、ACL、Credential
或 Runtime Binding；來源版本、cursor、scope、binding 或 content hash 在執行期間漂移時
必須 fail closed，保留原 mapping。相同盤點在目標 generation 已 `READY` 時為零 Runtime
write 的冪等成功。這不是一般 Connector sync 的隱含副作用，也不能把 retired generation
重新納入 PermissionScope。

同一 operation 的 fingerprint 必須在部分成功後保持穩定：它綁定原 retired-generation
mapping／citation authority與 current target，不把合法 promotion 後的 `READY` 狀態當成新授權。
Source 範圍 advisory lock 由獨立 PostgreSQL 實體連線持有到整批完成，不能依賴會在 internal
commit 後回 pool 的 ORM Session connection。

Mapping promotion與operation completion Event分屬兩次持久化時，completion ACK失敗不得讓
後續重跑靜默採用 READY。只有同一operation的exact STARTED Event、仍一致的target READY／
原authority／ACL／binding／credential狀態可以只補exact COMPLETED Event；無provenance、其他
operation或重複Event一律fail closed，且不得重新下載或寫入Runtime。

## 6. Knowledge Ingestion Runtime

正式產品鏈：

```text
Original Upload / External Source
→ AI Box Document / Version / ACL / Source Mapping
→ mature Evidence Normalizer
→ EvidenceChunk(text + locator)
→ approved Retrieval Runtime ingest
→ runtime segment ↔ evidence locator mapping
→ Product-DB candidate authorization
→ bounded retrieval + citation-integrity validation
→ atomic promote Product Active Version / READY Mapping
```

若 worker 在 remote document / CitationEvidenceMapping 已持久化後中斷，durable state 仍是
`BUILDING`。Recovery 必須由 immutable Original 重做 deterministic normalization，重新驗證
persisted evidence、ACL、current binding 與 retrieval/citation probe；不得把 Queue redelivery 或
存在 remote ID 直接視為 Product `READY`。

AI Box 不 Own：

```text
chunk algorithm internals
embedding records
vector records
keyword index internals
runtime index version tables
```

目前 Parser / Chunk 能力優先由成熟元件提供；Technical BOM 定義實際版本與 profile。

## 7. Secure Retrieval / Answer Runtime

正式安全路徑：

```text
Question
→ AI Box Identity / Membership
→ AI Box PermissionScope
→ active DocumentVersions
→ READY RuntimeMappings
→ approved metadata-filtered Retrieval Runtime
→ AI Box ContextBuilder
→ authorized Evidence labels
→ approved Answer Workflow / Model Runtime
→ Response Contract Validation
→ Citation Integrity / Answer Status
→ AI Box Assistant Message / Message Citations
```

規則：

- 無權內容不得進 Retrieval Candidate / Reranker / LLM Context。
- Dify / Model Runtime 不具有 AI Box Authorization Authority。
- LLM 只能選擇本次已授權 Evidence label，不能創造 Document ID / Page / Slide / Sheet locator。
- `DENIED` / `NO_SOURCE` / `UNVERIFIED` 等產品結果由 AI Box deterministic logic 決定。
- 第一個普通 Query以單一 KnowledgeBase / current active dataset執行，不把不同dataset score直接
  當作可比較的Product ranking。Cross-KnowledgeBase retrieval需另經Evaluation / Review。
- Product DB transaction不跨外部 Runtime I/O；回傳後重新計算current PermissionScope，並以Product
  READY mapping、exact runtime document、CitationEvidenceMapping segment與content hash逐筆驗證。
- Request-local ContextBuilder只產生bounded `E#` context；Runtime / ACL internal ID與retrieved text
  不成為新的長期Product table或ordinary log payload。
- Answer Workflow只接收bounded question、formatted authorized Evidence與optional conversation context；
  strict output只允許answer text、used `E#`與insufficient flag。Model call不跨Product DB transaction，
  回傳後用新snapshot重算current PermissionScope並重驗selected mapping / version / segment / locator /
  content hash，才可建立request-local citation selection。
- Request-local backend Evidence可暫存Runtime mapping / segment ID與原始content hash供model-call後
  integrity recheck，但這些internal ID不進model context、public response、Message content或Historical
  Citation snapshot，也不建立第二套長期Evidence Store。

## 8. Dify Boundary

Dify 是目前核准的可替換 AI / Retrieval Runtime，不作 Tenant、RBAC、Secret、Knowledge ACL、Conversation、Historical Citation 或 Product Audit SOT。

Dedicated 基線：

```text
1 customer / tenant
→ dedicated AI Box deployment
→ dedicated Dify runtime / workspace
```

SaaS 的 Shared Dify 使用方式必須獨立通過 License、Hosting、Multi-tenant、Security / Isolation Review；未通過前採 per-tenant boundary 或替代 Runtime。

### Normal Runtime Adapter

正常業務路徑只使用正式 Service API / stable runtime API，例如：

```text
Dataset / Document / Segment
Metadata
Retrieval
Workflow Run
Status
```

AI Box User 永遠不取得 Dify Service / App Token。

### Runtime Bootstrap Adapter

Workspace / App DSL import、Plugin dependency、Model Credential、API Token、Dataset provisioning 等低頻安裝 / 重建操作集中在 `DifyRuntimeBootstrapAdapter` 或等價 Installer Boundary。

能用正式 Workspace OpenAPI / Service API 的操作優先使用正式 API；只有 Dify 目前未提供正式 OpenAPI 的必要項目才允許受控的版本耦合方式，且必須由 exact-version compatibility test 包住。

Dify 1.17.0 dataset 建立與 metadata 優先走正式 Service API；第一個 Dataset Service API
token 因沒有 Service API bootstrap path，才允許 exact-version Console boundary。該 token
實際是 workspace / tenant scoped backend credential，只能保存於 AI Box SecretStore，
不得發給 user、不得當 Dataset ACL，Shared SaaS Dify 仍須另行 License / Isolation Review。

`V1-INTEGRATED-DELIVERY` 的 fresh deployment 會先由 root-only deployment environment
產生 Dify owner password，再由 one-shot installer 自動完成 owner initialize／exact login 與
Dataset Service token reconciliation。Owner password只存在於 root-only environment及受審核的
installer／dedicated worker邊界，不進 Product DB、Web、Queue、Event或普通Log；客戶不登入 Dify，
也不複製 Dataset／App token。Dataset Service token則由 AI Box同 Tenant SecretStore持有，Dify
只保留其Runtime copy。

Reconciliation 必須先驗 exact Tenant／Deployment identity，以bounded read-only readiness等待Dify setup
endpoint可判讀；只重試`UNAVAILABLE`，schema drift立即停止。進入 mutation transaction後先取得全域Dify
bootstrap advisory lock，再鎖定exact Tenant／Deployment，並拒絕其他Tenant的active Dataset credential或
`PROVISIONING`／`ACTIVE` Dify Knowledge／Answer binding；歷史`FAILED`／`RETIRED`不阻擋。

隨後以唯一 active Product secret和唯一remote token做 constant-time比對。只有Product=0／Remote=0可
mint exactly once；Product=0／
Remote=1只可 adopt existing token。Product=1／Remote=0、值不一致、多筆或不明狀態一律 fail closed，
不得自動 rotation／replacement。Owner setup或token mint遇 ambiguous write時不得 blind retry；只有
同一 attempt的 exact login或read-only inventory能證明postcondition。首次adopt的SecretStore row與
去敏 Event須同 transaction commit；重跑與服務重啟必須維持同一Product secret及remote token。
此生命週期不新增第二套bootstrap state table、credential platform或long-running daemon。

Knowledge Runtime reconciliation 是同一 `V1-INTEGRATED-DELIVERY` 邊界的下一個小切片。Operator只接受
caller明確提供的Tenant／Deployment／Knowledge Base，並從AI Box同Tenant SecretStore解析唯一active
`DIFY_DATASET_SERVICE_TOKEN`；它不接受owner password、token、credential reference、generation或Dataset ID。
狀態語意固定為：

```text
ABSENT       → Product先commit PROVISIONING → Dify deterministic provision → ACTIVE
PROVISIONING → 使用同一binding與generation恢復 → ACTIVE
ACTIVE       → Dataset及AI Box mapping metadata純GET驗證，Product與Dify均不寫入
```

同一Dify workspace沿用owner bootstrap的全域advisory lock及cross-Tenant ownership fence；相同Knowledge Base
的併發reconcile只能共用一個candidate generation。任何remote失敗或不確定結果都保留`PROVISIONING`以供
同generation重跑，不自動標記`FAILED`、不建立第二generation。`ACTIVE` drift不在此路徑自動replacement，仍由
既有明確綁定舊fingerprint的rebuild operator處理。本切片不修改Document、DocumentVersion、Runtime Mapping、
Citation或Answer Runtime，也不登入Dify Console或mint Dataset token。

Dify 1.17.0 Answer Workflow正式runtime path使用App-scoped Service API token；App token由token
直接解析App，和Dataset token是不同credential scope。DSL import、publish與App API key建立沒有
可供普通request使用的Service API bootstrap contract，必須封裝在exact-version Console
compatibility / Operator boundary，不得在Query時呼叫。

目前 Dify `1.17.0` exact-version Answer installer 只使用 pinned source 已確認的 Console API：

```text
GET  /console/api/workspaces/current/default-model?model_type=llm
GET  /console/api/workspaces/current/model-providers/{provider}/models
GET  /console/api/apps
POST /console/api/apps/imports
GET  /console/api/apps/{app_id}/workflows/publish
POST /console/api/apps/{app_id}/workflows/publish
GET  /console/api/apps/{app_id}/api-keys
POST /console/api/apps/{app_id}/api-keys
DELETE /console/api/apps/{app_id}/api-keys/{api_key_id}
```

Installer 只讀取已由操作員在 Dify 核准並設為 default 的 active LLM；該 model 必須宣告
`structured-output`。Installer 不建立、不修改也不輸出 Provider Credential。已成功解析的「尚未設定、
inactive 或不支援 structured output」才回 `MODEL_PROVIDER_CONFIGURATION_REQUIRED`；response envelope／欄位
型別不符合 pinned `1.17.0` contract 時回 `INVALID_RESPONSE`，不得誤導操作員修改 Provider。

Answer DSL 固定為 `Start → LLM structured output → End`，只接受 `question / evidence_context /
optional conversation_context`，不含 Knowledge Retrieval、Agent、Tool、HTTP 或 Code node。每次 Product
`runtime_generation_id` 都建立獨立的 App logical identity；名稱與 managed description 同時綁定該 generation
及 rendered DSL SHA-256。正常執行只允許從「寫入前零個 exact generation App」開始 import，絕不認領或重用
執行前已存在的同名 App，因此 Dify UI 修改過的舊 Workflow 不會被 metadata marker 誤認為相同 DSL。只有本次
unique generation import 發生 ambiguous write 時，才能以寫入前零個、寫入後恰好一個 exact App 對帳；publish
與 token mint 同樣不能 blind retry。這是受控 generation replacement，不宣稱名稱／description 是 Workflow
內容的 semantic proof。

Provisioning 使用 generation replacement：新 `PROVISIONING` binding 完成 dedicated App token 保存、正式
Service API direct probe 與既有 Product `AnswerWorkflowOutput` validation 後，才透過同一 Product DB transaction
啟用新 binding 並 retire 舊 `ACTIVE` binding。舊 binding 在此前保持可用；失敗 generation 不得取代它。
新 generation 必須在第一次 remote mutation 前，以同一 Product transaction 保存 `PROVISIONING` binding 與
`runtime.answer.generation.authorized` Event；Event 精確綁定 deployment、binding、generation、pinned runtime
version、版控 DSL artifact 與 rendered DSL SHA-256，不得保存 model credential、App token 或客戶內容。程序中斷後，
只有 exactly one 同 Tenant `PROVISIONING`、exactly one 匹配 authorization Event，且目前 rendered DSL digest
完全相同時，才可恢復同一 generation；legacy／malformed marker、digest drift、多於一個 `PROVISIONING` 或
active Answer token inventory 不吻合均 fail closed，不得另開 generation 或認領任意 Dify App。

Answer reconcile 在任何新建或恢復 mutation 前，另要求 Product DB 存在 exactly one active
`DIFY_MODEL_PROVIDER_CREDENTIAL`、沒有 active candidate、最近 model-provider operation 為 succeeded，並要求
exactly one 同 Tenant `DIFY_DATASET_SERVICE_TOKEN`作 dedicated Dify workspace ownership proof。它不解密 Provider
API Key；Dify configured default model與structured-output讀取仍只是runtime-side postcondition。失敗狀態或 token retirement
若無法完成，Operator 必須回 `ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE`，不得只輸出原始失敗而隱藏
殘留狀態。Operator receipt 為 closed schema，不含 Tenant／Deployment／App／Workflow／token／provider/model identity。

恢復 remote partial state只允許 deterministic generation object：零或一個 exact App、零或一個 published Workflow，
以及零或一個 App key。Product尚無credential時可建立缺少的object或採用exact sole key；Product已有credential時，
remote必須只有一個key且以constant-time比對相同，絕不mint replacement。remote／commit狀態不確定時保留
`PROVISIONING`與既有credential，回`ANSWER_RUNTIME_RECONCILIATION_INCOMPLETE`或
`ANSWER_RUNTIME_ACTIVATION_UNCONFIRMED`供下次同generation read-reconcile。activation readback只有exact ACTIVE
identity才可再做一次direct validation並視為完成；任何drift皆fail closed。

App token lifecycle 必須同 generation 閉合。Installer 保留本次 mint 的 exact App key ID；activation 前失敗時，
先以 key ID 加記憶體中的 token 做 constant-time exact match，再 DELETE 並以 key list 查證不存在，之後才能在同一
Product transaction 將 candidate secret 設為 `RETIRED`、binding 設為 `FAILED`。撤銷不確定時保留
`PROVISIONING`／active secret 作 fail-closed marker，回 `ANSWER_RUNTIME_FAILURE_ACCOUNTING_INCOMPLETE`，不得
第二次猜測刪除。成功 replacement 在新 binding 已 `ACTIVE`、舊 binding 已 `RETIRED` 後，以同樣 exact match
撤銷舊 Dify App key，再 retire 舊 Product secret；若 post-activation retirement 不完整，新 binding 維持
`ACTIVE`、舊 Product secret 維持 `ACTIVE` 供下一次 preflight 阻擋，並回
`ANSWER_RUNTIME_POST_ACTIVATION_RETIREMENT_INCOMPLETE`。不得刪除 App 或任何不相符的 key。

## 9. Dify Workflow / Conversation Boundary

AI Box Own Conversation / Message。Dify Answer Workflow 應以 stateless execution 為主：

```text
AI Box Conversation / Message
→ authorized evidence_context
→ Dify Workflow Run
→ structured output
→ AI Box Assistant Message
```

AI Box Product DB 的 owner-only Conversation、ordered User / Assistant Message、deterministic
Answer Status 與 Historical Citation snapshot 是 Authoritative State。Dify run / conversation ID、
retrieved chunk text、Runtime Segment ID 與 raw provider payload 不進這三張 Product table。

正式Answer execution由Tenant-scoped `answer_runtime_bindings`保存generation、Dify App / exact
published Workflow mapping與同Tenant App-token `credential_ref`。它和Knowledge Runtime Binding
分離；Workflow只接收AI Box建好的request-local authorized context，不接收dataset / mapping / ACL
控制權。Blocking response只把成功`data.outputs`交給Product validator；Dify Task / Run / EndUser ID
仍是Derived runtime data。

Dify Workflow / Node execution logs 是短期 Runtime Debug Data，可以依產品政策清理。清理或重建 Dify 不得破壞 AI Box 歷史 Conversation / Citation。

AI Box-managed Knowledge Runtime Object 不得由一般操作員在 Dify Console 任意 Reprocess 成為新的 Product SOT；正式 Reprocess 由 AI Box Original / External Source 建立新 DocumentVersion 與新 Runtime Mapping。

## 10. Background Runtime

AI Box 不把某一 Queue / Broker 寫成永久產品 SOT。

- Sprint 0 / 沒有真實 async product job 時，不需要為未來可能需求提前部署 AI Box Broker / Worker。
- Manual Upload Evidence normalization / Runtime ingest 已形成第一個真實需求，並依 Build /
  Adopt / Extend Recon 啟用 Technical BOM 指定的最小 Queue / Worker Runtime。
- Connector Sync、Backup Orchestration 等新 workload 進入時，仍須各自定義 scheduling /
  cancellation / reconciliation，不直接借用 Queue state 作 Product state。
- Job 的持久 Product State / Source Sync State 必須在 PostgreSQL；第三方 Task ID / Queue Key 只作 Runtime Mapping。

Dify 自己內部使用 Redis / Celery 等屬 Dify Runtime implementation detail，不因此成為 AI Box Product Component Contract。

## 11. SecretStore

所有正式 Credential 由 AI Box SecretStore / approved Secret Backend 管理。

AI Box SecretStore 是真正 Provider Credential Source of Truth。Dify 只保存可重新綁定的 Runtime Secret Copy。
目前 Dify Model Provider 的 Product custody secret type 是 `DIFY_MODEL_PROVIDER_CREDENTIAL`；它和
Knowledge Runtime 的 `DIFY_DATASET_SERVICE_TOKEN`、Answer Runtime 的
`DIFY_ANSWER_APP_SERVICE_TOKEN` 是三個獨立 purpose，不能把 Dataset/App token 當成 Model Provider
credential，也不能從 Dify `encrypted_config` 反向建立 Product SOT。

初次 adopt 必須先 commit SecretStore 才能寫 Dify；rebind 只讀同 Tenant SecretStore envelope，再經
exact-version Dify bootstrap adapter 建立或更新具有 deterministic non-secret name 的 runtime copy。
AI Box Admin API／Console 是標準部署的設定入口：它只管理 Product configuration 與 operation request，
不直接持有 Dify Console Credential。寫入先保存同 Tenant candidate reference，dedicated serial worker 才能
讀取 candidate plaintext、操作 Dify derived copy、驗證 postcondition，並在成功後原子更新 active SecretStore
內容；失敗時保留 last-known-good active secret。Queue payload 與 Product Event 只含 stable IDs、action、
result 與 bounded reason code。
Dify create／switch／default-model write timeout / 5xx 只允許可證明 postcondition 的 read reconciliation；
credential update 無法從安全 read surface 證明新值已落盤時必須 fail closed。所有 ambiguous write 均不得
blind retry 或猜測刪除其他 credential。Runtime validation 只使用 provider 自身的 credential validate、current
credential、default model、model active 與 structured-output capability，不得要求既有 Answer Runtime Binding；
失敗時保留 SecretStore SOT，將 runtime rebind 視為 incomplete。

第三方 Runtime 中的 Model Credential、API Token 等是可重新綁定的 Runtime Secret Copy，不是唯一 Secret SOT。Restore / Runtime Rebuild 必須存在 Credential Rebind Path。

Knowledge / Answer Runtime Binding 各自的 `credential_ref` 是Authoritative Product mapping；
Dataset token與App token不得因同一Dify workspace而共用。token plaintext只在backend adapter
construction時短暫解析。Queue、Event、普通Log / Error、API response不得包含token或Console
session material。

Master / KEK Material 不得與 Ciphertext 一起明文存於 Application PostgreSQL。

## 12. Backup / Restore / Runtime Replacement

Authoritative Restore 優先保護：

```text
AI Box Product PostgreSQL
Identity / Keycloak security state
AI Box-owned Original FileStore
Secret ciphertext / metadata + recovery / rebind path
Release / Runtime Manifest
```

External Source 原檔依來源系統恢復；AI Box 恢復 mapping / sync / ACL state。

Derived Runtime 可有 Accelerator Backup，但災難恢復必須能：

```text
empty / replacement runtime
→ pinned runtime profile
→ plugin / workflow artifacts
→ credential rebind
→ replacement Runtime Binding / dataset provisioning
→ rebuild active DocumentVersions
→ ACL negative / positive regression
→ citation mapping validation
→ READY
```

普通 patch / minor 可以使用 upstream migration + smoke / ACL regression；重大版本、Vector backend、安全邊界變更或不可靠 Migration 可採 Runtime Generation Replacement。

### 12.1 Stale Knowledge Runtime Binding 的最小修復

當 Product DB 的唯一 `ACTIVE` Dify Knowledge Runtime Binding 同時出現「保存的 Dataset
Service credential 對舊 dataset 回 `UNAUTHORIZED`」及「目前 Dify Dataset Service credential
對同一舊 dataset 回 `NOT_FOUND`」時，可使用受控 generation replacement operator。operator
必須綁定 exact Tenant／Deployment／Knowledge Base 與原 binding fingerprint，建立 deterministic
replacement dataset，直接驗證後再透過 `RuntimeBindingService.activate()` 原子切換；不能用 manual
SQL，也不能修改 Document、active DocumentVersion、Runtime Mapping 或 Citation Evidence Mapping。

不確定的 remote write 保留 `PROVISIONING` 供同 generation reconcile；確定失敗才標 `FAILED`，原
binding 在 replacement 驗證完成前保持 `ACTIVE`。相同命令重跑必須驗證已切換的 replacement 後
idempotent PASS。這是 Derived Runtime 修復，不是 Product 資料 migration，也不會把舊 mapping
偽裝成新 generation。

Dataset Service credential replacement只屬於上述已審查的stale-binding rebuild，不是Integrated
Bootstrap的自動rotation。replacement成功時，新binding與新Dataset credential保持`ACTIVE`，舊binding
與已失去所有Product非終態正式引用的舊Dataset credential必須在同一Product transaction改為`RETIRED`；
任一額外`ACTIVE` Dataset credential或其他非終態正式引用都fail closed。對已完成binding切換、但舊
credential仍為`ACTIVE`的歷史狀態，同一operator只能先唯讀驗證現有replacement Dataset，再收斂Product
credential metadata，不呼叫Dify mutation。最終authority仍是same-Tenant exactly one `ACTIVE`
`DIFY_DATASET_SERVICE_TOKEN`；不得修改Integrated Bootstrap去容忍多筆。

## 13. Runtime Log / Retention

Runtime 詳細 log、Workflow run、node trace、retrieval debug evidence 是 Derived / Debug Data，依較短 Retention 管理，避免形成額外敏感資料倉庫。

AI Box Conversation / Message、Historical Citation、Permission / Security Event 依正式 Product Retention 管理。

## 14. Adapter Boundary

Adapter 只在有真實替換 /隔離需求時建立，不為抽象而抽象。可能包括：

```text
KnowledgeRuntimeAdapter
DifyRuntimeBootstrapAdapter
AnswerWorkflowAdapter
EvidenceNormalizer
KnowledgeSourceAdapter
StorageAdapter
ModelProviderAdapter
IdentityProviderAdapter
NotificationProviderAdapter
BusinessConnectorAdapter
```

Provider-specific SDK Type / Payload 不得滲透成核心 Product Schema。

## 15. 正式摘要

1. AI Box Own Product State；第三方 Runtime Own execution internals。
2. Original / External Source、Stable Product IDs、ACL、Conversation、Historical Citation、Audit、Secret Recovery 不交給 Dify。
3. Chunk / Embedding / Vector / Runtime Log 是 Derived State。
4. Secure Retrieval 使用 AI Box PermissionScope → READY RuntimeMappings → metadata-filtered runtime retrieval。
5. Dify 可以負責 segment/index/retrieval/workflow execution，但不成為 Authorization / Product SOT。
6. Queue / Broker 是可替換 Runtime，只有出現真實 async product job 後才加入；Manual
   Upload ingestion 已滿足此條件，實際選型只在 Technical BOM 固定。
7. Knowledge / Answer Runtime Binding 由Product DB + 各自SecretStore reference決定；Dify list /
   token scope / environment variable都不取代它，Dataset與App token不混用。
8. Runtime 必須能升級、替換或重建，而不迫使客戶重建 AI Box Stable Product State。
