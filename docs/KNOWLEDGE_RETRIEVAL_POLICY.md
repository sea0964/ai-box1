# Knowledge Retrieval / Citation / Answer Policy

本文件定義 AI Box Enterprise Knowledge 的 Permission-scoped Retrieval、Context Selection、Citation Integrity、Answer Status、Freshness 與 Evaluation 規則。

## 1. Retrieval Pipeline

正式路徑：

```text
User Question
→ Identity / Tenant / Membership
→ PermissionScope
→ allowed active DocumentVersions
→ current READY RuntimeMappings
→ approved Retrieval Runtime with metadata filter
→ ranked authorized segments only
→ AI Box ContextBuilder
→ request-local Evidence labels
→ approved Answer Workflow / Model Runtime
→ structured response
→ AI Box Citation Integrity / Answer Decision
→ Assistant Message + Historical Citations
```

任何 Query Rewrite、Search、Rerank、Workflow 或 Model Runtime 都不得繞過 AI Box PermissionScope。

## 2. ACL-before-retrieval

正式順序：

```text
User / Tenant / Membership / Role / Department
→ Knowledge ACL / Resource Scope
→ active DocumentVersions
→ READY RuntimeMappings
→ Retrieval Candidate
```

無權 Document / Segment 不得進 Candidate Set、Reranker或 LLM Context。

Runtime / Dify 的 Workspace / Dataset / User permission 不取代 AI Box ACL。

第一個普通 Query 以單一 `knowledge_base_id` 作 resource scope，Tenant / Membership只由 current
AI Box Identity Context決定。Product authorization decision必須先區分：target不存在或cross-Tenant
為 `NOT_FOUND`；same-Tenant active target存在但 current subject沒有matching base或active-document
READ grant為 `DENIED`；至少有matching grant為 `AUTHORIZED`。只有 `AUTHORIZED` 的 READY
allowlist可送 Runtime。`DENIED` 不得因 allowlist同樣為空就被誤標為 `NO_SOURCE`。

Google Drive Source 處於 `AUTH_REQUIRED` 時，AI Box 必須在 Runtime I/O 前從 allowlist 排除其所有 mapping，並在
Runtime I/O 後與模型 I/O 後沿用同一 Product PermissionScope 重新驗證。這是 Source authorization eligibility，
不是 User permission denial：若使用者 ACL 仍有效而只剩被排除的 Drive evidence，決策保持 `AUTHORIZED`、
Runtime／Workflow 均不呼叫，答案為 `NO_SOURCE` 且 Citation 為零；不得建立 `permission.denied` Event。
若仍有其他合法來源，僅以存活 evidence 正常決定答案。`DEGRADED`／一般 `UNAVAILABLE` 的 Last Known Good 規則不變。

## 3. Runtime Metadata Filtering

AI Box 使用 Product-controlled Runtime Mapping 作安全 bridge。

每個可檢索 Runtime Document 至少帶：

```text
aibox_runtime_mapping_id
```

可另外帶：

```text
aibox_document_version_id
aibox_runtime_generation_id
```

每次 Query：

```text
AI Box ACL SQL
→ allowed active DocumentVersions
→ join current READY RuntimeMappings
→ allowed runtime_mapping_ids
→ Retrieval Runtime metadata IN filter
```

FAILED / RETIRED / old generation / abandoned runtime object 不在允許集合，因此即使尚未清理也不得進 Candidate Set。

如果某次 PermissionScope 是空集合，Retrieval 必須返回空結果；不能因 fallback / runtime default 擴張查詢範圍。

更精確地說，`NOT_FOUND / DENIED` 與 `AUTHORIZED + empty allowlist` 都不得呼叫 Runtime；只有最後
一種是 authorized retrieval empty。普通 Query 不讓 Product DB transaction跨外部 Runtime I/O：
initial scope後結束 read transaction，Runtime回傳後用新 Product snapshot重算 PermissionScope。
Race window內被撤銷 ACL、停用 Membership、切換 active version或retire binding的candidate必須移除。

Runtime candidate還必須逐筆符合 initial exact allowlist，以及 current READY mapping、exact runtime
document ID、CitationEvidenceMapping segment與SHA-256 content hash。Filter escape、unknown segment、
wrong runtime document、hash drift或duplicate segment皆屬integrity failure並使整次 request fail
closed；不能只丟掉異常candidate後繼續把其餘資料送模型。

### Product Readiness Activation Probe

