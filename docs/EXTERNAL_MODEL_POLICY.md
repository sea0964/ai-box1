# 外部模型與資料處理政策

本文件定義 AI Box 對外部 Model Provider / Endpoint / Optional Router 的 Trust、Permission、Secret、Context 與 Response Contract。Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與目前 Release Gate 為準。

Enterprise Knowledge Core 預設採 BYOK；進階 DLP、Local Model、複雜 Router、ERP / CRM Tool Action 只有在對應 Roadmap /客戶需求進產品時才實作。

## 1. 兩個不同的安全問題

產品必須分開：

1. **Provider Trust / External Processing Policy**：企業核准哪些 Model Provider / Endpoint 可以處理其授權資料。
2. **User Access Policy**：AI Box 決定企業內部哪些 User 可以取得哪些資料。

企業核准某 Model Endpoint，不代表企業內所有 User 都能把所有資料送給它。

## 2. BYOK Baseline

外部模型設定至少可表達：

```text
provider_config_id
tenant_id
provider_type
base_url
credential_ref
model_ref
enabled
capability_metadata
policy_version
origin
eligible_tw_gov
processing_region
storage_region
dr_region
evidence_version
evidence_ref
evidence_verified_at
provider_ownership_evidence_ref
provider_ownership_assessment
collaborator_ownership_evidence_refs
collaborator_ownership_assessment
system_log_audit_evidence_ref
cloud_sla_evidence_ref
rpo_evidence_ref
data_use_terms_evidence_ref
```

- API Key / Token 只由 SecretStore 管理。
- `base_url` 可以是原廠 Endpoint 或企業自己管理的 Router。
- `model_ref` / alias 不是 AI Box Stable Product ID。
- Provider-specific parameter 留在 Provider / Model binding，不散落進 Product Domain。
- Compliance metadata 是特定 authority / evidence version 的 Product evidence，不是永久 vendor allowlist；規則見 `docs/TW_GOV_COMPLIANCE_PROFILE_POLICY.md`。

第一版不要求 AI Box 自動決定哪一家模型最好，也不自建複雜 Multi-model Router。

## 3. Optional External Model Router

需要 Multi-provider、Failover、API Key Pool、Quota、Cost Routing、Alias 時，可以接成熟外部 Router，例如 LiteLLM 或其他通過 Review 的方案。

```text
AI Box / Approved Runtime
→ Enterprise-approved Endpoint
→ optional Router
→ Provider / Local Model
```

Router 不作 AI Box Tenant、Permission、Conversation、Audit 或 Secret SOT。

## 4. AI Box 不重做 Router

AI Box Own：

```text
Provider / Endpoint Configuration Metadata
SecretStore / credential_ref
Tenant / User Permission
Authorized Context construction
Model Binding / Compatibility Metadata
Response Contract validation
Citation Integrity / Answer Status handoff
Necessary Usage / Audit Metadata
```

優先交給成熟 Router：

```text
Multi-provider load balancing
Failover chain
API key pool
provider weights
cost-based routing
token resale / recharge
complex alias routing
```

## 5. Enterprise Knowledge Model Flow

Enterprise Knowledge Core 正式路徑：

```text
User Question
→ AI Box Identity / PermissionScope
→ authorized Retrieval candidates only
→ AI Box ContextBuilder
→ Data Protection Hook (Standard = pass-through)
→ approved Answer Workflow / Model Runtime
→ structured response
→ Response Contract Validator
→ Citation Integrity / Answer Decision
→ User
```

**不需要把 `Context Permission Filter`、`Data Protection Hook`、`Output Guard` 各自實作成獨立 microservice。** v1 可作 Gateway / AnswerService 內的清楚 Product Contract stage。

第一個Dify Answer adapter使用Tenant-scoped `answer_runtime_bindings`解析exact runtime generation、
App與published Workflow。App Service API token由binding的同Tenant SecretStore `credential_ref`
取得，和Knowledge Dataset token分離；Provider credential仍是另一個Secret / runtime rebind concern，
不能把App token誤當Model credential或Provider Trust設定。

一般answer path只使用`POST /v1/workflows/{workflow_id}/run` blocking Service API。DSL import、
publish、Provider credential binding與App token issuance需要pinned Dify Console session / RBAC，只能
存在於受控Bootstrap / Operator boundary。Console credential、Provider key與token plaintext不進
Prompt、Workflow DSL、Product API、Message、Event或普通Log。

## 6. Permission before Model

