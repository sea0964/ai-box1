# Current Product Scope / 目前正式產品範圍

本文件只定義 AI Box 現階段正式產品方向、交付模式、Release Gate 與開發優先順序。具體 Runtime / Library / Queue / Vector / Parser 選型不得在本文件形成永久產品契約；實際選型由 Technical BOM、Runtime Manifest 與相容性審查管理。文件權威規則見 `docs/SPECIFICATION_AUTHORITY.md`。

## 1. 正式交付模式

AI Box 目前正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

```text
CURRENT_DELIVERY_MODES = CUSTOMER_OWNED_CLOUD_PRIVATE, ON_SITE
SAAS = FUTURE_RESERVED
BILLING = FUTURE_RESERVED
MULTI_TENANT_SAAS = FUTURE_RESERVED
```

兩種目前模式共用同一套核心 Product Contract、Stable ID、Identity / Membership / Permission、Knowledge、Conversation / Citation、Audit、Secret 與 Product State 語意。差異集中在部署位置、Infrastructure Ownership、資料邊界與維運責任。

`deployment_mode` 是穩定產品欄位。新增或恢復任何模式必須重新進 Product Decision / Specification Review。

目前 Bootstrap、API、runtime config 與新 DB row 只接受 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。SaaS Tenant Provisioning、Shared Operations、Billing / Subscription、Data Residency、Offboarding 與 shared isolation 均屬 Future / Reserved，不阻塞目前私有化交付。

## 2. Future / Reserved：SaaS

下列僅保存未來方向，不構成目前 Requirement、合法 `deployment_mode`、已支援 topology 或可販售聲明：

```text
AI Box managed cloud
→ shared or partitioned AI Box application tier
→ tenant-isolated Product State / Data
→ approved tenant-safe runtime boundary
```

Future SaaS 若正式啟動，仍必須沿用 AI Box `tenant_id`、Stable ID、RBAC / ACL、Retrieval Permission、Conversation / Citation、Audit、SecretStore 與 Backup / Restore Contract。

第三方 Runtime 是否可以跨 Tenant Shared，必須在 Future Track 重新通過 License、Security、Data Boundary、Isolation、Capacity 與 Backup / Restore Review。Dify 若未取得符合該使用情境的授權，不得建立未授權的跨客戶 Shared Multi-tenant Runtime。

## 3. Customer-owned Cloud Private

標準模式：

```text
Customer-owned Cloud Account / VPS / VM
→ supported Linux host
→ containerized Dedicated AI Box Customer Data Plane
→ approved dedicated runtime capabilities
```

客戶原則上持有並直接支付 Infrastructure Account / VPS / Storage / Backup Target / Domain 等資源；AI Box 可依 Maintenance Contract 提供安裝、設定、Backup、Update、Monitoring、Remote Maintenance 與 Support。

Customer-owned 不代表 Customer-operated。

## 4. On-site AI Box

標準模式：

```text
Customer Site
→ Customer-owned Hardware
→ supported virtualization / Linux host
→ containerized Dedicated AI Box Customer Data Plane
```

正式業務資料、Knowledge Runtime 與內網 Connector 可位於客戶現場。若使用企業核准的外部 Model Provider，授權後的 Context 仍可能送往該 Provider；On-site 不自動等於所有資料完全不離開公司。

## 5. Product / Runtime Boundary

AI Box 自己掌握：

- Tenant / Deployment / Instance Stable Identity。
- User / Membership / Role / Department / Identity Link。
- Knowledge Base / Source / Document / Document Version。
- Source Mapping、ACL、Permission Scope。
- Original File ownership（AI Box-owned upload 時）。
- Runtime Mapping / Product Readiness。
- Conversation / Message / Citation / Answer Status。
- Event / Audit / Alert。
- Connector Sync State / Health / Freshness。
- Backup / Recovery / Update / Health 的產品 Contract、State 與 Evidence。
- SecretStore / Credential Reference。

Parser、OCR、Chunking、Embedding、Vector / Search、Workflow Engine、Model Runtime、OAuth Protocol、SMB Protocol、Backup Engine、Metrics Collector、Queue 等 Commodity Capability 優先使用成熟、可替換元件，不因目前選定某一實作就成為 AI Box 永久產品資料模型。

第三方 Runtime / Provider / Cloud / Source ID 只作 Mapping，不作 AI Box Stable ID。

## 6. Enterprise Knowledge Runtime 原則

Enterprise Knowledge 的正式安全鏈：

```text
User / Channel
→ AI Box Identity / Membership
→ AI Box Permission Scope
→ authorized runtime mappings
→ approved retrieval runtime
→ AI Box Context Builder
→ approved Answer Workflow / Model Runtime
→ AI Box Response Contract / Citation Integrity / Answer Status
→ AI Box Message / Citation
```

要求：