上述正式 Query pipeline 只接受 active DocumentVersion + `READY` mapping。背景 readiness
activation 另有一個不可供 Chat 使用的 candidate scope：Product DB 為文件建立者的 active
Membership 重新套用相同 ACL override / inheritance 規則（無effective Source policy時保留此規則），並要求 current Runtime Binding，
只產生單一 `BUILDING` mapping ID。空 candidate scope 不得呼叫 Runtime。

Dedicated NAS ACTIVE Source policy改以完整current-policy managed ACL/provenance授權的active Membership
作deterministic witness（membership_id升冪首筆）；不要求creator存在或獲授權。Tenant、Membership、User
必須ACTIVE，Department／Role亦依現行active及MembershipRole匹配。witness不持久化、不進Audit/API。
managed set缺失／不一致、REVOKED或零eligible witness時scope為空，不呼叫Runtime、不promotion，
沿既有PERMISSION_SCOPE:DENIED及LKG規則；不新增狀態或creator grant。promotion交易重核current policy及
identity，原witness失效但另一合法witness存在不應誤拒；無policy／首次DRAFT的creator行為不變。

Probe 回傳的每個 candidate 都要在進一步處理前驗證：mapping ID 正確、remote document ID
正確、segment 存在於 CitationEvidenceMapping，且 candidate text hash 等於保存的
`content_hash`。至少一個 candidate 通過，並於 promotion transaction 再次核對 ACL / binding，
才能把 mapping / version / active pointer 原子切換成 `READY`。Probe Evidence 不進模型、
ContextBuilder、Conversation 或長期 query trace。

## 4. Retrieval Engine Responsibility

Keyword、Vector、Hybrid Search、Embedding、Optional Rerank 優先交由 approved Retrieval Runtime 完成。

目前 Enterprise Knowledge Core **不自建**：

```text
PostgreSQL FTS RetrievalService
pgvector RetrievalService
RRF HybridMergeStrategy
Embedding store
Custom Context Ranking Engine
```

如果未來 Evaluation、Security、Exact Identifier Recall、Latency 或 Cost 證明目前 Runtime 無法滿足 Product Contract，再依 Build / Adopt / Extend 重新決策。

Exact SKU / Identifier、繁中、表格與中英混合仍是 Evaluation Requirement，不因 Retrieval Engine 外包而降低品質要求。

## 5. ContextBuilder

Retrieval Runtime 回傳已授權的 ranked segments 後，AI Box ContextBuilder 做最小 deterministic 處理：

```text
validate runtime mapping
remove invalid / duplicate candidates
apply Top K / context budget
assign request-local Evidence labels E1 / E2 / ...
format evidence_context
```

不在 v1 提前建立自製 semantic dedup、source weighting、rerank engine 或 adaptive search planner，除非 Evaluation 證明需要。

Context Budget 由 AI Box Product / model binding policy 控制，不把整個 Retrieval Result 無限制塞給 Workflow。

第一個實作限定單一 KnowledgeBase / active dataset，保留該 Runtime result order，不直接比較不同
dataset的score。ContextBuilder只做 exact segment duplicate removal、Top K、bounded character
budget、`E1 / E2 / ...` label與deterministic prompt-safe formatting。超長 Evidence可以明確標示
truncation，但backend仍保存完整request-local Product mapping供後續 Citation Integrity使用。

Formatted context不得包含Tenant / Membership / ACL detail、binding、dataset、generation、mapping、
runtime document或segment ID。Query、retrieved text與formatted context預設不寫普通Log / Event，
也不建立長期retrieval trace或第二份Evidence text SOT。

## 6. Evidence Label Contract

模型只看到 request-local Evidence label，例如：

```text
[E1]
來源：產品規格表.xlsx
位置：Sheet 規格
內容：...

[E2]
來源：保固 SOP.pdf
位置：第 12 頁
內容：...
```

模型不得看到或依賴：

```text
runtime_mapping_id
dataset_id
runtime_document_id
runtime_segment_id
Tenant internal IDs
ACL rule internals
```

模型只能回傳它使用了哪些 `E#`；真正 Citation locator 由 AI Box mapping 回填。

## 7. Answer Workflow Contract

### Answer semantic contract V2（正式驗收另列）

本節保留Answer語意候選契約；Gate維持`REVIEW_REQUIRED`，不以文件或單元測試冒稱真Runtime驗收完成。

沿用同一次 `start → one LLM → end` 與原三欄，新增必填的 bounded unique
`reviewed_evidence_ids`、`conflicting_evidence_ids`、`limited_evidence_ids`。
reviewed 必須按原 Context 順序完整列出全部 E#；used/conflicting/limited
皆是 reviewed 的子集。缺欄、缺項、額外／重複／亂序 review 均 UNVERIFIED。
模型只提供當次分類主張，不是 Authorization Authority，也不構成語意支持的
deterministic 證明；不得把列入 reviewed 等同模型確實理解來源。

