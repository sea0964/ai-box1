# Specification Authority / 規格權威與 Release Gate

本文件定義 AI Box 儲存庫內各類規格文件的權威層級、Release Scope、變更審查與衝突處理方式，避免歷史文件、長期 Domain Policy、尚未定案草案或單一文件變更被誤解成目前版本的必要完成條件。

## 1. 權威層級

遇到 Scope、時序或要求衝突時，依下列順序判讀：

1. `docs/CURRENT_SCOPE.md`：正式產品方向與交付模式。
2. `docs/PRODUCT_PRINCIPLES.md`：跨 Domain 長期原則。
3. 明確 Release Gate：
   - Hero Demo：`docs/FIRST_HERO_DEMO.md` + `docs/HERO_DEMO_LIVE_UPLOAD.md`
   - 第一個可銷售產品能力：`docs/SELLABLE_KNOWLEDGE_V1.md`
   - v1 技術基準：`docs/ENTERPRISE_KNOWLEDGE_V1_TECHNICAL_BOM.md`
4. `docs/ROADMAP.md`：功能與 Delivery Track 的 Phase / 先後順序。
5. `docs/DEVELOPMENT_SPRINT_PLAN.md`：目前開發批次、Schema / API / Service / Acceptance 順序。
6. 各 Domain Policy：定義能力被實作時應遵守的安全、資料、狀態與操作語意。
7. 尚未定案事項、公開候選準備與授權決策不構成產品Requirement。
8. `DRAFT / REFERENCE / FUTURE / DEFERRED` 文件或段落：不構成目前 Acceptance Criteria。

`docs/SPECIFICATION_REVIEW_STATUS.md` 是 Coding Gate，不保存第二套規格。

## 2. 目前正式交付模式

正式 `deployment_mode`：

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

兩種目前模式共用 Product Contract、核心 Schema、Stable ID、Identity / Permission、Knowledge、Audit、Secret 與 Product State 語意。

目前 Sprint 0 的 `POST /api/v1/bootstrap/tenant` 是 **Dedicated Deployment Bootstrap**，所以 Request 只接受：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

這同時是目前 API、runtime config 與新 DB row 的合法值範圍。`SAAS`、Billing 與 Multi-tenant SaaS 僅保留為 Future / Reserved 產品方向；未經新的 Specification Review，不得由目前 API、runtime config、migration 或 Release Acceptance 宣稱支援。

## 3. 「第一版 / v1 / 第一階段」的解讀

Domain 文件中的「第一版」「v1」「第一階段」若沒有明確寫明 `Hero Demo` 或 `Enterprise Knowledge v1`，預設表示該 Domain 第一次正式產品化時的最低要求，不會自動擴張目前 Release Gate。

例如 Fleet 可以定義未來 Remote Shell / On-call；Reporting 可以定義完整週報 / 月報；Identity 可以保留 Google / Microsoft / MFA。只有 Release Gate / Roadmap 明確提前時，這些能力才成為目前 Acceptance。

## 4. 目前 Release Gate

### Hero Demo

以 `docs/FIRST_HERO_DEMO.md` 與 `docs/HERO_DEMO_LIVE_UPLOAD.md` 為準，重點包含：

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

```text
Manual Upload
Google Drive selected scope
NAS / SMB selected scope
PDF / DOCX / XLSX / PPTX
Web + LINE
Identity / Membership / Role / ACL
ACL-before-retrieval
Enterprise Retrieval + Citation
Draft
DENIED + permission.denied
Security Alert / Admin View
Live Customer Upload
```

四項能力都必須以真實 vertical slice 覆蓋資料進入或 channel input、增量更新後可見性、權限拒絕、問答、Citation
與 Audit。Google Drive／NAS-SMB 的 Hero vertical slice 不自動等於正式 Connector Certification；ERP／CRM、完整
Fleet／Operations CRM 與完整 Reporting／Case 不進目前 Hero Gate。

### Enterprise Knowledge v1

以 `docs/SELLABLE_KNOWLEDGE_V1.md` 為準。必要 Knowledge Source：

```text
Manual Upload
NAS / SMB
Google Drive
```

另需日常 Knowledge 管理、Web（LINE 僅於加購時啟用）、Identity / ACL、安全事件、Basic Usage / Knowledge Usage、Backup + Restore Test、可恢復 Update 與基本 Health / Alert。

Hero Demo 的 LINE 展示屬技術展示 Gate，不把 LINE 變成 Enterprise Knowledge Core、Paid Pilot 或正式 SKU 的預設包含能力。

ERP / CRM / Quotation Assistant 不作第一個付費產品能力的前置條件。

`Enterprise Knowledge v1` 是產品能力 Gate；Cloud Private、On-site 是否可以正式販售，還要各自通過 Delivery / Isolation / Operations Acceptance。不得用另一種交付模式的驗收結果替代。

### Compliance / Evidence Priority

目前正式 Compliance Profile：

```text
STANDARD
TW_GOV_ELIGIBLE
```

