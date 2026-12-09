# Roadmap / 產品方向

本文件描述產品能力的相對順序，不承諾公開發布日期、售價、客戶交期或未驗收能力。

目前交付模式為 `CUSTOMER_OWNED_CLOUD_PRIVATE` 與 `ON_SITE`；`SAAS`、Billing 與 Multi-tenant SaaS 為 Future / Reserved。產品權威以 [CURRENT_SCOPE.md](CURRENT_SCOPE.md)、[PRODUCT_PRINCIPLES.md](PRODUCT_PRINCIPLES.md) 及對應 Release Gate 為準。

## 目前能力順序

1. 企業文件助手的 Hero vertical slices：Manual Upload、Google Drive、NAS / SMB 與 Web / LINE。
2. Enterprise Knowledge Core：Tenant / Identity / ACL、授權前置檢索、Citation、Conversation / Message、Error / Denied / Audit 與原始資料生命週期。
3. 核心維運：Secret Recovery、Backup / Restore、Update / Migration、Health 與可恢復的 Runtime rebuild。
4. 第一個 Paid Pilot：Core 加上該客戶實際需要、已通過對應驗收的來源。
5. Connector Certification 與標準 Enterprise Knowledge Bundle。
6. Cloud Private / On-site 的可重複交付與硬化。

未被特定 Pilot 使用的 Connector 不因存在長期規劃而阻塞該 Pilot；Connector Certification、Core Gate 與 Delivery Gate 分別判定。

## 後續方向

Enterprise Integration、ERP / CRM、Business Modules 與完整 Governance / Operations 只有在其需求、產品邊界、安全／第三方條款與時序重新完成審查後才進入實作。Future SaaS 也需要獨立的 Tenant Isolation、資料區域、Backup / Restore、Migration 與依賴授權驗證。

私有 Management 的實作與營運資料不屬這個公開候選。Customer Data Plane 不得因 Management 斷線失去既有產品核心功能、資料存取、Backup / Recovery 或 Export 路徑。

## 驗收狀態

本路線圖不宣稱 Hero Demo、Paid Pilot、正式售價或 Customer Release 已通過。每個能力須以實際版本、測試及完整操作結果驗證，見 [DEVELOPMENT_SPRINT_PLAN.md](DEVELOPMENT_SPRINT_PLAN.md) 與 [PUBLIC_PREPARATION.md](PUBLIC_PREPARATION.md)。
