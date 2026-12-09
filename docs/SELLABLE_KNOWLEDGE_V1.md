# AI Box Enterprise Knowledge v1 / Paid Pilot 與標準可銷售 Gate

本文件定義 Hero Demo 之後，AI Box Enterprise Knowledge 如何從 Core Product 進入第一個付費 Pilot，以及何時形成完整 Standard Enterprise Knowledge Bundle。

本文件只定義產品 / Release Acceptance，**不自行創造 Pricing SKU 或對外價格**。本公開候選不包含內部報價、商業簽核或客戶資料；商業Packaging與價格仍須正式權利人／業務決策，不能由產品文件推定批准。

ERP / CRM / Quotation Assistant 不作 Enterprise Knowledge Core / Paid Pilot 前置條件。

## 0. 正式 SKU Boundary

目前正式產品 SKU 名稱：`AI Box Enterprise Knowledge`。

部署方式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

Included capability 只有通過本文件與對應 Delivery Acceptance 的部分：

- Enterprise Knowledge Core、Manual Upload、Secure Retrieval / Citation、Web、Identity / ACL。
- 客戶核准的 BYOK / Model Endpoint。
- Basic Usage Evidence、Customer Data Export。
- Customer-controlled Backup + Actual Restore Test。
- Health、Update 與 Recovery Contract。

下列為獨立加購，不因程式庫已有技術實作就自動包含：

```text
ERP
CRM
LINE
Custom Workflow
```

Hero Demo 的 LINE 展示不代表 LINE 包含於可銷售 Core；只有客戶另行採購並啟用 LINE 加購後，LINE Account Linking、LINE 問答與 LINE capability health 才進該交付的 Acceptance。

Acceptance 必須同時證明 required Product capabilities、Customer Data Export、Usage Evidence、Backup + Actual Restore Test、所選 Delivery Mode 與正式 Release promotion requirement。未有真實 evidence 時不得標為 `READY`。

## 1. 產品目標

讓 20～200 人 SME 可以把既有公司文件接入 AI Box，讓員工透過 Web（以及另行採購時的 LINE），在企業 Identity、Membership、Role、ACL、Citation、Audit 與 Managed Operations 邊界下日常使用企業 AI。

第一個付費 Pilot 必須能真實驗證客戶價值與安全性，不只是 Demo；但不要求客戶未使用的 Connector 先全部完成。

## 2. Release Gate 分層

```text
Hero Demo Ready
↓
Enterprise Knowledge Core v1
↓
Paid Pilot Ready
  = Core + 該 Pilot 實際需要的 certified source
↓
Connector Certification 持續完成
↓
Standard Enterprise Knowledge Bundle Ready
  = Core + Manual Upload + Google Drive + NAS/SMB 全部通過正式 Acceptance
```

### 原則

- Core Product 與 Connector Capability 分離。
- Google Drive 客戶不必等待 NAS 才能進付費 Pilot。
- NAS 客戶不必等待 Google Drive 才能進付費 Pilot。
- 若 Pilot 約定只使用 Manual Upload，也可在 Core / Manual Upload Acceptance 完成後進行。
- Paid Pilot Ready 不等於所有 Connector / Delivery Mode / GA Packaging 都完成。
- Standard Bundle 可以要求 Google Drive + NAS/SMB 全部完成，但不反向阻塞更早的付費價值驗證。

## 3. Enterprise Knowledge Core v1

Core v1 是與來源無關的共用產品能力。

至少包括：

### Knowledge Domain

```text
Knowledge Base / Source / Document / DocumentVersion
Manual Upload
Original file lifecycle
Product Readiness
Runtime Mapping
Evidence / Citation Mapping
Delete / de-index / reprocess via new version
```

Manual Upload 必做格式：

```text
PDF
DOCX
XLSX
PPTX
```

UI Status：

```text
UPLOADING
PROCESSING
READY
FAILED
```

`READY` 必須表示實際 secure retrieval + citation mapping 可用，不是只上傳或 parser 成功。

### Secure Retrieval / Answer

- ACL-before-retrieval。
- 無權 Evidence 不得進 Candidate / Reranker / LLM Context。
- Replaceable Retrieval Runtime。
- Cross-document Answer。
- Excel / Table representative queries。
- Citation / Source / locator。
- Source Version / Freshness when meaningful。
- Conflict / Limitation。
- Answer Status / No-source handling。
- Draft / Summary 等無正式 Side Effect output。
- BYOK Model Endpoint / approved runtime。

### Conversation

