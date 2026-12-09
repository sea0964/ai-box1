# 產品定位

AI Box 面向 20～200 人中小企業，提供 Enterprise AI、Enterprise Knowledge、Business Integration 與受控 Managed Delivery。

產品讓尚未有效導入 AI 的 SME 能直接從既有文件、Identity、通訊工具與企業系統開始使用 AI。成熟、可替換、可治理的通用能力優先整合；AI Box 自己掌握 Product Contract、Stable Identity、Permission、Knowledge Metadata、Evidence / Citation、Conversation、Connector State、Governance 與 Recovery Contract。

跨 Domain 原則見 `docs/PRODUCT_PRINCIPLES.md`；目前範圍見 `docs/CURRENT_SCOPE.md`；Release Timing 見 `docs/SPECIFICATION_AUTHORITY.md`、`docs/ROADMAP.md`。

## 1. 正式交付模式

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

兩種目前模式共用核心 Application / Schema / Stable ID / Identity / Permission / Knowledge / Conversation / Audit Contract。

`SAAS`、Billing、Multi-tenant SaaS 僅為 Future / Reserved，不是目前合法 `deployment_mode`、Release Requirement 或可販售模式。

### AI Box Enterprise Knowledge

目前正式產品 SKU 名稱為 `AI Box Enterprise Knowledge`，可採 `CUSTOMER_OWNED_CLOUD_PRIVATE` 或 `ON_SITE`。包含範圍、排除項目與驗收條件以 `docs/SELLABLE_KNOWLEDGE_V1.md` 為準；定價仍未核准。

ERP、CRM、LINE、Custom Workflow 是獨立加購項目。已有 Hero / 技術能力不代表自動包含於 SKU 或已完成交付驗收。

### Customer-owned Cloud Private

部署在客戶持有的 Cloud Account / VPS / VM，以 Dedicated Customer Data Plane 為主要方向；AI Box 可依 Maintenance Contract 提供 Managed Service。

### On-site

部署於客戶現場 Hardware / VM，以 Dedicated Customer Data Plane 為主要方向。若使用企業核准外部 BYOK Provider，授權 Context 仍可能送往該 Provider；On-site 不自動等於完全離線 AI。

## 2. 產品能力方向

### AI Workspace

Web / LINE 是目前第一階段入口，提供企業問答、Draft / Summary、Conversation、Citation 與 Identity-aware 使用體驗。其他 Channel 依 Roadmap /客戶需求擴充。

### Enterprise Knowledge

提供：

- Knowledge Base / Source / Document / Version。
- PDF / DOCX / XLSX / PPTX。
- Secure Retrieval / ACL-before-retrieval。
- Citation / Evidence / Freshness / Version。
- Conversation / Answer Status。
- Knowledge Source Sync / Reconcile。
- Basic Usage / Knowledge Quality。

Parser、Chunking、Embedding、Vector / Search、Workflow Engine 等 Commodity Capability 優先使用成熟可替換 Runtime；AI Box Own Permission / Runtime Mapping / Evidence locator / Citation / Product Readiness。

### Business Integration

長期支援 ERP / CRM / SQL / REST API、Email 與 Business Module。正式企業系統存取仍經 Gateway / Permission / Action Policy；LLM 不直接成為 ERP / Database Authorization Authority。

### AI Governance

長期包含 Permission Event、Security Event、Audit、Usage、Knowledge Quality、Evaluation、Reporting、Case 等。第一階段先完成 Permission / Citation / Answer Status / Basic Usage / Security View，不把完整 Governance Platform 提前當前置條件。

## 3. Hero Demo

第一個 Hero Demo：

> **企業資料 / 文件助手（Enterprise Document Assistant）**

必要概念：

```text
PDF / DOCX / XLSX / PPTX
→ AI Box Knowledge
→ Web / LINE
→ Identity / Membership / Role / ACL
→ ACL-before-retrieval
→ Answer + Citation
```

同時展示 Unauthorized sensitive query → `DENIED` → `permission.denied` Event → deterministic Alert Rule（符合條件時）→ Admin Security View，以及 Live Customer Upload。

