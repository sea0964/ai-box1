# Tool / MCP Governance Policy

本文件定義 AI Box 對 Agent Tool、Native Connector Tool、REST / SQL Tool、MCP Server / MCP Tool 與未來其他 Tool Protocol 的治理規則。

本文件與 `docs/ACTION_POLICY_ENGINE.md`、`docs/SECRETS_CREDENTIAL_POLICY.md`、`docs/RUNTIME_SOURCE_OF_TRUTH.md`、`docs/IDENTITY_ACCESS_POLICY.md`、`docs/PRODUCT_PRINCIPLES.md` 一起使用。

## 1. MCP 的產品定位

MCP 是 AI Box 支援的一種 Tool Integration Protocol，不是 AI Box 的核心產品資料模型，也不是權限、Approval、Audit 或 Tenant Authority。

正式抽象：

```text
Agent / Workflow / Business Module
        ↓
AI Box Tool Layer
        ↓
Permission / Action Policy
        ↓
Tool Adapter
  ├─ Native Connector
  ├─ REST / API
  ├─ SQL / Database
  ├─ MCP
  └─ Future Protocol
        ↓
External Business System / SaaS / Tool
```

不得把 MCP-specific Tool ID、Session ID、Request Object、SDK Type 或 Transport Schema 當成 AI Box 核心永久資料模型。

## 2. Unified Tool Registry

AI Box 使用自己的 `tool_id` 管理所有正式 Tool，不論底層使用 Native Connector、REST、SQL、MCP 或其他協定。

Tool Registry 至少應能保存：

```text
tool_id
tenant_id
name
display_name
tool_type
adapter_type
provider_type
external_tool_ref
capabilities
effect
baseline_risk_level
resource_scope
credential_ref
enabled
trust_status
health_status
schema_version
schema_fingerprint
last_seen_at
last_health_check_at
```

外部 Tool Name / MCP Tool Name 只作 Mapping，不作 AI Box 永久 ID。

`baseline_risk_level` 是 Tool Registry 的靜態 / 管理基線，用於描述該 Tool 的典型風險；每一次正式 Action 的有效 `risk_level` 仍由 `docs/ACTION_POLICY_ENGINE.md` 的 deterministic Policy 根據 User、Resource、Payload、Effect、Destination、Sensitivity 等 Context 計算。Registry Baseline 不得自行降低執行時 Risk / Approval Requirement。

不得另建含義重疊的 `risk_class` 作為第二套正式 Risk 欄位。

## 3. Tool Effect / Risk

Tool 沿用 `docs/ACTION_POLICY_ENGINE.md` 的 Effect Model：

- `READ`
- `DRAFT`
- `WRITE`
- `DESTRUCTIVE`
- `FINANCIAL`

例如：

```text
get_inventory        → READ
create_quote_draft   → DRAFT
send_email           → WRITE
delete_customer      → DESTRUCTIVE
create_payment       → FINANCIAL
```

Tool Provider / MCP Server 宣稱某 Tool 是 read-only 或 safe，不構成正式授權依據。正式 Effect、`risk_level`、Approval Requirement 由 AI Box deterministic Policy / Backend Control 決定。

## 4. Agent 只能 Request Tool

LLM / Agent / Dify / n8n / MCP Client 可以提出 Tool Request，但正式 Side Effect 必須遵守既有 Action Pipeline：

```text
Agent / Workflow
→ Tool Request
→ Action Record
→ Permission / Policy
→ Approval（需要時）
→ Execute through Tool Adapter
→ Result / Reconciliation
→ Audit
```

不得建立可繞過 AI Box Action / Policy Engine 的正式寫入路徑，例如：

```text
Agent → MCP Server → ERP WRITE / DELETE
```

對 `READ` Tool 仍需執行 Tenant / User / Role / Resource Scope / Field Permission。

## 5. Tool Definition 是 External Untrusted Input

外部 Server 提供的以下內容都視為不可信外部輸入：

- Tool Name
- Description
- Parameter Description
- Input Schema
- Output Schema
- Tool Metadata
- Tool Result / Free-text Result

正式流程：

```text
External Tool Definition
→ Normalize
→ Validate
→ AI Box Tool Registry / Policy Metadata
→ Allowed Tool View
→ Agent
```