- ACL 必須在 Retrieval Candidate 形成前生效。
- 無權內容不得進 Reranker 或 LLM Context。
- LLM / Workflow Runtime 不具有 AI Box Authorization Authority。
- Citation 不得由 LLM 自行創造；必須映射到實際授權 Evidence。
- Runtime 的 chunk / embedding / vector / internal workflow log 屬 Derived State，可重建且不得取代 AI Box Product SOT。
- Historical Conversation / Citation 不依賴第三方 Runtime 長期存在。

目前採用哪個 Parser、Retrieval Runtime、Vector Backend、Queue 或 Worker 由 Technical BOM / Runtime Manifest 定義，不在本文件固定。

## 6A. Compliance Profile 與 Customer Evidence

目前正式 Profile 為 `STANDARD / TW_GOV_ELIGIBLE`。`TW_GOV_ELIGIBLE` 依 versioned authority evidence 驗證 Model / Provider origin、processing / storage / DR region、第三方資安檢測、Customer Data Export、Usage Evidence 與 Actual Restore Test；不硬編碼供應商名單，也不代表取得政府補助、工具庫資格或認證。

Customer Data Export 與 Backup 只能進入客戶指定的本機、NAS、客戶 Cloud / Storage 或由客戶控制的其他 target；Management Platform 只保存必要健康度、release、證書／密鑰恢復與服務 metadata，不接收 Customer private data backup payload。詳細 contract 見 `docs/TW_GOV_COMPLIANCE_PROFILE_POLICY.md`、`docs/RETENTION_EXPORT_POLICY.md` 與 `docs/BACKUP_RECOVERY_POLICY.md`。

## 7. Release Gates

### Hero Demo Ready

第一個 Hero Demo = **企業資料 / 文件助手**。

```text
HERO_DEMO_MANDATORY_CAPABILITIES = MANUAL_UPLOAD, GOOGLE_DRIVE, NAS_SMB, LINE
HERO_DEMO_ACCEPTANCE_DIMENSIONS = DATA_ENTRY_OR_INGEST, INCREMENTAL_UPDATE, PERMISSION_DENIAL, QA, CITATION, AUDIT
HERO_DEMO_SCRIPT_REFERENCE_DURATION_MINUTES = 10..15
HERO_DEMO_ACCEPTANCE_DURATION_HARD_LIMIT = NONE
HERO_DEMO_ACCEPTANCE_RECORD_ACTUAL_DURATION = REQUIRED
HERO_DEMO_ACCEPTANCE_EVIDENCE = COMMIT_SHA, AUTOMATED_TEST_RESULTS, DEMO_ACCEPTANCE_RECORD
HERO_DEMO_VERTICAL_SLICE_REQUIRED = true
FORMAL_CONNECTOR_CERTIFICATION_STILL_SEPARATE = true
```

正式範圍見：

- `docs/FIRST_HERO_DEMO.md`
- `docs/HERO_DEMO_LIVE_UPLOAD.md`

最低成果包括：Manual Upload、Google Drive selected scope、NAS／SMB selected scope、PDF／DOCX／XLSX／PPTX、
Web + LINE、Identity／ACL、ACL-before-retrieval、Citation、Draft、`DENIED`、`permission.denied`、最小 Security
Alert／Admin View。四項 mandatory capability 都必須以實際 commit 與 automated tests 通過六維 acceptance matrix，
再以記錄實際耗時與人工介入的完整、可重跑 acceptance record 證明；10–15 分鐘僅為腳本參考長度，文件對齊本身不代表完成。

Google Drive／NAS-SMB 的 Hero vertical slice 與正式 Connector Certification 分離；ERP／CRM 不進目前 Hero Gate。

目前實際狀態：

```text
GOOGLE_DRIVE_IMPLEMENTATION = NOT_PROVEN_BY_SCOPE_ALIGNMENT
NAS_SMB_IMPLEMENTATION = NOT_PROVEN_BY_SCOPE_ALIGNMENT
HERO_DEMO_READY = NOT_YET_ACCEPTED
PAID_PILOT_READY = NOT_YET_ACCEPTED
FORMAL_QUOTATION = NOT_YET_APPROVED
SUBSIDY_ELIGIBILITY = EXTERNAL_NOT_CLAIMED
```

### Paid Pilot Ready

Paid Pilot 用來驗證真實客戶價值，不要求所有未被該客戶使用的 Connector 先完成。

最低要求：

```text
Hero Demo capabilities
+
Enterprise Knowledge Core safety / operations minimum
+
該 Pilot 實際需要且已通過對應 Certification 的 Knowledge Source
```

例如只使用 Google Drive 的 Pilot，不因 NAS Connector 尚未完成而被阻塞；只使用 NAS 的 Pilot 亦同。若 Pilot 約定只使用 Manual Upload，則 Manual Upload 必須達到該 Pilot 的正式資料、權限、Backup / Recovery 與日常管理要求。

Paid Pilot Ready 不自動等於完整 Standard Bundle / GA Packaging Ready。