使用者沒有權限取得的內容，不得放入 Model Request Context。

不能：

```text
send full sensitive record to LLM
→ prompt says "do not reveal salary"
```

必須：

```text
AI Box PermissionScope / field or evidence scope
→ only authorized context
→ model
```

因此 Output validation 不取代前置 Permission。

## 7. ContextBuilder

Enterprise Knowledge ContextBuilder 接收已授權 Retrieval Result，只做必要 deterministic work：

```text
mapping validation
duplicate removal
Top K / context budget
request-local Evidence labels
prompt-safe formatting
```

Model 不需要看到 `tenant_id / runtime_mapping_id / dataset_id / segment_id / ACL rule` 等控制 metadata。

## 8. Data Protection Hook

第一版保留可插拔 Hook，但預設 `STANDARD` 模式為 pass-through。

未來需要時可加入：

```text
Local DLP
PII Detection
Classification
Mask / Redact / Block
External DLP / CASB adapter
```

建議 contract：

```text
Input:
- tenant / user context
- resource / source metadata
- authorized content
- destination endpoint / model

Output:
- ALLOW / MASK / REDACT / BLOCK / REVIEW
- transformed_content
- classification / matched_rules
- policy_version / reason
```

v1 不因保留 Hook 就提前建立完整 DLP Platform。

## 9. Response Contract Validator

Enterprise Knowledge v1 的最小 post-model guard：

- 嚴格驗證 Workflow / Model 回傳只有bounded non-empty `answer_text`、unique `E#`
  `used_evidence_ids`與strict boolean `insufficient_evidence`；只有後者為`true`才允許空引用，
  並由AI Box重新核對權限後固定回`NO_SOURCE`與零Citation；extra field一律拒絕。
- 解析失敗不得假裝 `ANSWERED`。
- Secret / internal control metadata 不應直接回傳。
- Model text 不得自行觸發 Tool / Action Side Effect。
- 將 `used_evidence_ids` 交給 Citation Integrity validation。

不宣稱具備通用 Jailbreak Detection / DLP / PII / Moderation Suite。

## 10. Answer Workflow Structured Output

模型只允許回：

```text
answer_text
used_evidence_ids[]
insufficient_evidence
```

與`insufficient_evidence=false`搭配的empty引用、duplicate、malformed或unknown Evidence label，
以及empty / oversized answer、non-boolean flag、
extra field均為invalid output；由AI Box決定`UNVERIFIED`且不得建立Citation。Workflow technical
failure由AI Box決定`TOOL_FAILED`，不把provider error或raw response帶入Product content / log / Event。

模型不可信地輸出的：

```text
document_id
page / slide / sheet
runtime_segment_id
answer_status
confidence
```

不得直接成為 Product State。

真正 Citation locator 由 AI Box request-local Evidence mapping 回填；Answer Status 由 deterministic Answer Decision 決定。

Model call不得跨Product DB transaction。回傳後要用新snapshot重新核對current PermissionScope、
READY Runtime Mapping、active DocumentVersion、segment、locator與content hash；ACL撤銷為`DENIED`，
其他mapping / evidence漂移為`UNVERIFIED`且不產生Citation。

## 11. Capability Metadata

可保存簡單 capability metadata 做 compatibility check：

```text
text
vision
structured_output
tool_calling
reasoning
embedding
rerank
streaming
context_window
```

這不代表 AI Box 需要智慧 Router。

Enterprise Knowledge Answer Workflow 至少要求目標 Model / Runtime 的 structured output compatibility 已驗證，或有等價可靠 response contract path。

## 12. Model / Router Replaceability

Provider / Model / Router 都必須可：

```text
ADD
ENABLE
DISABLE
REPLACE
REMOVE
COEXIST when needed
```

更換 Model 可以觸發 Evaluation / Configuration Change；不得迫使重建 Tenant、Identity、ACL、Knowledge Metadata、Conversation / Historical Citation。

若 embedding model 是 Retrieval Runtime configuration，變更可能需要 runtime re-index / generation rebuild，但仍不改 Product Stable IDs。

## 13. Runtime Credential Boundary

AI Box SecretStore 是真正 Provider Credential Source of Truth。Dify 只保存可重新綁定的 Runtime Secret Copy。