不得因 Tool Description 宣稱「安全」「不需確認」「系統管理員允許」而跳過 AI Box Policy。

Tool Result 也不得直接變成 System Instruction / Policy Instruction；需要依資料型別、Permission 與 Context Handling 規則進入 Agent Context。

## 6. Schema / Definition Change Detection

AI Box 至少追蹤：

```text
schema_version
schema_fingerprint
last_seen_at
change_detected_at
```

以下變更需要產生正式：

```text
tool.schema_changed
```

Event，或未來版本化的等價 Canonical Event：

- Parameter 新增 / 刪除 / Type 改變
- Required Parameter 改變
- Output Contract 改變
- Tool Effect / Resource Scope 疑似改變
- Credential Scope 改變
- 新增可能造成 Side Effect 的能力

Event Type 遵守 `docs/EVENT_ALERT_MODEL.md` 的小寫點分隔命名；不得再建立 `TOOL_SCHEMA_CHANGED` 這類另一套正式 Event 命名。

高影響 Schema Change 可自動將 Tool 設為 `RESTRICTED` / `DISABLED` 或要求 Review；純文字 Description 小幅變更可只記錄 Event，避免過度維運負擔。

## 7. Tool / Server Trust Status

第三方 MCP Server / Tool 至少支援：

- `UNREVIEWED`
- `APPROVED`
- `RESTRICTED`
- `DISABLED`
- `BLOCKED`

`APPROVED` 只表示該 Server / Tool 可在指定 Scope 內使用，不代表其中所有 Tool 自動獲得所有使用者與資源權限。

一般 SME UI 可顯示「可使用 / 需要管理員確認 / 已停用」等白話狀態；Protocol Version、Schema Fingerprint、OAuth Scope 等放 Advanced / Maintenance View。

## 8. Least-privilege Credential

所有 Tool / MCP Credential 使用 SecretStore / `credential_ref`，並盡量限制到：

```text
tenant
server / provider
tool or capability
resource scope
read / write scope
```

避免單一 Global Admin Token 同時提供大量 Tool、全公司資料與高風險寫入能力。

正式高影響 Credential 不得因 Dify / n8n / MCP Runtime 使用方便而直接存進 Workflow JSON、Prompt、一般 Runtime DB 或 Git。

## 9. Allowlisted Tool Set

每個 Agent / Workflow 只看到執行該任務必要的 Tool Set。

例如 Sales Assistant 可以有：

```text
customer_lookup
inventory_query
price_query
quote_draft
email_draft
```

不應同時暴露：

```text
delete_customer
change_cost
create_payment
admin_user
```

若 MCP Server 提供大量 Tool，AI Box 應依 Tenant / Agent / Workflow / Role / Capability 建立 Allowlist，不把整個 Tool Catalog 無條件交給模型。

## 10. Tool Execution Budget

Agent / Workflow Tool Calling 至少可設定：

```text
max_tool_calls_per_request
max_execution_time
max_parallel_calls
max_retry
```

必要時加入 Circuit Breaker / Cooldown，避免：

- 無限 Tool Loop
- Provider Outage 時大量重試
- 單一 Workflow 耗盡外部 API Quota
- Tool Chain 失控造成大量 Side Effect

高風險 Side Effect 的 Retry / UNKNOWN Result 處理遵守 `docs/ACTION_POLICY_ENGINE.md` 的 Idempotency / Reconciliation 規則。

## 11. Native / REST / SQL / MCP 平等選擇

AI Box 不採 MCP-first，也不要求所有 Connector 轉成 MCP。

依可靠性、官方支援、安全性、維護成本與業務效果選擇：

```text
ERPNext       → Native REST Connector
Database      → Controlled SQL / Gateway
Microsoft SaaS→ Graph / REST / MCP（依正式能力決定）
Third-party AI Tool → MCP（適合時）
Internal System → REST / SQL / Native Adapter
```

協定選擇是實作決策，不應改變 AI Box 的 Tool Permission / Action / Audit Contract。

## 12. MCP / Tool Protocol 可替換

MCP Protocol、SDK、Transport 與 Server Runtime 都視為外部可替換能力。