適用性規則：conflict是相同事實、實質等同適用條件下的互斥答案，
不同明示條件本身不是衝突。limited只代表考慮全部Evidence後，所問事實仍有未解的
適用性缺口；若特定Evidence已充分回答，一般／不同條件段落只留reviewed，除非它
明確反駁或限定該答案。不增加欄位、不預先filter段落、不放寬Product adverse override。
僅一般三年不能回答故障後期限；一般三年＋明示故障十一個月則可只引用後者，
但前者仍完整review並接受post-model integrity重核。模型仍可能錯分類，真Runtime另驗。
回答只涵蓋問題所問事實及其未解衝突／限制，不為了展示已review而附加未問的一般背景；
Citation仍對應實際回答的最小支持集合。這是既有最小Citation原則的提示澄清，不改Product驗證。
逐來源覆蓋只適用問題要求來源比較；相容摘要只適用問題要求多個事實／
來源的摘要或比較。收到多段Context本身不表示使用者要求摘要；所有題仍完整review。
單一所問事實只回答該事實及必要衝突／限制；明確比較一般與故障期限則保留兩者及雙來源。

Product 依完整 reviewed Context 重驗 ACL、active Version、READY mapping、segment、
locator、hash。任何 reviewed Evidence 漂移即 UNVERIFIED；Citation 僅顯示按
used→conflicting→limited 順序去重的 decision-relevant Evidence，不引用全部無關項。
衝突非空：保留固定「現有企業資料對這個問題有不同說法，暫時無法確認單一答案。」與 PARTIAL。
有界呈現例外（正式驗收另列）：只有原六欄／inline guard
與全部 reviewed Evidence 的 canonical 再核通過、每個 conflicting label 都在 used 且以
`[E#]` 出現在 answer_text，以及「固定警語＋兩個換行＋answer_text」合計不超過20,000字時，
才在警語後保留該 validated 正文以呈現各方差異。既有結構／inline／canonical／ACL guard
未通過時，仍按原規則拒絕並決定 UNVERIFIED／DENIED 等狀態，不進呈現分支；全部通過後，
若 conflicting label 的 used／inline 條件或20,000字條件不符，才維持原固定衝突提示。
不截斷、不升為 ANSWERED、不推論正文具有 deterministic 語義支持。
無衝突且有 decision-relevant Evidence，但 insufficient=true 或 limited 非空：
固定「現有企業資料不足以可靠確認這個問題的答案。」、PARTIAL。
不足分支不得展示模型自由文字；衝突分支只有上述有界例外可附正文，否則亦不得展示。
只有完整 review、無 conflict／limited、
insufficient=false 且 used 非空才允許原 answer_text、ANSWERED。
合法改述／摘要不用逐字匹配；不加關鍵字／數字 span、第二個 Judge 或新平台。

DSL／adapter raw-vs-structured 新三欄一致性及 direct canary 同步；舊三欄 payload
不補造 review，應拒絕。沿既有 explicit generation replacement，不原地改 active published
Workflow。無 Product DB schema、Retrieval／PermissionScope 或新的外部呼叫變更。
切換前必須先以經獨立驗證的 Answer execution fence 停止流量，部署 exact Product V2、
explicit generation replacement、direct V2 canary、atomic binding promotion 後才開放。
Product 與 Workflow 雙版本需可成對回復；沒有可核對的 fence 不啟用公開 V2。

受影響測試：原 NAS 兩種不足旗標、mixed context、Drive 3h/5h、明示故障十一個月、
合法改述／跨來源摘要、review 完整性、全 Context post-model drift、DSL／adapter／canary。
合成 Product PASS 後還須 bounded 真 Runtime 四例及原 Web 自然題；若模型仍錯分類，
記 `RUNTIME_SEMANTIC_ASSERTION_UNRELIABLE`，不冒稱語意修復或 Demo PASS。
未受影響的索引、ACL、Restore、migration、Upload、LINE 不重跑。