目前固定版 Dify 1.17.0 的 OpenAI-compatible Model Provider 最小保管契約使用 SecretStore type
`DIFY_MODEL_PROVIDER_CREDENTIAL`。這個 Secret 與 Knowledge Runtime 的
`DIFY_DATASET_SERVICE_TOKEN`、Answer Runtime 的 `DIFY_ANSWER_APP_SERVICE_TOKEN` 三者 purpose 分離，
不得互相替代或共用。

標準部署不要求操作員進入 Dify Console 重複設定。Tenant Admin 可透過 AI Box Admin API／Console
提交 OpenAI-compatible Base URL、Dify 模型 alias（`model_name`）、上游 endpoint 模型路由
（`endpoint_model_name`）、context size、max tokens 與 write-only API Key。`model_name` 是已發布
Answer Workflow 所引用的 Dify alias；`endpoint_model_name` 是送往核准 Endpoint／Router 的模型名稱，
兩者可不同，均不是 AI Box Stable Product ID。首次設定省略上游路由時，以上述 alias 作預設值；
既有 active 配置更新時省略上游路由，沿用 active 路由，不因管理表單或舊客戶端省略欄位而改回 alias。
active alias 改名須在任何 SecretStore 寫入或 Dify mutation 前拒絕（管理 API 409）；不得把已發布
Workflow 的 alias 當成單純 Credential 變更。未來若需改名，須另做可驗證的 Workflow generation
replacement；本切片不實作。API Key 不得回讀；
安全狀態只回傳 `configured`、經 closed schema 驗證的非敏感 endpoint／model metadata、操作狀態與 bounded reason code。初次設定先
commit 同 Tenant `DIFY_MODEL_PROVIDER_CREDENTIAL`；更新則先建立
`DIFY_MODEL_PROVIDER_CREDENTIAL_CANDIDATE`，只有 dedicated model-provider admin worker 完成 Dify validate、
rebind 與 postcondition probe 後才取代 last-known-good active secret。失敗 candidate 不得破壞既有 active
configuration。Queue payload 只保存 Tenant／Deployment／operation／candidate reference，不得包含 endpoint、
model 或 API Key；可保存供 terminal audit 原樣沿用的非敏感 `credential_changed` 布林值。失敗 candidate
只有在最後操作已明確記錄為 `FAILED` 時，才可由 Tenant Admin 經相同 PUT 以新候選取代並重新排程；仍為
`PENDING` 時必須拒絕併發變更，且整個修正過程不得覆蓋 active LKG。修正 PUT 未提交 API Key 時必須沿用
active LKG Key；失敗候選 Key 若需重試，管理員必須明確重新輸入，避免隱式 credential rotation 與 Audit 不一致。

`provision-dify-model-provider-credential.py adopt` 與
`provision-dify-model-provider-credential.py rebind` 保留作安裝、Restore 與 Runtime rebuild 的受控 operator
fallback；`rebind` 直接從同 Tenant SecretStore 讀取既有 envelope，不再次要求輸入 API Key。

在任何 SecretStore 寫入或 Dify mutation 前，Adapter 必須從 Dify 1.17.0 的 provider summary read surface
機械核對 provider、plugin version 與含 package digest 的 `plugin_unique_identifier`。Provider rebind 的驗證只依賴
provider credential validate、exact runtime-copy selection、default model、model active 與 structured-output
capability；不得依賴既有 Answer Runtime Binding。Answer App／Workflow／App token 與 E1 workflow validation
由後續 Answer Runtime provisioner 自己完成，避免 Runtime rebuild 出現循環依賴。

Provider API Key 不允許由 argv、environment variable、暫存明文檔、Git、協作Prompt、普通 Log 或 receipt 傳入。
Base URL、模型名稱、context size 等非敏感設定仍須通過 closed provider-specific schema 驗證；目前
OpenAI-compatible plugin 的 exact-version coupling 僅存在於 Dify bootstrap adapter，不進 Product Domain。

Dify / Router / Runtime 內部保存的 Credential / App API token 是可重新綁定的 Runtime Secret Copy。Runtime rebuild 時可以重新配置；不能讓 Dify DB 成為唯一 Secret Recovery Source。

Runtime Admin Credential 與 Application Credential 分離。主 Gateway／Web／一般 ingestion worker 不得取得
Dify Console 管理員 Credential；只有受限網路、單序列的 model-provider admin worker 可在執行
exact-version bootstrap adapter 時短暫持有。Dify 管理員 Credential 仍是 deployment bootstrap input，
不是 Product Provider Credential SOT。

### 13.1 有限 Runtime Profile（2026-09-30 修訂候選，待 bounded review）