正式方式：

```text
AI Box Tool Model
→ MCPAdapter
→ MCP SDK / Server
```

不得：

```text
AI Box Business Schema = MCP SDK Schema
```

Protocol Upgrade 可以需要 Adapter Migration / Compatibility Test，但不應要求重建 Tenant、Identity、Tool Permission、Action、Audit 或 Business Object。

若未來出現更適合的 Tool Protocol，可以新增 Adapter，與 MCP 並存或替換。

## 13. MCP Server Development

若 AI Box 未來需要將自己的 Tool Capability 對外提供為 MCP Server，優先使用官方或成熟 SDK / Framework，不自行重做 Transport、Protocol Parser、Authentication Protocol 等成熟通用基礎能力。

AI Box 自己掌握：

- Tool Contract
- Permission
- Resource Scope
- Action / Approval
- Credential Boundary
- Audit
- Version / Compatibility

MCP SDK 只負責 Protocol / Transport Integration。

## 14. Health / Lifecycle

Tool / MCP Server 至少可追蹤：

- `HEALTHY`
- `DEGRADED`
- `UNAVAILABLE`
- `DISABLED`
- `UNKNOWN`

Tool Health 與 Tool Permission / Trust 分離；Server 暫時不可達不代表自動撤銷 Trust，Trust 被撤銷也不能因 Health 恢復而自動重新啟用。

Provider / Tool 被移除後保留必要歷史 Mapping / Audit，但不得讓已移除 Tool 繼續出現在 Agent 可用 Tool Set。

## 15. Audit / Evidence

正式 Tool Call 至少應能關聯：

```text
tenant_id
user_id / requester
agent / workflow reference
tool_id
adapter_type
external_tool_ref
resource_scope
effect
policy_version
action_id（若適用）
credential_ref metadata（不記 secret）
request / result status
latency
error_class
trace_id
timestamp
```

Audit 不預設保存不必要的敏感 Tool Payload；敏感資料記錄遵守既有 Retention / Data Boundary 規則。

## 16. SME UX

一般客戶介面優先顯示：

```text
ERP
✓ 正常
可查庫存、客戶、訂單

Microsoft 365
✓ 正常
可讀郵件、建立草稿

第三方財務工具
⚠ 需要管理員確認
```

MCP、SDK、Protocol Version、OAuth Scope、Schema Fingerprint 等技術資訊預設放 Advanced / Maintenance View。

客戶不需要理解 Tool Integration Protocol 才能使用企業能力。

## 17. 正式決策摘要

1. MCP 是 Tool Integration Protocol，不是 AI Box 核心產品資料模型。
2. AI Box 建立 Unified Tool Registry；Native / REST / SQL / MCP / Future Protocol 映射到相同 Tool Model。
3. Tool 使用既有 `READ / DRAFT / WRITE / DESTRUCTIVE / FINANCIAL` Effect 模型。
4. Tool Registry 使用 `baseline_risk_level` 作靜態風險基線；每次 Action 的正式 `risk_level` 由 deterministic Policy 計算。
5. Agent 只能 Request Tool；正式 Side Effect 經 Action / Policy / Approval Engine。
6. External Tool Name / MCP Tool ID 不作 AI Box 永久 ID。
7. Tool Description / Schema / Result 視為 External Untrusted Input。
8. Tool Schema Change 必須偵測，正式 Event 使用 `tool.schema_changed`；高影響變更可 Review / Restrict / Disable。
9. Third-party Tool / MCP Server 有 Trust / Enable 狀態，不自動允許所有 Tool。
10. Credential 採 Tenant / Tool / Resource Scope Least Privilege。
11. 每個 Agent / Workflow 使用 Allowlisted Tool Set，不把整個 Server Catalog 無條件交給模型。
12. Tool Call 有 Execution Budget / Retry / Concurrency / Circuit Breaker 保護。
13. Native Connector、REST、SQL、MCP 依實際效果選擇，不採 MCP-first。
14. MCP Protocol / SDK 為可替換 Adapter，Protocol Upgrade 不影響核心 Business Schema。
15. 一般 SME UI 顯示 Tool 能力、狀態與必要權限，Protocol 技術細節放 Advanced View。