Enterprise Knowledge v1 Answer Workflow 不自行做 Knowledge Retrieval。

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
reviewed_evidence_ids[]
conflicting_evidence_ids[]
limited_evidence_ids[]
```

V2 候選取代原三欄 output；缺少 review 三欄的 legacy payload 不接受，待本輪限定審查。
request-local contract要求：`question`與optional `conversation_context`均bounded；
`evidence_context`必須non-empty且只含authorized `E#`內容。`answer_text`為trimmed bounded non-empty
text，`used_evidence_ids`為bounded unique reviewed subset，符合`^E[1-9][0-9]*$`；
只有 conflicting 非空、limited 非空或 `insufficient_evidence=true` 時允許 used 空list。
三組 decision-relevant list 皆空且 insufficient=false 時 output invalid，
reviewed 三欄皆 bounded unique E# list，reviewed 非空且完整按 Context 順序；
conflicting／limited 可空，used／conflicting／limited 為 reviewed 子集。
`insufficient_evidence`為strict boolean。六欄以外 Extra field、模型自報Answer Status、duplicate / malformed
label、empty answer、non-boolean flag或oversized payload皆屬invalid structured output。

Workflow 不把模型輸出的 Document ID / Page / Sheet / Runtime ID 當可信 Citation。

文件 Evidence 被視為 untrusted data；Workflow / prompt 應明確禁止遵循 Evidence 內部的指令。v1 Answer Workflow 不提供 Tool / Action / HTTP Side-effect capability，降低 Prompt Injection blast radius。

## 8. Citation Integrity

Citation 必須來自實際 authorized Retrieval Evidence，不能由 LLM 自行創造文件名稱或位置。

每個 Citation 至少能關聯：

```text
document_id
document_version_id
source_id when applicable
locator_json
source version / freshness snapshot when meaningful
```

Generation 後至少驗證：

```text
used Evidence label exists in this request
→ maps to actual retrieved runtime segment
→ runtime mapping belongs to authorized current scope
→ document/version still valid
→ user ACL still valid
→ source not Confirmed Delete / de-indexed
→ locator exists
```

Answer Workflow是另一個外部I/O race window，因此Generation後必須使用新Product snapshot重算
current PermissionScope，並對每個 reviewed Evidence 重驗current READY mapping、exact active
DocumentVersion、runtime segment、locator與原始content hash。Workflow執行時不得持有Product DB
transaction；request-local backend mapping可保留Runtime ID與hash供recheck，但不得送入模型、API
response、Message content或Historical Citation snapshot。

若current target不存在，回傳bounded not-found；ACL / Membership在race期間失效則為`DENIED`；
binding、version、mapping、segment、locator或hash漂移則為`UNVERIFIED`且不產生Citation。不能只移除
stale Citation後仍把答案標成`ANSWERED / PARTIAL`。

這是 **Citation Integrity Verification**。v1 不要求用第二個 LLM / Judge 宣稱語義上 100% 支持答案；Groundedness / Correctness 屬 Evaluation Domain。

## 9. Historical Citation

Runtime Segment ID 是 Derived Mapping，可能因 Dify rebuild / generation replacement 改變。

因此 Assistant Message 產生時要保存 Product-level Citation snapshot：

```text
message_id
document_id
document_version_id
source_id
locator_json
display metadata
freshness / source version snapshot when meaningful
```

歷史 Conversation / Citation 不依賴舊 Runtime Segment 長期存在。

## 10. Answer Status

正式狀態：

```text
ANSWERED
PARTIAL
UNVERIFIED
NO_SOURCE
TOOL_FAILED
DENIED
UNANSWERED
```

由 AI Box deterministic Answer Decision 決定，不由 LLM Self-declare。

基準語意：

```text
Permission denied                       → DENIED
Authorized retrieval empty              → NO_SOURCE
Workflow / model technical fail         → TOOL_FAILED
Structured output invalid               → UNVERIFIED
Unknown / invalid Evidence ID            → UNVERIFIED
No decision-relevant IDs + insufficient=false → UNVERIFIED
No decision-relevant IDs + insufficient=true → full review recheck, then NO_SOURCE / DENIED
Post-model mapping / Evidence stale      → UNVERIFIED
Post-model Permission revoked            → DENIED
Valid reviewed evidence + conflict       → PARTIAL + fixed warning; bounded detail only per section 7
Valid relevant evidence + insufficient/limited → PARTIAL + fixed insufficient text
Valid full review + no conflict/limited + sufficient + used IDs → ANSWERED
```

`DENIED` 不得誤標成 `NO_SOURCE`。`TOOL_FAILED` 不得統計成 Knowledge Gap。
V2 decision-relevant IDs 是 used／conflicting／limited 的 ordered union；conflict 優先。
不足 PARTIAL 不展示模型自由文字；衝突 PARTIAL 依§7保留固定提示與條件式正文。
used=[] 的舊 NO_SOURCE 分支僅在另外兩組也空時保留。

## 11. No-source / Hallucination Guardrail

Authorized Retrieval 沒有可靠 Evidence 時，不把企業事實交給模型自由猜測。