AI Box Own：

```text
Conversation
Message
Historical Message Citation
Answer Status
```

Runtime log / Dify conversation 不作 Product SOT。

### Identity / Permission / Security

- AI Box User。
- Tenant Membership。
- Role / Department。
- Identity Link。
- Knowledge ACL。
- Permission Denied = `DENIED`。
- `permission.denied` Event / Audit。
- 高敏感 / 重複拒絕 deterministic Alert Rule。
- 最小 Admin Security View / Notification capability。

### Knowledge Admin

一般 SME 管理員至少可以：

```text
Knowledge Base / Source / Document list
Upload / status
Delete / de-index
Reprocess through new DocumentVersion
ACL / Scope
Failed processing / runtime error
Source health / freshness when source exists
User / Membership / Role / Department
Security Event / Alert
Model Endpoint / BYOK necessary settings
```

不要求管理員理解 Dify、Vector DB、Embedding、Parser、Queue 等 Runtime 細節。

## 4. Core Managed Operations Minimum

付費 Pilot 不得只靠 Demo 級維運。

### Backup / Restore

Authoritative Scope 至少包括：

```text
AI Box Product PostgreSQL
Authentication / Keycloak security state
AI Box-owned Uploaded Originals
Configuration / Release metadata
Secret ciphertext / metadata + recovery/rebind path
```

至少完成一次可驗證 Restore Test。Derived Dify / Vector Runtime 可有 Accelerator Backup，但必須存在 Runtime Rebuild Path。

### Update

至少具備：

```text
Version / Runtime Profile
→ Compatibility / Pre-check
→ Backup / Recovery Point
→ Update
→ Smoke
→ ACL / Citation regression when relevant
→ Observation
→ Failure Recovery / Rollback or Runtime Replacement
```

### Health / Alert

Customer-facing 至少監控能力：

```text
Application
Identity
Knowledge Runtime
Model Provider / Endpoint
Manual Upload Storage
Backup
Database / Storage
```

啟用 Connector 後再加該 Source / Connector Health。
另行採購並啟用 LINE 加購後，再加 LINE capability health。

底層 Dify worker / Redis、queue、parser process、vector backend 屬 Operator telemetry，不要求客戶理解。

### Basic Usage / Knowledge Usage

至少提供：

- Active Users。
- Question / Answer Count。
- Answer Status 分布。
- Knowledge Base / Source / Document 基本使用量。
- Citation / Source usage。

第一版可直接由 `messages / message_citations` 聚合，不要求完整 Reporting Warehouse / Scheduled Reports / Case Workflow。

## 5. Manual Upload Certification

Manual Upload 作為 Core 基礎來源，至少通過：

- PDF / DOCX / XLSX / PPTX。
- Original immutable storage / hash / version。
- `PRIVATE_TO_CREATOR` safe default when no explicit sharing scope。
- Evidence locator：PDF Page、PPTX Slide、XLSX Sheet /必要 Row/Column、DOCX usable section/heading。
- Runtime ingest / mapping / secure retrieval / citation probe。
- New version Build → Validate → Switch；失敗保留 Last Known Good。
- Delete / de-index 退出 active retrieval。
- Physical Purge 不被一般 UI 誤觸。
- Backup / Restore 覆蓋 AI Box-owned Original。

## 6. Google Drive Certification

Google Drive 是 Standard Bundle 正式 Source，但其 Certification 不阻塞不使用 Google Drive 的 Paid Pilot。

至少支援：

- 一般 SME 受權使用者 OAuth；不要求 Workspace Super Admin / Domain-wide Delegation。
- Least-privilege read-only default。
- 明確 Drive / Folder Scope；OAuth 可見範圍不等於 AI Box 自動納入範圍。
- Initial Scan。
- Incremental Change Detection / Sync。
- Full Reconcile。
- Stable Google Object ID Mapping。
- Rename / Move / Modify / Confirmed Delete。
- Source Version / Modified Time / Sync Time。
- Source Health / Freshness。
- Credential Revoke / Auth Failure / Reauthorization state。
- ACL Mapping；Connector credential 可讀不等於所有 AI Box User 可讀。
- Google Docs / Sheets / Slides 使用官方 API export / content access 轉成 EvidenceNormalizer 可處理格式 / structure。
- Source unavailable / auth failure 不誤判 mass delete。

Google Drive 不得退化成「管理員手動下載再重新 Upload」。

## 7. NAS / SMB Certification

NAS / SMB 是 Standard Bundle 正式 Source，但其 Certification 不阻塞不使用 NAS 的 Paid Pilot。