2026/12 Paid Pilot commercial prerequisite：

```text
PAID_PILOT_COMMERCIAL_PREREQUISITES = HERO_DEMO_ACCEPTANCE, AI_BOX_ENTERPRISE_KNOWLEDGE_SKU_BOUNDARY, FORMAL_QUOTATION_APPROVAL, SUBSIDY_INTERNAL_EXTERNAL_BOUNDARY, PAID_PILOT_ACCEPTANCE_CHECKLIST
ERP_CRM_CURRENT_IMPLEMENTATION_INVESTMENT = NONE
BILLING_CURRENT_IMPLEMENTATION_INVESTMENT = NONE
SAAS_CURRENT_IMPLEMENTATION_INVESTMENT = NONE
```

`AI Box Enterprise Knowledge` SKU boundary 沿用 `docs/SELLABLE_KNOWLEDGE_V1.md`；正式售價／報價仍須獨立批准。
AI Box 只整理自身可控制的產品、Evidence 與 Compliance 資料；補助資格、工具庫／政府認定與核准由當時有效
外部規則與主管機關決定。Paid Pilot checklist 在完成並留下真實驗收證據前不得標記 Ready。

### Enterprise Knowledge Core v1

Core v1 是與來源無關的共用產品能力，至少包括：

- Knowledge Base / Source / Document / Version 管理。
- Manual Upload 基礎能力。
- Identity / Membership / ACL。
- Secure Retrieval / Citation / Answer Status。
- Conversation / Message。
- Source Health / Freshness Contract。
- Basic Usage / Knowledge Usage。
- Backup + Restore Test。
- 可恢復 Update。
- Basic Health / Alert。
- 正式 Customer Release 的 Third-party Component Review。

### Connector Certification

Connector 能力獨立認證，不把未使用 Connector 變成其他客戶的串行依賴。

至少分開管理：

```text
MANUAL_UPLOAD_CERTIFIED
GOOGLE_DRIVE_CERTIFIED
NAS_SMB_CERTIFIED
```

後續 OneDrive / SharePoint / ERP / CRM / Database 等也沿用相同模式。

### Standard Enterprise Knowledge Bundle Ready

當 Enterprise Knowledge Core v1 + Manual Upload + Google Drive + NAS / SMB 均通過正式 Acceptance，可標記標準 Enterprise Knowledge Bundle Ready。

實際 SKU、Pricing、哪些 Connector 包含於哪個商業方案，仍由 Approved Commercial Decision 決定；Release Gate 不自行創造收費方案。

## 8. Delivery Readiness

產品能力 Ready 與交付模式 Ready 分開。

某一種目前 Delivery Mode 是否可正式販售，必須通過該模式自己的 Deployment / Isolation / Operations Acceptance。Cloud Private、On-site 不得互相借用另一種模式已驗收的結果宣稱自己 Ready。

## 9. 正式開發順序

```text
Hero Demo
→ Enterprise Knowledge Core v1
→ first Paid Pilot with required certified source
→ Google Drive / NAS-SMB Connector Certification（依實際客戶優先）
→ Standard Enterprise Knowledge Bundle
→ Cloud Private / On-site 可重複交付標準化
→ ERP / CRM / Database Integration
→ Business Modules
→ 更完整 Governance / Operations
```

Connector 順序可以依首批付費客戶需求調整，不改變 Core Product Contract。

### 私有Management邊界

私有Management的設計與實作不屬本公開候選，也不是Hero／Knowledge Core／Connector的前置。任何未來受控維運仍須獨立完成權限、資料邊界、安全與Delivery Acceptance，不得因公開文件整理而獲得Customer Deployment權限。

Customer Data Plane在沒有Manager連線時仍須保留既有Core能力、Backup／Recovery與Export；具體界線見`PLATFORM_BOUNDARIES.md`。

## 10. Migration Scope

目前優先實作：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

Future SaaS ↔ Dedicated 的 Tenant-scoped Export / Import、Secret Rebind、Connector Reauthorization、Cutover / Rollback 只有在 Future Track 正式重啟後才設計，不阻塞目前 Hero / Core / Paid Pilot 驗證。

## 11. 正式原則

- 兩種目前交付模式共用核心產品契約，不建立兩套產品。
- Product Scope 不硬綁 Queue、Vector、Parser、Runtime 等可替換實作。
- AI Box Own Product Contract；Commodity Capability 優先 Integrate。
- ACL-before-retrieval、Citation Integrity、Stable Identity、Backup / Recovery 不因 Runtime 替換而改變。
- Paid Pilot 與 Connector Certification 分離；不要求未被該客戶使用的 Connector 阻塞首筆付費驗證。
- Standard Bundle 可要求完整 Connector 組合，但不反向污染 Core Product Gate。
- Future SaaS / Billing / Shared Operations 不提前進入目前 Enterprise Knowledge Requirement。
