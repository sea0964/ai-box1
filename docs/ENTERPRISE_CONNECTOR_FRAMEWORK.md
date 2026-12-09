# Enterprise Connector Framework Policy

本文件定義 AI Box 對 ERP、CRM、Accounting、Database、SaaS 與其他企業系統的 Connector 共同規則。

AI Box 提供的是企業應用服務與整合能力，不建立完整 ETL / iPaaS 產品。Connector Framework 的責任是讓企業資料能在明確 Permission、Source of Truth、Credential、Action、Audit、Health 與 Freshness 邊界內被可靠使用。

**Release Timing：** Enterprise Knowledge v1 不要求 ERP / CRM / Database Connector 或 Automation Runtime；本 Framework 在 `docs/ROADMAP.md` 的 Enterprise Data Integration Phase 正式啟用。Domain 中的「第一版」只代表 Connector Domain 初次正式產品化，不反向擴張目前 Knowledge Release Gate。

## 1. Connector 使用模式

Connector 依用途至少支援四種模式：

- `LIVE_QUERY`：即時讀取目前狀態，例如庫存、價格、訂單、應收、Shipment Status。
- `SYNC_CACHE`：同步可快取的 Master / Reference Data 或 Projection，例如 Product Master、Customer Basic Profile、Supplier、Warehouse List。
- `EVENT`：接收 Webhook、Change Notification、CDC 或其他外部 Change Event。
- `ACTION`：建立、更新、刪除或其他會造成外部 Side Effect 的正式操作。

同一 Connector 可以同時實作多種模式。

## 2. Source of Truth

ERP / CRM / Accounting / Line-of-business System 繼續是其交易與 Master Data 的 Source of Truth。

AI Box 的 Cache / Projection 不得被標示成新的交易權威來源。同步資料至少應能追蹤：

```text
source_system
source_record_id
source_version / etag
source_updated_at
synced_at
freshness_status
```

即時庫存、價格、訂單狀態、財務狀態等具有時效性的資料優先使用 `LIVE_QUERY`，不得使用過期 Knowledge Snapshot 假裝成目前狀態。

## 3. Integration Priority

Connector Domain 初次正式產品化的整合方式優先順序：

1. Vendor-supported API。
2. Vendor-supported Webhook / Change Notification / Event。
3. Read-only Database Access。
4. Controlled Custom Adapter。

Database Direct Write 原則上不採用；如 Legacy System 無正式 API 且商業需求成立，需作專案級受控例外並明確定義 Transaction、Validation、Rollback / Reconciliation 與權限風險。

## 4. Gateway Boundary

所有正式 ERP / CRM / Database / REST Connector 存取均經 AI Box Gateway / Connector Adapter。

LLM、Agent、Dify、Optional Automation Runtime 不得持有可繞過 AI Box Permission / Action Policy 的正式企業 Credential，也不得直接對正式企業系統執行受控 Side Effect。

正式寫入流程沿用 `docs/ACTION_POLICY_ENGINE.md`：

```text
Agent / Workflow
→ Request Action
→ AI Box Policy / Approval
→ Connector Adapter
→ External System
→ Result / Reconciliation
```

## 5. Canonical Business Concepts

AI Box 不建立涵蓋所有 ERP / CRM 欄位的 Universal Mega Schema。

只對 AI Box 真正需要跨系統處理的 Business Concept 建立 Canonical Model，例如：

- Customer
- Product / SKU
- Inventory
- Quote
- Sales Order
- Invoice
- Supplier
- Purchase Order

Canonical Model 只保存跨系統必要欄位；Provider-specific / Customer-specific Custom Field 使用 Mapping / Extension 保存，不因單一 Provider 的大量欄位污染核心 Schema。

外部 Record ID 不作 AI Box 核心永久 ID，只透過 External Mapping 關聯。

## 6. Schema / Metadata Discovery

Connector 應在 Provider 支援時取得 External Schema / Metadata，以處理：

- Custom Field
- Custom Object / DocType / Table
- Field Type Change
- Required Field Change
- API Version Change
- Permission / Scope Change

至少可產生：

```text
COMPATIBLE
DEGRADED
MAPPING_REQUIRED
SCHEMA_CHANGED
UNSUPPORTED
```

不得假設同一 ERP Product 的所有客戶 Schema 永遠一致。

## 7. Versioning and Drift

至少版本化：

```text
connector_version
mapping_version
external_schema_version
api_version
configuration_version
```

並追蹤：

```text
last_schema_check_at
last_successful_call_at
last_successful_sync_at
```

偵測到 Schema / Mapping / API Drift 時建立對應 Event；會造成錯寫、遺漏資料或 Permission 改變的高影響 Drift 應進 Alert / Review。

## 8. Event and Sync Strategy

若 Provider 有可靠的 Webhook / Change Notification / Incremental Change API，優先使用：

```text
Webhook / Change Tracking
→ Incremental Sync
→ Periodic Full Reconcile
```