至少支援：

- Read-only credential。
- 指定 Share / Folder。
- Initial Scan。
- Incremental Change Detection。
- Full Reconcile。
- Include / Exclude。
- Modify / Rename / Move / Delete semantics 依實際 SMB transport 能力定義並測試。
- Folder-to-AI-Box ACL Mapping。
- Source Health / Freshness。
- Last Known Good state。
- Source unavailable / auth failure 不誤判 mass delete。
- 不要求客戶把 SMB / NAS 暴露 Public Internet。

AI Box 不自行實作 SMB protocol；使用成熟 transport/client。

## 8. Paid Pilot Ready

```text
PAID_PILOT_COMMERCIAL_PREREQUISITES = HERO_DEMO_ACCEPTANCE, AI_BOX_ENTERPRISE_KNOWLEDGE_SKU_BOUNDARY, FORMAL_QUOTATION_APPROVAL, SUBSIDY_INTERNAL_EXTERNAL_BOUNDARY, PAID_PILOT_ACCEPTANCE_CHECKLIST
```

以上五項都必須有真實 evidence 且經適用 Review，不能由 SKU 名稱、scope 文件或測試存在推導完成。
Pricing 仍是 DRAFT / NOT APPROVED / DO NOT QUOTE；本文件不選擇價格。AI Box 只整理自身可控制的產品、Evidence 與 Compliance
資料，補助資格由當時有效外部規則與主管機關判定，不由 `TW_GOV_ELIGIBLE` 或 AI Box 自行宣稱。正式報價與
Quotation Assistant 是不同事項，後者仍不進目前實作。

某客戶可以進付費 Pilot，至少需要：

1. Hero Demo 共用核心能力已通過相關 Acceptance。
2. Enterprise Knowledge Core v1 已通過。
3. 該 Pilot 實際使用的 Source 已完成對應 Certification / Pilot-specific Acceptance。
4. 客戶自己的 Identity / ACL / Source Scope 已設定並測試。
5. Permission Negative Case / Cross-tenant Case 通過。
6. Backup / Restore Test、Update Recovery、Health / Alert minimum 可用。
7. 實際客戶資料可完成正常 Query + Citation；無來源 / 無權情境 fail closed。
8. Customer Release 使用的 third-party component / version 已完成必要 License / Security / Distribution Review。
9. 該 Delivery Mode 自己的最低 Deployment Acceptance 已通過。

**不要求另一個未使用 Connector 先完成。**

未使用 Connector 不阻塞該 Pilot；已使用的 Source 仍須通過其 Pilot-specific Acceptance／Certification。

## 9. Standard Enterprise Knowledge Bundle Ready

標準 Bundle 至少要求：

```text
Enterprise Knowledge Core v1
+ Manual Upload Certified
+ Google Drive Certified
+ NAS/SMB Certified
```

並完成：

- Standard Admin UX。
- Basic Usage / Knowledge Usage。
- Backup / Restore / Runtime Rebuild evidence。
- Safe Update / Recovery。
- Capability Health / Alert。
- Production-safe runtime profile / secret preflight。
- Third-party inventory / notices / license review。
- Capacity benchmark / supported sizing guidance。

實際 Pricing、Connector 是否包含在 Basic / Premium 方案、建置費 / 月費 / 年費，仍由 Commercial Decision 決定。

## 10. First Version 明確不要求

不阻塞 Core / Paid Pilot：

- OneDrive / SharePoint（有首批付費需求可提前做 Certification）。
- ERP / CRM / Database LIVE_QUERY。
- Quotation Assistant。
- 正式 Email Send / Financial Action。
- 完整 Agent / MCP Tool Catalog。
- 完整 Reporting / Case Management Suite。
- 完整 Fleet / Operations CRM。
- SaaS-specific Billing / Shared Operations。
- Local GPU / Local LLM。
- 完整 DLP / SIEM / WORM。

## 11. 正式決策摘要

1. Enterprise Knowledge Core 與 Connector Certification 分離。
2. Paid Pilot = Core + 客戶實際需要的 certified source，不要求未使用 Connector 全完成。
3. Standard Bundle = Core + Manual Upload + Google Drive + NAS/SMB 全部通過。
4. ERP / CRM / Business Module 不作前置條件。
5. AI Box Own Permission / Citation / Conversation / Product State；Parser / Retrieval / Workflow 等成熟能力優先整合。
6. 本文件不定 Pricing SKU；商業 Packaging 另行批准。