正式 Acceptance 以 `docs/FIRST_HERO_DEMO.md`、`docs/HERO_DEMO_LIVE_UPLOAD.md` 為準。

## 4. Enterprise Knowledge Core v1

Hero 之後先形成可持續日常使用的 Core Product：

- Knowledge Admin。
- Manual Upload / Version / Readiness。
- Identity / Membership / ACL。
- Secure Retrieval / Citation / Answer Status。
- Conversation / Message。
- Event / Security minimum。
- Basic Usage / Knowledge Usage。
- Backup + actual Restore Test。
- Safe Update / Recovery。
- Capability Health / Alert。

Core 與 Connector Certification 分離。

## 5. 第一個付費 Pilot

第一個 Paid Pilot 不再硬性要求 Google Drive + NAS / SMB 同時完成。

正式原則：

```text
Paid Pilot Ready
= Enterprise Knowledge Core v1
+ 該客戶實際需要且已通過 Certification / Acceptance 的 Source
+ 該 Delivery Mode 最低交付驗收
```

因此：

- Google Drive 客戶可先用 Core + Google Drive。
- NAS 客戶可先用 Core + NAS / SMB。
- 約定只用 Manual Upload 的 Pilot 可在 Manual Upload / Core Acceptance 通過後進行。

這只是 Release Gate 分層，不自行創造新的 Pricing SKU。

## 6. Standard Enterprise Knowledge Bundle

完整標準 Bundle 方向：

```text
Enterprise Knowledge Core v1
+ Manual Upload Certified
+ Google Drive Certified
+ NAS / SMB Certified
```

Google Drive / NAS 的詳細 Certification 見 `docs/SELLABLE_KNOWLEDGE_V1.md` 與 Connector Policy。

Standard Bundle Ready 與某個 Delivery Mode Ready 分開判斷；Cloud Private、On-site 各自仍需通過 Deployment / Isolation / Operations Acceptance。

## 7. Product Data / Runtime Boundary

AI Box Own：

```text
Stable IDs
Identity / Permission
Knowledge Base / Source / Document / Version
Original upload / source mapping
Runtime Mapping / Readiness
Evidence locator / Historical Citation
Conversation / Message / Answer Status
Event / Audit / Alert
Connector Product State
Backup / Update / Health Product State
SecretStore boundary
```

Integrate：

```text
Authentication Runtime
Parser / OCR / Chunker
Embedding / Search / Vector / Rerank Runtime
Workflow / Model Runtime
OAuth / SMB / Storage protocol
Queue / Scheduler when needed
Backup Engine
Metrics Collector
```

產品不以自行開發 Commodity Infrastructure 的數量作差異化。

## 8. Enterprise Knowledge Security

硬規則：

```text
Identity / Membership
→ PermissionScope
→ authorized Retrieval candidates
→ authorized Context only
→ Model Runtime
→ Citation Integrity / Answer Decision
```

- 無權內容不得進 Candidate / Reranker / LLM Context。
- Runtime / LLM 不具有 AI Box Authorization Authority。
- LLM 不創造 Citation locator。
- Historical Conversation / Citation 不依賴 Dify / Vector Runtime 長期存在。

## 9. Business Integration 後續

Knowledge Core / Paid Pilot / Standard Bundle 穩定後，再依實際付費需求加入：

```text
OneDrive / SharePoint
ERP / CRM / Database LIVE_QUERY
Quotation / Sales / Service Business Modules
Email / Teams
Action / Approval
```

第一個正式 ERP / CRM Connector 與第一個 Business Module 尚未定案，需另外完成產品需求與安全邊界決策，不由公開候選預先承諾。

## 10. 商業化原則

Pricing / Packaging、Hardware SKU、Support Tier，以及 Future SaaS Subscription 等由正式商業決策管理，不硬編碼進 Knowledge / Identity / Permission Domain。

產品規劃優先：

```text
客戶能理解的價值
+ 可重複交付
+ 安全
+ 可恢復
+ 小團隊可長期維護
```

而不是堆疊底層平台複雜度。
