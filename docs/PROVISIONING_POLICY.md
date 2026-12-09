# Tenant Provisioning / 新客戶開通與初始化

本文件定義 AI Box Provisioning Domain。完整 Provisioning Automation 不阻塞 Hero Demo / Enterprise Knowledge v1；實作時序以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。

正式交付模式：

- `CUSTOMER_OWNED_CLOUD_PRIVATE`
- `ON_SITE`

兩種目前模式共用 Tenant / Identity / Knowledge / Permission Contract，但 Provisioning Flow 不相同。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. 原則

Provisioning 應可重複、可追蹤、可重試，並避免不同客戶靠人工記憶建立出不一致環境。

這裡的「可重試」指 installer 對同一 exact 初始設定可安全 Reconcile：若 Product 尚為空白則建立，若已是 installer-owned 完成狀態則回傳現有結果。舊的 `POST /api/v1/bootstrap/tenant` 仍是 Terminal API，相同 POST 不作標準 Retry。

正式 Tenant / Deployment Provisioning 至少要能穩定產生：

```text
tenant_id
deployment_id
instance_id（有實體 / runtime instance 時）
Tenant Admin / Membership
Base Policy / Configuration
Release / Schema Version Metadata
```

`deployment_mode` 正式值：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

## 2. Enterprise Knowledge v1 最低要求

第一個可銷售產品能力不要求完整 Setup Wizard / Provisioning Orchestrator。

只需能可重複完成：

```text
Create Tenant
→ Establish Admin / Identity
→ Configure BYOK Model
→ Configure Knowledge
→ Configure Google Drive / NAS-SMB（需要時）
→ Configure Backup
→ Run Health / Acceptance Check
→ Go Live
```

可先使用受控腳本 / Admin Workflow，只要結果可重跑、可驗證、可記錄；完整 Wizard 後續產品化。

## 3. Dedicated Initial Admin：Cloud Private / On-site

標準部署由 operator script 使用 Keycloak 官方 Admin REST 建立或解析 exact 初始 User，再由 Product service transaction
建立 Tenant、Deployment、Instance、User、Membership、`TENANT_ADMIN` 與 IdentityLink。Browser 不接收部署密鑰；
Authentication 成功也不會自動取得任意 Tenant Access。

允許的輸入狀態只有：

```text
全空白 Product State
exact restore-only Development Cloud Private State
```

相同 installer-owned 完成狀態可重跑且不新增資料；其他非空、部分完成、重複或歧義狀態拒絕。restore-only 相容路徑
只保留既有 restore-test identity 並新增一位 exact 人類管理員，不提供通用 User／Role CRUD。

目前 Sprint 0 的舊 API：

```text
POST /api/v1/bootstrap/tenant
```

只保留相容性並接受：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

它不得接受 `SAAS` 後假裝 SaaS Provisioning 已完成。

這個 HTTP Bootstrap 成功後仍視為 Terminal Success；後續相同或不同 Payload 都拒絕。新部署不得要求使用者在 Web 輸入其 Bootstrap Token。

### Cloud Private

```text
Customer-owned VPS / VM
→ Debian Stable
→ Docker Compose
→ AI Box Stack
→ Automatic Initial Tenant Admin
→ Domain / TLS
→ Backup
→ Health / Acceptance
```

Infrastructure Account 原則上由客戶持有。

### On-site

```text
Customer Hardware
→ Proxmox VE
→ Debian VM
→ Docker Compose
→ AI Box Stack
→ Automatic Initial Tenant Admin
→ LAN / TLS
→ Backup
→ Health / Acceptance
```

完整 PVE Template / Automated Clone 可後續加入，不阻塞最早 Sellable v1。

## 4. Future / Reserved SaaS Provisioning

本節只保存未來 boundary，不構成目前 Requirement、合法 `deployment_mode` 或已存在的 Provisioning Flow。

Future SaaS 若經新的 Specification Review 啟動，必須使用獨立 Provisioning Flow，至少要處理：

```text
Create Tenant
→ allocate / map SaaS deployment resources
→ establish tenant isolation boundary
→ create Admin / Membership
→ bind approved AI runtime
→ initialize policy / quota / region metadata
→ configure backup / recovery scope
→ run SaaS acceptance
→ activate tenant
```