若只能 Polling，需使用合理 Interval、Cursor / Updated-since、Pagination 與 Rate-limit Guardrail，避免高頻全表掃描。

Full Reconcile 用於修正漏事件、外部變更與長期漂移，不應成為所有資料的高頻同步方式。

## 9. Retry / Rate Limit / Idempotency

Connector 必須區分安全可重試與具有 Side Effect 的操作。

Read / Safe Request 發生暫時性錯誤時，可以依 Provider 規則 Retry。

優先遵守 Provider `Retry-After`；沒有明確建議時再使用 Exponential Backoff / Jitter。

正式 Write / Destructive / Financial 操作遵守 Action Engine 的：

- `idempotency_key`
- `external_result_id`
- execution attempt
- `UNKNOWN`
- reconciliation

外部系統在 Timeout 後狀態不明時，不得直接重送造成重複訂單、重複付款或重複通知。

## 10. Credential and Least Privilege

Connector Credential 統一由 SecretStore / `credential_ref` 管理。

優先使用 Least-privilege Service Account / OAuth Scope，並在合理情況下依：

- Read
- Write
- Resource / Module
- Business Function

分離 Credential。

不得因整合方便預設使用 ERP / CRM Global Administrator Credential。

## 11. Connector Health / Freshness

Connector Health 至少使用：

- `HEALTHY`
- `DEGRADED`
- `AUTH_REQUIRED`
- `RATE_LIMITED`
- `UNAVAILABLE`
- `MISCONFIGURED`
- `DISABLED`

Freshness 與 Health 分開表示；Connector 可連線不代表其 Cache 已最新。

Operations / Dashboard 至少能看到：

- Last Successful Call
- Last Successful Sync
- Last Event Received
- Pending / Failed Items
- Auth / Rate-limit / Availability Status
- Freshness Status
- Schema / Mapping Drift

一般 SME UI 顯示白話狀態與需處理事項；HTTP Code、Token Error、API Version 等細節放 Advanced / Maintenance View。

## 12. Connector Replacement

Connector / Provider / Protocol 都視為可替換能力。

替換 ERP API Adapter、Database Driver、Webhook Implementation 或其他 Provider-specific Integration 時，不應要求重建 AI Box 的：

- `tenant_id`
- `tool_id`
- `action_id`
- Identity / Permission
- Audit / Case
- Business Object Reference
- Workflow / Policy 的產品級 Identity

Provider-specific ID、SDK Type、Payload Schema 僅存在 Adapter / Mapping Boundary。

## 13. Workflow / ETL Boundary

AI Box 不開發完整 ETL Designer / iPaaS。

複雜排程、資料搬運、格式轉換、批次流程與多 SaaS Orchestration，若實際 User Journey 需要，優先整合**當時通過 License / Hosting / Credential / Data Boundary Review 的成熟可替換 Automation Runtime**，例如 n8n 或其他適合元件；n8n 本身不構成固定產品依賴或預設商務承諾。

任何 Automation Runtime 正式加入 Customer Bundle 前，都必須依 `docs/OSS_BRANDING_POLICY.md` / `docs/THIRD_PARTY_COMPONENT_REVIEW.md` 重新做 use-case-specific Review。

AI Box 自己掌握：

- Enterprise Data Access Boundary
- Permission / Scope
- Connector Contract
- Credential
- Action Safety
- Audit / Evidence
- Health / Freshness
- Business Mapping

使用外部 Workflow Runtime 不得成為繞過上述控制的旁路。

## 14. 正式原則

1. Connector 使用 `LIVE_QUERY / SYNC_CACHE / EVENT / ACTION` 四類模式。
2. ERP / CRM / Accounting 保持交易與 Master Data Source of Truth；AI Box Cache 只是 Projection。
3. 即時交易狀態使用 Live Query，不以過期 Knowledge Snapshot 取代。
4. Vendor-supported API 優先；Webhook / Change Notification 優先於高頻 Polling。
5. Database Connector 初次正式產品化以 Read-only 為主；Direct DB Write 僅作受控例外。
6. 所有 Connector 經 AI Box Gateway / Adapter，LLM / Dify / Automation Runtime 不得持有可繞過 Policy 的正式企業 Credential。
7. 不建立所有 ERP 欄位共用的 Mega Canonical Schema，只 Canonicalize 真正跨系統需要的 Business Concept。
8. Provider / Customer Custom Field 使用 Mapping / Extension 保留。
9. Connector 支援 Schema / Metadata Discovery 與 Schema Drift Detection。
10. Connector、Mapping、External Schema / API Version 都版本化。
11. Retry 遵守 `Retry-After / Exponential Backoff`；正式 Write 使用 Idempotency / Reconciliation。
12. Credential 採 Least Privilege，可依 Read / Write / Resource Scope 分離。
13. Connector 統一提供 Health / Freshness / Last Successful State。
14. Connector Replacement 不改變 AI Box 核心永久 Identity / Governance State。
15. AI Box 不開發完整 ETL / iPaaS；Automation Runtime 只有在實際需要且通過當時 License / Delivery Review 後才加入。