`Plan-Item: DEMO-NAS / V1-INTEGRATED-DELIVERY`。本節只收斂已驗證的 Provider／Answer Runtime 配置，不改 Tenant、ACL、Citation、SecretStore type 或 Product DB Schema；未審通過前不授權 Product coding。

`runtime_profile` 為 closed enum：`STRICT`、`MIMO_OFFICIAL_THINKING_DISABLED`。不得接受任意 extra-body、自由 completion params 或未知 profile。既有 version-1 Provider envelope 原樣讀回為 STRICT，既有八欄位 credential payload 與 STRICT Answer DSL semantic digest 不變。非 STRICT 用 versioned envelope 明確保存 profile，沿既有 SecretStore 作唯一可恢復設定來源，不建立第二份配置 SOT。

非 STRICT admission 必須機械核對以下條件全部成立：`provider == langgenius/openai_api_compatible/openai_api_compatible`、Dify runtime `1.17.0`、plugin version `0.0.66`、package digest `51801b51069b2578c3fcf6d38edc45c45efd8b7ef4fdb25f096bd84d4f95a53d`、`plugin_unique_identifier` 與上述完整 identity 一致、`endpoint_model_name == mimo/mimo-v2.5`。任一不符即拒絕，不接受相似 route 或模型等價推測；`model_name`／Dify alias 不參與此能力判定。它只令 Adapter 加入 `agent_thought_support=supported`、`compatibility_mode=extended`，Answer DSL completion 加入 `enable_thinking=false`。Answer execution adapter 不增加自由參數或額外模型呼叫。

首次配置省略 profile 預設 STRICT；更新省略則沿用 active profile，舊客戶端不得靜默覆寫。profile-only 變更不得同時修改 endpoint、key、alias、endpoint route 或容量。候選仍走 validate／rebind／postcondition／promotion，失敗保留 active LKG。fresh install、rebind、Answer reconcile 與 restore／rebuild 都由同一 envelope 取得 profile；不能靠 Console 手工補值。

精確回復指同 profile、同 Product Provider credential target／active SecretStore reference、endpoint／model／容量／key、同 Answer DSL semantic digest 及 Product 行為，不要求 Derived Dify App／Workflow UUID 不變。profile 改變造成 DSL digest 不同時，沿用已核准 generation replacement guard，不原地改 published Workflow；回復亦走既有 direct validation 與 replacement。只重驗本切片受影響的配置持久化、原 Web 故障題、相鄰正例與 Citation，不將 thinking 設定視為 NAS 語意 RED 的 deterministic 修復。

## 14. Audit / Usage

外部 Model Request 至少可記錄必要 metadata：

```text
tenant_id / user_id
provider_config_id / endpoint_ref
requested model / alias
actual provider/model when available
policy / binding version
conversation_id / trace_id
token usage / cost when available
success / failure
```

不預設保存完整 Prompt / Evidence Context 明文；Secret 永不進普通 Audit。

Dify Workflow Runtime log 使用短期 Runtime Retention，不取代 AI Box Conversation / Message retention。

## 15. Model Replacement Evaluation

對 Enterprise Knowledge 至少驗證：

- Structured Output compatibility。
- 繁體中文品質。
- RAG / Evidence use。
- Citation label behavior。
- No-source / insufficient evidence behavior。
- Latency / Cost。

高影響 Tool / Action Workflow 未來需要更嚴格測試；不因這份長期 Policy 提前加入 Enterprise Knowledge Core。

## 16. Data Protection Modes

概念可保留：

```text
STANDARD
PROTECTED
PRIVATE
```

- STANDARD：企業核准 Endpoint，AI Box 完成 PermissionScope；Data Protection Hook pass-through。
- PROTECTED：加 Local / External DLP / classification。
- PRIVATE：指定資料不得送外部 Model；需要 Local Model 或 deterministic handling 才能處理。

只有實際客戶 / Release 啟用時才產品化完整配置 UI / policy engine。

## 17. 正式摘要

- BYOK 是目前主要模型方向。
- Provider Trust 與 User Permission 分開。
- PermissionScope 在 Model Call 前完成。
- ContextBuilder、Data Protection Hook、Response Validation 可以是同一 Gateway / AnswerService pipeline 的不同 stage，不需要三套獨立服務。
- LLM 不能創造 Citation locator / Answer Status。
- Optional Router 使用成熟外部能力，不自建複雜 Gateway。
- Model / Router / Runtime 可以替換，不改 AI Box Stable Product State。
