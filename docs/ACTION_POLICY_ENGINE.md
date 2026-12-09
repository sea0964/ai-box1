# Action / Approval / Risk / Idempotency Policy

本文件定義 AI Box 正式 Action Engine 的後端模型。`L0 / L1 / L2 / L3` 僅保留作為使用者介面與產品溝通分類，不作為唯一後端授權判斷。

**Release Timing：** Hero Demo / Enterprise Knowledge v1 目前只要求 Draft / Summary 等無正式 Side Effect 的輸出，不要求先完成完整 Action Engine、Approval UI 或 ERP / Email Write。當某個 Connector / Business Module 正式啟用 Side Effect 時，該能力從第一個正式寫入版本起必須遵守本 Policy。Domain 中的「初次正式產品化」不得反向擴張目前 Knowledge Release Gate。

## 1. 正式後端維度

所有正式 Action 以四個獨立維度判斷：

- `effect`
- `initiation`
- `approval_mode`
- `risk_level`

並對所有可能產生 Side Effect 的操作強制使用 Idempotency。

### Effect

- `READ`
- `DRAFT`
- `WRITE`
- `DESTRUCTIVE`
- `FINANCIAL`

### Initiation

- `USER_INTERACTIVE`
- `WORKFLOW`
- `SCHEDULED`
- `AUTONOMOUS_AGENT`
- `SYSTEM`

### Approval Mode

Action Domain 初次正式產品化時可使用：

- `NONE`
- `USER_CONFIRM`
- `ROLE_APPROVAL`
- `TWO_PERSON`

`MANAGER_APPROVAL` 保留為後續能力。

`TWO_PERSON`只可用於已由對應Domain與operation manifest獨立批准的封閉操作。enum存在不授權未實作Domain、Management或其他Future能力，Customer-local與外部維運的approval authority不得混用。

`TWO_PERSON` 固定表示：

- 兩筆有效 Human approval。
- 兩名 approver 彼此不同，且都不得是 requester。
- 兩名 approver 分別屬於 manifest 指定的不同 approval group。
- 同一人即使擁有多個角色也只能填一個 slot。
- 每筆 approval 綁 exact target、payload hash、versioned Action-policy manifest digest、executor-contract digest、window 與
  expiry；Remote executor contract另外綁 exact handler / operation-manifest digest。
- Central Structured Remote Action 的 Customer approval 是額外 gate，不計入兩個 Vendor slot；但
  `authority_domain=CUSTOMER_DATA_PLANE` 的上述兩個本地 recovery Action 明確使用兩個不同 Customer approval group，
  不得與 Central/Vendor slot 混用。
- Service Account、Agent、LLM、Runtime 與 signing service 不得填 approval slot。

### Risk Level

- `LOW`
- `MEDIUM`
- `HIGH`
- `CRITICAL`

`risk_level` 與 `approval_mode` 必須由 deterministic Policy Rule 計算。LLM 可以解釋原因與提出建議，但不得自行降低 Risk、Approval、Authentication Assurance 或 Permission Requirement。

## 2. L0-L3 定位

`L0 / L1 / L2 / L3` 僅作 UX / Product Classification：

- `L0_READ`：Read-only
- `L1_DRAFT`：只產生草稿，沒有正式 Side Effect
- `L2_APPROVAL`：正式 Side Effect 且需要人工確認 / 批准
- `L3_AUTO_EXECUTE`：正式 Side Effect，但依 Tenant Policy 明確允許無人工批准執行

後端不得只依 L0-L3 決定是否執行。

## 3. 正式 Action Lifecycle

具有外部、特權或高風險正式 Side Effect，或需要 Approval / Retry / Reconciliation 的操作必須先建立 AI Box
Action Record：

```text
Runtime / User / Workflow
→ Create Action
→ Policy Evaluate
→ Approval（如需要）
→ Execute
→ Reconcile（必要時）
→ Final Result
→ Audit
```

私有管理平台的信任根與安全journal實作不屬本候選，不能作Customer Product Action的旁路。

一般 `READ` Tool Call 可使用 Tool / Permission / Audit Event，不要求每次建立重量級 Action Record。

低風險、單一 AI Box Product DB transaction 內完成，且 deterministic Policy 明確不需 Approval、外部 Side Effect、
Retry 或 Reconciliation 的普通 CRUD，可使用 scoped Permission + Idempotency + atomic Audit，不必建立重量級 Action。
一旦跨系統/跨 transaction、需要人員批准、可產生重複 Side Effect 或結果可能 `UNKNOWN`，就必須回到 Action
Domain；UI/API 不得自行把高風險操作分類成普通 CRUD。

