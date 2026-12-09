# SME Operating Assumptions

本文件定義 AI Box 的預設客戶營運假設。它描述所有 Domain 都應遵守的客戶現實條件，但不自行擴張 Hero Demo / Enterprise Knowledge v1 Release Gate；功能時序以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。

目前正式交付模式為 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。兩種模式都以低 IT 成熟度 SME 為主要設計對象，只是平台維運責任與 Infrastructure Ownership 不同；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. 目標客戶

AI Box 現階段主要服務 20～200 人中小企業。

不得假設客戶具備：

- 專職 IT / DevOps / SRE / Security 人員。
- 完整 Knowledge / Backup / Recovery 管理制度。
- 熟悉 Docker / Linux / PostgreSQL / PVE / OAuth 的管理員。
- 24×7 On-call。
- 能自行維護 Runbook、版本相容性、Restore Test 或 Connector Credential。

## 2. 不依賴客戶完美遵循流程

系統不能把「客戶一定會閱讀並記得所有文件 / 合約 / 技術步驟」當成安全前提。

重要授權、變更、Backup、Restore、Update、Permission Decision 與維護結果應在對應能力進入產品時自動留下必要 Evidence，不能只依靠口頭、Email 或工程師記憶。

這用來降低人員流動與操作疏漏造成的風險，不代表系統自行判定法律責任。

## 3. Managed-by-default

Customer-owned 不等於 Customer-operated。SaaS 則由 AI Box 承擔平台層 Runtime、Shared Infrastructure、Backup、Update、Monitoring 與基礎安全維運責任。

對已進入目前 Release / Maintenance Contract / SaaS Service 的能力，AI Box 應盡量代替 SME 處理必要技術維運，例如：

- 部署 / 初始化。
- Backup / Restore Test。
- Source / Credential Health。
- Update / Recovery。
- Product Health / Alert。
- 必要 Remote Support（進入對應 Roadmap Phase 後）。

完整 Fleet、Recovery Escrow Automation、Case / On-call / Remote Shell 等後續能力不因本原則存在就成為 Enterprise Knowledge v1 前置條件。

## 4. Backup / Recovery

不得把「客戶會自己備份、定期 Restore Test」當成可靠前提。

Enterprise Knowledge v1 至少要有系統化 Backup Policy、Health 與實際 Restore Test。

SaaS 的 Backup / Restore 必須能證明 Tenant-scoped Recovery，不得用整個 Shared Environment 可恢復代替單 Tenant 資料與設定的可恢復性驗證。

完整 Vendor Recovery Escrow、Customer KMS、進階 DR / Recovery Report 依對應 Domain Policy / Roadmap 產品化。

## 5. 交付模式責任

### SaaS

AI Box 持有並維運 SaaS Platform / Shared Infrastructure。客戶不需理解 PostgreSQL、Container、Queue、Runtime Upgrade 等平台操作；Tenant Admin 只處理產品設定、User / Permission、Knowledge Source 與其企業側 Credential / Authorization。

SaaS Shared Infrastructure 必須提供 Tenant Isolation、Resource Protection、Tenant-scoped Backup / Restore / Export / Offboarding 與必要 Incident Evidence。

### Customer-owned Cloud Private

客戶持有 Cloud Account / VPS / Storage；AI Box 可依授權與 Maintenance Contract 進行安裝、設定、Backup、Update、Monitoring 與故障處理。

### On-site

Hardware / NAS / Storage 屬客戶；AI Box 可依合約維護 PVE / VM / Docker Stack 與已購產品能力。

責任邊界應能以 Contract / Deployment Metadata 留下紀錄，但 Sellable v1 不要求先完成完整 Operations CRM。

## 6. Evidence-by-default

對已啟用的高影響能力，必要時保存：

```text
actor / requester / approver
time
resource
before / after（適用時）
result
reason
backup / recovery evidence（適用時）
policy / version
trace / event reference
```

無法確認操作者時使用 `UNKNOWN_ACTOR`，不得猜測。

SaaS Shared Operation 另需保存受影響 Tenant / Partition / Release Cohort，避免共用平台變更後無法確認影響範圍。

## 7. 保護客戶與供應商

- 高風險操作使用正式 Confirmation / Approval（當對應 Action Domain 啟用時）。
- Audit 不為事後說法修改既有事實紀錄。
- Backup / Restore / Update / Health 結果應有客觀 Evidence。
- SaaS 平台操作不得因方便而跨 Tenant 讀取不必要內容或 Secret。
- 合約責任仍由適用合約與專業意見處理，AI 不自行裁決。

## 8. UI 原則

一般 SME 應優先看到：

```text
功能是否正常
資料是否最新
備份是否受保護
是否已通過 Restore Test
Source / Credential 是否需要處理
目前需要客戶做什麼
```

Advanced View 再顯示 Queue、KMS、Schema、Runtime、Vector、Container 等技術細節。

SaaS Tenant Admin 不應被迫處理 Shared Platform 技術細節；Cloud Private / On-site 的 Advanced Operator View 則可依 Maintenance / Customer-managed 模式顯示必要部署資訊。

## 9. 不依賴人工文件保存正式狀態

當相關 Domain 進入產品後，重要狀態應存在可查的正式 Product State / Event 中，例如：

- Deployment / Release Version。
- Backup / Restore Status。
- Knowledge Source / Credential Health。
- Update History。
- Permission / Security Event。
- Maintenance / Support Metadata（後續）。
- SaaS Tenant Provisioning / Partition / Release Cohort Metadata（進入 SaaS Track 後）。

## 10. 目前兩種模式共用產品契約

`tenant_id`、Identity / Membership / Permission、Knowledge / ACL、Citation、Event / Audit、Secret Reference、Export / Retention 等核心語意在兩種目前交付模式保持一致。

Future SaaS 若通過新 Review，可以使用 Shared Infrastructure；Cloud Private / On-site 通常使用 Dedicated Customer Data Plane。Infrastructure Topology 不得改變使用者權限、Tenant Data Ownership 或 Stable Product ID。

## 11. 正式原則

- 以低 IT 成熟度 SME 作設計基準。
- 已進入產品的安全與維運能力應盡量由系統自動保護。
- Managed Service / SaaS Platform 減少客戶技術負擔。
- 安全預設不能因易用性取消 Permission / Audit / Credential Separation。
- Evidence 以客觀可追查為目標。
- 本文件描述營運假設，不自行擴張目前 Release Gate。
