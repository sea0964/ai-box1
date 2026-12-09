# 產品預設與可設定原則

本文件定義 AI Box 的安全預設與可設定 Policy。它不自行決定功能何時進入產品；Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Release Gate 與 `docs/ROADMAP.md` 為準。

正式交付模式：

- `CUSTOMER_OWNED_CLOUD_PRIVATE`
- `ON_SITE`

兩種目前模式共用產品層預設；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved，不提前擴張 Hero Demo / Enterprise Knowledge v1。

## 1. 共通原則

- 提供安全且實用的預設值。
- Policy 與程式流程分離。
- 重要設定版本化並 Audit。
- 一般 SME 不需要先理解 RBAC、DLP、Retention、Model Router、Vector Engine 等技術細節才能使用產品。
- 進階能力不能因未來可能需要而阻塞目前 Release。
- 兩種目前交付模式不得形成互不相容的 User / Permission / Knowledge / Audit 語意。

## 2. UX / 風險提醒

一般 UI 使用繁體中文與台灣企業用語；API / Schema / Protocol / 第三方產品名稱維持英文。

提醒依實際影響分級：

- Low：不跳強警告。
- Medium：說明影響 / Preview / Recovery。
- High：明確說明最壞後果，要求再次確認，必要時 Re-auth / MFA / Approval。

AI 可以把技術狀態轉成白話建議，但不能降低 deterministic Permission / Policy / Risk Rule。

## 3. Conversation Visibility

長期預設：

- Employee：只看自己的完整對話。
- Department Manager：預設看部門統計、Gap、趨勢，不自動看部屬完整對話。
- Auditor / Compliance：依授權查看完整 Conversation / Security Event。
- IT Admin：管理系統，不因角色自動取得業務明文。
- Tenant Admin：完整內容可見性由 Tenant Policy 控制。
- Vendor Support / Operations：一般維運權限不自動取得客戶內容。

查看他人完整 Conversation 必須 Audit。

可保留模式：

```text
STRICT
MANAGED
OPEN_ADMIN
```

新 Tenant 預設 `STRICT`。

## 4. Knowledge ACL

支援：

```text
TENANT_WIDE
DEPARTMENT
ROLE
SELECTED_USERS
PRIVATE_TO_CREATOR
```

未明確設定 Knowledge Base 權限時，預設：

```text
PRIVATE_TO_CREATOR
```

Document 預設繼承 Knowledge Base ACL，可做明確 Override。

External Source 若能可靠取得並映射來源 ACL，可繼承；無法可靠映射時不得擴大可見範圍。

Retrieval 必須先套 ACL，再搜尋 / Rerank / 送模型。

### Dedicated NAS 資料區 ACL（2026-09-30 修訂候選，待獨立 Review）

`Plan-Item: DEMO-NAS`。只限既有 Dedicated Whole Share NAS Source；Tenant Admin 可選既有同 Tenant
MEMBERSHIP／DEPARTMENT／ROLE。DRAFT 不授權；ACTIVE 是明確 Source override，只承認當前政策的受管
document grant 與 provenance，不與 legacy／unmanaged ACL union，也不 fallback KB。REVOKED 是有效
deny-all authority，不因 active grant 歸零而重新繼承 KB。沒有 effective Source policy 時保持現有行為。
完整狀態、首次明確取代、競態與復原契約見 `KNOWLEDGE_SOURCE_CONNECTORS.md` 的同名段落。
此候選不改 Upload／Drive／一般 Document 預設；未完成本切片 Review 前不授權 Product coding。

## 5. Answer / Issue

正式 Answer Status：

```text
ANSWERED
PARTIAL
UNVERIFIED
NO_SOURCE
TOOL_FAILED
DENIED
UNANSWERED
```

- `NO_SOURCE`：真正缺少可用企業來源。
- `TOOL_FAILED`：Technical / Connector Issue，不算純 Knowledge Gap。
- `DENIED`：Permission / Security Event，不算 Knowledge Gap。

對外優先呈現 Citation、Evidence、Freshness、Conflict、Limitation 與 Answer Status；不得把未校準 Similarity / Rerank / LLM Score 顯示成精確 Confidence。