純 `DRAFT` 且沒有外部 Side Effect 的 Hero / Knowledge 使用情境，可以只保存必要 Answer / Draft / Audit Metadata，不因本 Policy 存在就強制建立完整 Action Record。

## 4. Action 狀態

Action Domain 初次正式產品化至少支援：

- `DRAFT`
- `PENDING_POLICY`
- `PENDING_APPROVAL`
- `APPROVED`
- `REJECTED`
- `EXECUTING`
- `SUCCEEDED`
- `FAILED`
- `CANCELLED`
- `EXPIRED`
- `UNKNOWN`

`UNKNOWN` 代表外部系統是否已產生 Side Effect 無法確認，例如 API timeout。`UNKNOWN` 不得直接當成 `FAILED` 自動重試；必須先做 reconciliation。

## 5. Approval 綁定 Payload

正式 Approval 必須綁定批准當下的 Payload：

- `payload_hash`
- `approved_payload_hash`
- `approved_by`
- `approved_at`
- `expires_at`

執行前必須重新計算 Payload Hash。若內容已變更：

```text
payload_hash != approved_payload_hash
```

原 Approval 自動失效並需要重新批准。

Approval 過期後不得自動執行。

Action 在進入 `EXECUTING` 後不得再轉成 `EXPIRED`。Command / approval expiry 只阻止尚未開始的 acceptance / execution；
執行中逾時或失聯必須進 `UNKNOWN` 並先 reconciliation，不能藉 `EXPIRED` 建立第二次 Side Effect。

## 6. Idempotency

所有可能重試且會造成外部 Side Effect 的 Action 必須具有：

- `action_id`
- `idempotency_key`
- `execution_attempt`
- `external_system`
- `external_result_id`
- `last_execution_status`

同一個 `idempotency_key` 不得產生第二次正式 Side Effect。

外部系統若原生支援 Idempotency Key，Connector 優先傳遞原生 Key；若不支援，AI Box 必須使用自己的 Action Ledger / Reconciliation 機制避免重複建立訂單、報價、郵件、付款、工單等。

## 7. External Result / Reconciliation

每次正式執行至少保存：

- `execution_attempt`
- `started_at`
- `finished_at`
- `connector_id`
- `external_result_id`
- `result_summary_code`
- `error_class`
- `error_code`
- `reconciliation_status`

不得因 HTTP Timeout 就假設外部操作未成功。

`result_summary_code` 不是自由文字；它只能是 executor contract 封閉 enum
`SUCCEEDED / FAILED / CANCELLED / UNKNOWN / POSTCONDITION_SATISFIED / POSTCONDITION_NOT_SATISFIED /
POSTCONDITION_INDETERMINATE / NONE`，並由已驗證 outcome、postcondition 與 `error_code` deterministic 導出。Agent、Staff、
Provider 不得提交自由文字 summary、raw exception、stdout/stderr、診斷或 Customer Content；未知 code、文字 fallback 或
截斷後塞入此欄位都必須拒絕。

## 8. Runtime Boundary

任何正式Action與operation manifest需在使用前完成相應Review，明確固定selector、payload、executor與權限邊界；未知或不相容輸入必須fail closed。公開內容分離不授權新增執行器或副作用。

Dify / n8n / Open WebUI / Agent 只能 Request Action，不得自行成為正式 Approval Authority 或直接繞過 Action Engine。

正式 Side Effect 路徑：

```text
Dify / n8n / Agent / UI
→ AI Box Action API
→ Identity / Tenant Context
→ Authentication Assurance
→ RBAC / Permission
→ Policy Engine
→ Approval
→ Connector
→ External System
→ Audit
```

Runtime 管理員修改 Workflow 不得因此取得繞過 Gateway / Policy / Approval 的能力。

## 9. 初次正式產品化的預設 Policy

可先採簡單、確定性的預設規則：

- `READ` → 通常 `NONE`
- `DRAFT` → 通常 `NONE`
- `WRITE` → 預設 `USER_CONFIRM`
- `WRITE` + 明確 trusted workflow + Tenant opt-in → 可 `NONE`
- `DESTRUCTIVE` → 預設 `ROLE_APPROVAL`
- `FINANCIAL` → 預設 `ROLE_APPROVAL`

後續再加入：

- amount threshold
- department / role
- action type
- connector
- Authentication Assurance
- business hours
- destination / recipient
- data sensitivity

## 10. Audit

Action / Approval / Rejection / Expiration / Execution / Retry / Reconciliation / Final Result 必須可 Audit。

Audit 不得保存 Secret 明文；外部 Payload 中的敏感欄位依 Data Protection / Logging Policy 處理。