語意與 versioned authority evidence 以 `docs/TW_GOV_COMPLIANCE_PROFILE_POLICY.md` 及
`compliance-evidence/tw-gov/` 為準。`TW_GOV_ELIGIBLE` 只表示 AI Box 可機械驗證的 Profile 結果，不代表政府補助、工具庫資格或認證。Customer Data Export、Usage Evidence、Customer-controlled Backup / Actual Restore Test 與 release-bound third-party security evidence 是目前 Enterprise Knowledge Acceptance priority；未有真實證據時不得宣稱完成。

## 5. Domain Policy 的責任

Domain Policy 回答 Source of Truth、Stable ID / Mapping、Permission / Credential / Data Boundary、正式 State / Failure State、Retry / Idempotency / Reconciliation / Recovery、Audit / Evidence 與外部元件替換邊界。

Domain Policy 不自行決定比 Roadmap 更早的商品化時序。

## 6. Pending / Draft / Future

以下狀態不得被 Coding Agent 當成已批准 Requirement：

```text
PENDING
DRAFT
REFERENCE ONLY
FUTURE
DEFERRED
CANDIDATE
SIZING GUIDELINE
```

目前特別注意：

- 商業Packaging與定價未經明確批准前不可直接對外報價。
- `docs/HARDWARE.md`：測試 / Sizing 參考，尚未形成商用 SKU。
- 市場參考與競品研究不建立Requirement。
- Capacity 數字在 Benchmark 完成前只作 Sizing Guideline。

SaaS、Billing、Multi-tenant SaaS 均為 `FUTURE_RESERVED`，不構成目前 Requirement、合法 `deployment_mode` 或 Release Acceptance。若未來啟動該 Track，必須重新完成 Scope、License、Isolation、Data Residency、Operations 與 Migration Review。

## 7. 第三方 Runtime / Dependency Version

Technical BOM 定義元件角色、責任邊界與預設技術選型，不把外部套件某個版本永久寫成產品規則。

實際 Release / Development Runtime 必須透過 Version / Runtime Manifest 固定第三方版本或不可變識別，例如 component、version、digest / commit、configuration schema / compatibility metadata。

Dependency / Runtime 升級要做 Compatibility / Regression Test。若版本變更改變 License、Security / Data Boundary、API / Product Contract、產品能力、支援範圍或 Compatibility Requirement，必須重新進 Specification Review。

Dify 目前只允許符合其 License / Commercial Terms 的使用方式。目前正式模式使用 Dedicated Runtime boundary；Future SaaS 若啟動，仍須先獨立審查跨客戶 Shared Multi-tenant 使用方式，不得沿用 Dedicated Approval。

## 8. 衝突處理

發現正式文件對同一行為互相衝突時：

1. `docs/SPECIFICATION_REVIEW_STATUS.md` 保持 `REVIEW_REQUIRED`。
2. 暫停依衝突內容進行一般 Coding。
3. 判斷是 Release Timing 差異、舊決策殘留，或真正尚未決定的產品選擇。
4. 舊決策殘留需明確更新；真正未決事項另列清楚，不能補造批准或修改Scope。
5. 涉及跨 Domain 原則時同步核對 `docs/PRODUCT_PRINCIPLES.md`。
6. 完成反向驗證後才改回 `PASS`。

不得用「文件比較新」作唯一判斷。

## 9. Specification Review Gate

會改變產品行為、Scope、資料模型、Permission / Security、Release Gate、Acceptance、Enum / Status、Source of Truth、第三方責任邊界或開發時序的正式規格變更，都必須讓：

```text
SPECIFICATION_REVIEW_STATUS = REVIEW_REQUIRED
```

Cross-domain Review 至少核對 Current Scope、Release Gate、Roadmap / Sprint、相關 Domain Policy、Enum / Schema、SOT、Permission / Secret / Audit 與 Pending Decision。

只有 `PASS` 才允許依該批規格繼續一般 Coding。純 Editorial Change 可不觸發 Review。

## 10. Acceptance 原則

`RUNNING / READY / ACTIVE / HEALTHY / STABLE / COMPLETE` 等成功狀態必須代表已通過對應可用性驗證。

不得用 Container 啟動、API 200、檔案寫入、Parser 有輸出、Backup Tool Exit Code 0 或 Image 已替換，代替產品 Acceptance。

例如文件只有完成 Parse / Index Validation 並能被有權限使用者實際 Retrieval 後，才可顯示 `READY`。

## 11. Coding 前最低檢查

一般 Coding 前至少確認：

- `docs/SPECIFICATION_REVIEW_STATUS.md = PASS`
- `docs/CURRENT_SCOPE.md`
- 本文件
- 目前 Release Gate
- `docs/ROADMAP.md`
- `docs/DEVELOPMENT_SPRINT_PLAN.md`
- 此次修改涉及的 Domain Policy

若 Review Status 不是 `PASS`，或任一文件對同一正式行為仍給出不同要求，先修規格。
