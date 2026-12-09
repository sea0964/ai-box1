# 客戶終止服務、資料移轉與刪除政策

本文件定義 AI Box 目前兩種正式交付模式在終止服務、資料移轉、歷史匯出、Credential Revoke 與資料刪除時的原則：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；Future SaaS offboarding 只有在新 Review 通過後才成為 Requirement。

完整 Offboarding Automation 不阻塞 Hero Demo / Enterprise Knowledge v1；實作時序以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。

## 1. 共通原則

- 客戶資料需可攜、可匯出、可移轉。
- 終止服務不得造成客戶資料被產品鎖死。
- 一般歷史資料 Export 與 Secret Export 分離。
- 高影響 Export / Delete / Migration 需 RBAC、必要 Re-auth / MFA 與 Audit。
- Billing / Maintenance 狀態變更不得直接觸發不可逆資料刪除。
- Tenant Suspend / Disable 與 Physical Purge 是不同狀態；停用存取可以即時，Physical Purge 依 Retention / Legal / Contract Policy 執行。

## 2. SaaS

SaaS Infrastructure 由 AI Box 管理，因此終止服務必須有明確 Tenant-scoped Offboarding Flow，不能靠刪除共享 Runtime 或人工 SQL 清資料。

至少需要處理：

```text
subscription / contract termination request
→ tenant access suspend / disable
→ export / migration window according to active commercial policy
→ connector / OAuth / webhook credential revoke or handover
→ tenant-scoped data export / migration
→ retention hold / backup retention evaluation
→ controlled primary-data purge when eligible
→ audit / evidence
```

具體 Export Window 天數、Grace Period、Deletion Certificate 是否屬付費方案，由 Pricing / Contract / Retention Decision 定義；本 Policy 不硬編造固定天數。

SaaS Export / Purge 必須證明：

- 只包含目標 `tenant_id` 的資料。
- 不包含其他 Tenant 的 Document、Conversation、Event、Usage、Secret、Runtime Mapping 或 Backup Payload。
- Secret 明文不混入一般 Export。
- Shared Infrastructure 上的 Tenant Delete 不影響其他 Tenant。
- Primary Data 已刪除不代表歷史 Backup 立即消失；Backup 依既定 Retention 自然到期或依合法流程處理。

SaaS 帳號停用後，該 Tenant 的登入 / API / Channel Access 應失效；外部 Connector、Webhook、OAuth Token、Model Credential 依實際持有者與 Handover Plan Revoke / Reauthorize。

## 3. Customer-owned Cloud Private

Infrastructure Account / VPS 原則上由客戶持有。

終止維護時提供必要 Handover：

- Current Release / Schema Version
- Backup / Restore Instructions
- Export / Manifest
- Recovery Instructions
- Connector / Knowledge Source Configuration Metadata
- Credential Revoke / Rebind 說明
- Maintenance / Fleet / Remote Access 停止方式

Vendor 可停止合約內的 Monitoring、Update、Remote Maintenance、Support、Premium Feature，但不得刪除客戶 Instance 內資料或故意使其不可讀。

若實際由 Vendor 代持 Infrastructure，合約需定義資料移交與刪除責任；這不作標準 Customer-owned Cloud Private 預設。

## 4. On-site

On-site 資料位於客戶現場環境。

終止維護時：

- 不遠端刪除客戶歷史資料。
- 不遠端鎖死客戶既有資料。
- 不利用 License / Recovery Key 破壞可讀性。
- 可停止 Remote Management、Managed Monitoring、Update Service、Support 等合約服務。
- 提供必要 Export / Backup / Recovery / Version / Credential Handover 說明。

## 5. Enterprise Knowledge v1 最低要求

第一個可銷售產品能力至少確保：

- Knowledge / Document / Version / ACL Metadata 可依正式 Export Policy 攜出。
- 已啟用 Conversation / Event / Permission Metadata 可依 Policy 匯出。
- Tenant Configuration 可匯出且不含 Secret 明文。
- Backup / Restore Path 清楚。
- Google Drive / NAS Source Mapping 可辨識原 Source，不把 Derived Index 當唯一資料來源。

完整 Offboarding Wizard / Certificate / SaaS Deletion Scheduler 不阻塞 Enterprise Knowledge v1；某 Delivery Mode 正式販售前仍需補齊該模式要求的 Offboarding Acceptance。

## 6. 一般歷史資料 Export

沿用 `docs/RETENTION_EXPORT_POLICY.md`。

完整 Export Package 使用可攜格式與 Manifest，保留 Stable IDs / Version Metadata。SaaS Export 額外要求 Tenant-scoped Negative Test，證明不存在 Cross-tenant Data Leakage。

## 7. Secret Export

Secret 不混入一般 Export。

正式 Secret Export 需：

- 明確 Permission
- Re-auth / MFA
- 強風險提示
- 加密封裝
- 獨立 Security Audit

Provider 不允許 Secret 明文匯出時，只輸出 Credential Metadata 並標示 `REQUIRES_RECONFIGURATION`。

## 8. Backup / Retention

Production Data、Backup Retention、Audit Retention 分開管理。

主資料被合法刪除後，歷史 Backup 可依既定 Backup Retention 自然到期；介面與交付文件應清楚說明。

SaaS 必須能辨識 Tenant-scoped Backup / Restore / Retention 關係，不能因使用 Shared Backup Repository 就無法確認某 Tenant 的 Recovery / Expiry 狀態。

## 9. Migration

近期優先：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

SaaS Delivery / Migration Phase 再完成：

```text
SAAS ↔ CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE
```

同一 Tenant Migration 優先保持 `tenant_id` 與 Stable Business IDs；Secret Rebind、Connector Reauthorization、Runtime Mapping 依 `docs/DEPLOYMENT_MIGRATION_POLICY.md` 執行。

## 10. License / Maintenance / Subscription 終止

終止不得：

- 刪除客戶資料作為即時處罰
- 遠端破壞 Backup
- 鎖住客戶依法 / 依約可取得的歷史資料
- 阻止合理 Export / Recovery

可以停止明確依賴有效合約的 Managed Service / Update / Support / Remote Operations；SaaS 可依方案停止 Interactive Access，但後續 Export / Retention / Purge 仍按正式 Offboarding Policy 執行。

## 11. Evidence

高影響 Offboarding 至少保存：

```text
tenant_id
deployment_id / deployment_mode
offboarding request / actor
effective time
export / migration result
credential revoke / reauthorization state
retention / purge decision
final purge result when applicable
```

Evidence 不保存 Secret 明文或其他 Tenant 內容。