SaaS Provisioning 至少保存：

- `tenant_id`
- `deployment_id`
- `deployment_mode = SAAS`
- Region / Residency Metadata（方案需要時）
- Runtime / Partition Mapping
- Provisioning State / Evidence
- Release / Schema Version

Dify 未取得符合使用情境的授權時，SaaS Provisioning 只能建立每 Tenant Dedicated Dify Runtime / Workspace，或綁定通過審查的替代 Runtime；不得建立未授權 Shared Multi-tenant Dify。

## 5. Setup Wizard（後續 Domain）

完整 Provisioning Domain 可提供白話 Wizard，包含：Login / Identity、AI Provider / BYOK、Knowledge Source、Google Drive / NAS、Backup Target、Update Policy、Monitoring / Remote Maintenance（已購買時）。

OIDC issuer、API Endpoint、Database DSN、mTLS 等技術欄位放 Advanced View。

## 6. Template / Profile

可保留：

```text
TW_SME_STANDARD
CLOUD_PRIVATE_STANDARD
ONPREM_STANDARD
```

`SAAS_STANDARD` 僅為 Future / Reserved，不得由目前 Wizard 或 API 選用。

其他產業 Profile 只有在有實際客戶價值時再加入，不提前建立大量 Template。

## 7. Idempotent / Retry / Reconciliation

Provisioning Step 應支援：

```text
PENDING
RUNNING
SUCCEEDED
FAILED
SKIPPED
```

重跑不得重複建立 Tenant / Instance、無意覆蓋客戶正式設定，或因部分失敗破壞已成功資源。尚未 `SUCCEEDED` 的流程應能由安全的最後成功點繼續。

對一次性 Terminal Step 採以下語意：

```text
PENDING / RUNNING / FAILED
→ 可依該 Step Contract Retry / Resume

SUCCEEDED
→ 不重新執行 Side Effect
→ Reconcile / Read Existing Product State
```

舊 HTTP Dedicated Bootstrap 的「已存在 Tenant → 409」仍是 Terminal Guard。標準 installer action 則只對 exact installer-owned 完成狀態提供安全 no-op；兩者不得延伸為任意歷史狀態修復。後續完整 Provisioning Orchestrator 可以保存 Request / Step State 與 Result Evidence，讓這類 Reconciliation 自動化。

## 8. Acceptance Check

依目前 Release / Delivery Mode 至少檢查：

```text
Admin Login / Identity
Gateway
PostgreSQL / Product State
Background Runtime（已啟用時）
Model API
Knowledge Retrieval
Knowledge Source（已啟用時）
Backup / Recovery
TLS / HTTPS
Basic Product Health
Tenant Isolation（SaaS）
```

未購買 / 未設定的後續 Connector 使用 `NOT_APPLICABLE` 或 `NOT_CONFIGURED`，不能誤判產品故障。

結果：

```text
PASS
FAIL
WARNING
NOT_CONFIGURED
NOT_APPLICABLE
```

## 9. Deployment Report

完整交付可產生 Deployment Report，至少含 Tenant / Deployment / Instance、Deployment Mode、Release / Schema Version、Enabled Sources / Connectors、Identity Mode、Model Provider 摘要（不含 Secret）、Backup / Health Summary、Acceptance Result、Provisioned At / By。

SaaS Report 可額外包含 Region、Partition / Runtime Mapping、Isolation Acceptance Version，不包含其他 Tenant 資訊。

## 10. Secret

Provisioning 不得把 Secret 寫入 Git、普通 Log、Deployment Report 或一般 Audit Payload，只保存 `credential_ref` / SecretStore Reference。

## 11. Release Timing

- Sprint 0：Dedicated Bootstrap + Stable IDs + Migration / Test Evidence。
- Cloud Private / On-site Delivery Phase：完整 Dedicated Provisioning Profile。
- Future SaaS Track：只有新的 Specification Review 通過後，才建立 SaaS Tenant Factory / Shared or Partitioned Runtime Mapping / Isolation Acceptance。

SaaS 模式尚未進目前正式 Scope；未來 Provisioning 的完整自動化必須由新 Review 與 Roadmap 決定。