## 6. AI Action / Approval

`L0 / L1 / L2 / L3` 只作 UX Classification。

正式後端使用：

```text
effect
initiation
approval_mode
risk_level
```

目前正式 Approval Mode：

```text
NONE
USER_CONFIRM
ROLE_APPROVAL
TWO_PERSON
```

Future reserved：

```text
MANAGER_APPROVAL
```

`TWO_PERSON` 雖是正式 enum，只能用於 `ACTION_POLICY_ENGINE.md` 已核准的 purpose-closed selector 與其 current
versioned manifest；其他 Domain 不因 enum 存在取得雙人批准能力。Phase B / C / D 或 Customer-local 候選仍須各自
Specification / Runtime Manifest Review 通過後才能實作或啟用。

高財務、高敏感、不可逆、大量刪除等動作採強安全預設；具體 Business Action 只有在對應 Connector / Business Module 進入 Roadmap 後才實作。

## 7. External Model

預設 BYOK。

`STANDARD` 模式允許企業核准 Provider 處理授權 Context，前提是已完成 Identity / Permission / Context Filter。

`PROTECTED / PRIVATE`、Local DLP / Classification / Mask / Redact 屬後續可插拔能力，除非 Release Gate 明確提前。

## 8. Identity

AI Box `user_id` 是穩定人員 ID；Google / Microsoft / LINE / Email 等第三方識別只作 `Identity Link`。

新 Tenant 預設 Invitation-only。

Hero Demo 的 LINE Linking Requirement 以 Hero Release Gate 為準；Enterprise Knowledge v1 只有客戶另行採購 LINE 加購時才納入。Google Workspace / Microsoft Entra / SAML / SCIM 不因本文件存在就自動成為 Sellable v1 前置條件。

## 9. Backup / Update

- Snapshot != Backup。
- Backup Tool Success != `PROTECTED`。
- Sellable v1 必須至少有一次實際 Restore Test。
- Update 前要有 Pre-check + 可用 Backup。
- Update 後要有 Smoke Test / Recovery Path。

完整 Fleet-based Backup / Update Orchestration 後續產品化。Future SaaS 若正式啟動，還需要 Tenant-scoped Recovery 與 Shared Infrastructure Failure Boundary 並重新驗收。

## 10. Reporting / Retention

目前 Retention Baseline 以 `docs/RETENTION_EXPORT_POLICY.md` 為準。

Sellable v1 只做 Release Gate 明確要求的 Basic Usage / Security / Source / Backup / Health Visibility；完整 Weekly / Monthly Reporting、Risk Review、Case 不阻塞第一個收費版本。

## 11. Remote Maintenance

完整 Remote Shell / Fleet 屬後續 Managed Operations Domain。

正式產品化時採短效 Credential、Staff RBAC、必要 Step-up / MFA、Privilege Policy 與 Audit，不使用跨客戶共用 root Password / Private Key。

## 12. Delivery-specific Defaults

### Future / Reserved SaaS

本節不構成目前 Requirement；只有新 Specification Review 通過後才可啟用：

- Tenant Isolation 預設 Fail Closed。
- Cross-tenant Cache / Queue / Search / Storage Mapping 必須帶 Tenant Context。
- Tenant Disable / Offboarding 必須能終止該 Tenant Access，不影響其他 Tenant。
- Shared Runtime 只有通過 Isolation / Capacity / Backup / License Review 才能使用。
- Dify 未取得對應授權時使用每 Tenant Dedicated Runtime / Workspace 或替代 Runtime。
- Billing / Trial / Subscription 不寫入 Knowledge / Identity 核心資料模型，透過獨立 Commercial Domain 關聯。

### Cloud Private / On-site

- Dedicated Customer Data Plane。
- Infrastructure / Network / Backup Profile 依模式不同，但 Product Contract 相同。
- On-site 外部 BYOK 不自動等於資料完全不外送。

任何 Delivery-specific 預設都不能降低 Tenant / Permission / Secret / Audit 的共通安全要求。