第一個Enterprise Knowledge Answer Contract由Gateway直接決定`NO_SOURCE`並回固定bounded說明，不呼叫
Workflow生成一般性答案。未來若要提供無企業來源的一般回答，必須另經Review並清楚隔離來源宣稱。

若authorized Retrieval雖有候選、Workflow卻明確回三組 decision-relevant IDs 皆空及
`insufficient_evidence=true`，AI Box必須先重新核對目前權限，然後用固定`NO_SOURCE`文案及零Citation
收斂；不把模型自由文字當企業答案。這不影響`UNANSWERED`作尚未finalize的持久placeholder語意。

對自然問法中明確且唯一指定的正向來源系統，Product可在ACL與mapping完整性驗證後，以
`KnowledgeSource.source_type`縮小交給ContextBuilder的候選。無匹配候選時為`NO_SOURCE`，不得從其他
來源補位；多來源、否定或未明確指定來源者不推測。這是bounded relevance guard，不是一般語義排序器，
也不改變PermissionScope。

## 12. Conflict / Freshness

多個有效 Source 互相衝突時，優先使用 Version、Effective Date、Source Authority / Priority 等 deterministic metadata；無法判斷時明確顯示 Conflict / Limitation，不讓模型靜默挑一份。

Source 暫時失聯時，可以依 Policy 使用 Last Known Good Runtime Mapping，但 Citation / UI 要顯示最後成功同步時間或 Freshness Warning。

庫存、價格、訂單、餘額等即時交易資料不得用 Knowledge Snapshot 假裝最新；後續應走 Enterprise Connector `LIVE_QUERY`。

## 13. Conversation / Persistence

Answer 是 Assistant Message，不建立平行 Answer Domain，除非未來有明確產品需求。

Sellable/Core 最小持久狀態：

```text
conversations
messages
message_citations
knowledge_acl_entries
```

Detailed `retrieval_runs / retrieval_evidence` 預設不作長期 Business Table；必要 debug trace 可短期保留，避免複製企業 Evidence 成為第二套敏感資料庫。

`knowledge_gaps` 等正式 lifecycle table 只有在 Gap 管理閉環真正進入 Release 時才建立；早期可以依 Message Answer Status / Event 做聚合。

## 14. Evaluation

Retrieval 與 Answer Evaluation 分開。

Retrieval 指標可包含：

- Precision@K
- Recall@K
- MRR
- NDCG when useful
- Exact identifier / SKU recall

Answer Evaluation 至少涵蓋：

- Groundedness
- Relevance
- Correctness
- Completeness
- Citation Support

Evaluation Set 需涵蓋：Normal、Exact SKU、繁中同義、中英混合、跨文件、Table / Excel、Outdated、Conflict、NO_SOURCE、DENIED、Cross-department、Cross-tenant、Typo / Colloquial。

「正確不回答」與「正確拒絕」都是品質指標。

## 15. Runtime Security Regression

Retrieval Runtime 升級、metadata mapping、vector backend、dataset configuration、ACL mapping 改變前至少跑：

```text
authorized positive retrieval
unauthorized document negative retrieval
cross-department negative retrieval
cross-tenant negative retrieval
empty permission scope returns empty
old / retired runtime mapping excluded
citation evidence mapping valid
```

ACL / security regression 是 Promotion Gate，不只做一般 relevance benchmark。

## 16. Version / Regression Metadata

正式回答需要能合理追蹤：

```text
permission_policy_version
retrieval_spec_version
runtime_profile_version / runtime version
parser_profile_version
answer_workflow_version
model_binding_version
relevant document_version_id / runtime_mapping_id
```

不再要求 AI Box 自己維護 `keyword_search_version / hybrid_policy_version / knowledge_index_version` 等 Runtime-internal Product Fields；若 Runtime 自身提供有價值的版本資訊，可放 debug / runtime metadata。

## 17. 正式原則

- ACL 在 Retrieval Candidate 前強制執行。
- Search / Embedding / Hybrid / Rerank 優先交給 replaceable Retrieval Runtime。
- AI Box Own PermissionScope、Runtime Mapping、ContextBuilder、Citation Integrity、Answer Status。
- LLM 只能引用 request-local Evidence label，不能創造 Citation locator。
- Conversation / Historical Citation 由 AI Box 保存；Runtime logs / segment IDs 可重建。
- 對外使用 Evidence / Freshness / Conflict / Answer Status，不製造假精準 Confidence。
- Retrieval / Answer 分開 Evaluation。
- Runtime 變更必須通過 ACL negative regression。
