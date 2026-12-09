# 台灣政府適用性 Compliance Profile Policy

本文件定義 AI Box 可機械驗證的 Compliance Profile 與 evidence contract。它不是法律意見，也不代表取得政府補助、工具庫資格或任何政府認證。資格仍由當時有效規則、實際交付內容、外部證據與主管機關判定。

## 1. 正式 Profile 與結果

```text
ComplianceProfile
= STANDARD
| TW_GOV_ELIGIBLE

ComplianceValidationResult
= NOT_APPLICABLE
| VALID
| INVALID
| INSUFFICIENT_EVIDENCE
```

`STANDARD` 是一般私有化交付的預設 Profile。`TW_GOV_ELIGIBLE` 代表該 Deployment 已選擇台灣政府適用性檢核，並須依指定 `policy_version` 與 authority evidence 重新計算結果；名稱不是資格保證。

## 2. Authority 與版本

目前 review 的 machine-readable artifacts：

```text
compliance-evidence/tw-gov/MOEA_IDA_AI_TOOL_LIBRARY_2026.v1.json
compliance-evidence/tw-gov/TW_MOEA_IDA_2026_V1.policy.json
```

Authority evidence 保存來源機關、URL、檢索時間、官方檔案 SHA-256、版本與 supersedes lineage。規則必須作 versioned policy data；不得在 Python 或資料庫 migration 硬編碼供應商名單。官方規則更新時建立新 evidence / policy version，不覆寫舊 release evidence。

`TW_MOEA_IDA_2026_V1` 依該官方檔案保存本輪可驗證要求：Provider／原廠／共同開發方與模型來源限制；運算、儲存與異地備援機房 jurisdiction；一年內第三方資安檢測；system log 查核；Cloud SLA / RPO；客戶可免費、隨時、完整下載其企業、營運與使用資料；未經同意不得把客戶輸入用於基礎模型訓練、演算法最佳化或第三方二次利用。這些規則只對該 evidence version 有效，不能推定永久不變。

「一年內」的 machine contract 使用 `third_party_security_assessment_max_age_calendar_months = 12`。完整有效區間為 `validation_date - 12 calendar months <= assessment_date <= validation_date`，也就是 `assessment_date` 不得早於 `validation_date` 往前推 12 個曆月的對應日期，且未來日期必須 fail closed。`validation_date` 必須來自 Product 受信時間來源，不接受 Client 提交日期來擴大窗口。不能用固定 365 天或 `365 * 86400` 秒替代。月底使用標準曆月減法並裁切到目標月份最後一日，例如 `2027-02-28 - 12 months = 2026-02-28`、`2028-02-29 - 12 months = 2027-02-28`。

若 evidence metadata 有 `valid_until`，則 `valid_until < validation_date` 視為過期；`valid_until` 晚於 `validation_date` 也不能延長前述 12 個曆月的 Product freshness 上限。未來 `assessment_date` 使用 `SECURITY_ASSESSMENT_DATE_INVALID`，缺失、超過 12 個曆月或 `valid_until` 已過期則使用 `SECURITY_ASSESSMENT_MISSING_OR_STALE`。

## 3. Provider Evidence Contract

每一個啟用中的 Model / Provider binding 至少需要：

```text
origin
eligible_tw_gov
processing_region
storage_region
dr_region
evidence_version
evidence_ref
evidence_verified_at
provider_ownership_evidence_ref
provider_ownership_assessment
collaborator_ownership_evidence_refs
collaborator_ownership_assessment
system_log_audit_evidence_ref
cloud_sla_evidence_ref
rpo_evidence_ref
data_use_terms_evidence_ref
```

- `origin`：模型與 Provider / 原廠來源 jurisdiction evidence；不得只保存品牌名稱。
- `eligible_tw_gov`：特定 `evidence_version` 下的審查結果，不是永久 vendor 屬性，也不能單獨作通過依據。
- `processing_region`、`storage_region`、`dr_region`：使用正式 jurisdiction / region code；未知或缺證據不得猜測。
- `evidence_ref`：只指向受控 evidence metadata / report location；不保存 API key、token、credential plaintext 或客戶內容。
- `evidence_verified_at`：支援 evidence age 與重新檢查，不代表 authority 永久有效。
- `provider_ownership_assessment`、`collaborator_ownership_assessment` 只允許 `ELIGIBLE / INELIGIBLE / UNKNOWN`。公司註冊地、模型來源與 ownership / control 是不同證據，不能只用 `origin=CN` 代替 ownership 判定。
- ownership、system log、Cloud SLA / RPO 與 data-use terms 欄位只保存 evidence reference / assessment metadata；股權文件、合約原文、system log 與 Customer content 不進一般 Product API / Event。

### Product schema boundary

Forward migration `0019_compliance_profile_provider_evidence` 已建立下列 Product schema；後續修改仍須維持相同 Tenant、evidence 與 Secret 邊界：

```text
deployments.compliance_profile
deployments.compliance_policy_version

model_provider_compliance_metadata
  provider_metadata_id
  tenant_id
  deployment_id
  provider_type
  model_ref
  origin
  model_origin
  eligible_tw_gov
  processing_region
  processing_jurisdiction
  storage_region
  storage_jurisdiction
  dr_region
  dr_jurisdiction
  evidence_version
  evidence_ref
  evidence_verified_at
  provider_ownership_evidence_ref
  provider_ownership_assessment
  collaborator_ownership_evidence_refs
  collaborator_ownership_assessment
  system_log_audit_evidence_ref
  cloud_sla_evidence_ref
  rpo_evidence_ref
  data_use_terms_evidence_ref
  enabled
  created_at
  updated_at

compliance_evidence_records
  evidence_record_id
  tenant_id
  deployment_id
  evidence_type
  policy_version
  source_commit_sha
  release_version
  artifact_sha256
  evidence_ref
  evidence_date
  valid_until
  assessment_assessor
  assessment_scope
  assessment_status
  verified_at
  created_at
```

`THIRD_PARTY_SECURITY_ASSESSMENT` 以 `evidence_record_id` 作 AI Box Product 穩定 `assessment_id`；
`assessment_date / commit_sha / report_sha256 / report_location_ref` 分別映射到
`evidence_date / source_commit_sha / artifact_sha256 / evidence_ref`，避免保存第二套相同值。
該 evidence type 必須另有非空 `assessment_assessor`、非空 `assessment_scope` 與 closed
`assessment_status`。`PASSED` 才可繼續其他判定；`FAILED` 為 `INVALID / SECURITY_ASSESSMENT_FAILED`；
`UNKNOWN` 為 `INSUFFICIENT_EVIDENCE / SECURITY_ASSESSMENT_STATUS_UNVERIFIED`。其他 evidence type
不得填入這三個 assessment-specific 欄位。

`compliance_profile` 為 `STANDARD | TW_GOV_ELIGIBLE`、`NOT NULL`、預設 `STANDARD`；`TW_GOV_ELIGIBLE` 必須有 `compliance_policy_version`。Provider metadata 必須使用 `tenant_id + deployment_id` composite FK / equivalent DB constraint，禁止 cross-tenant binding。

本表不保存 API key、token、credential plaintext、raw official assessment report、Dify / Provider runtime ID 作 Product identity，也不假裝已完成完整 Model Provider Management。完整 Provider Config 可引用這個 metadata Stable ID。

## 4. Validation Semantics

`TW_GOV_ELIGIBLE` 必須從 Product DB、active versioned policy 與 release evidence 重新計算，不能接受 Client 自報 `eligible=true` 或 `VALID`。

判定：

- 缺 authority / provider / region / assessment / export / usage / restore-test 證據 → `INSUFFICIENT_EVIDENCE`。
- ownership assessment 為 `UNKNOWN` 或 required evidence reference 缺失 → `INSUFFICIENT_EVIDENCE`。
- ownership assessment 為 `INELIGIBLE`、有明確禁止來源或區域、或 evidence 與 active policy version 不相容 → `INVALID`。
- 所有 required evidence 存在、未過期、同一 release / commit binding 有效，且沒有違反規則 → `VALID`。
- 未選擇此 Profile 的不適用檢查可回 `NOT_APPLICABLE`；`STANDARD` 的 structural validation 成功回 `VALID`。

Deterministic reason code 至少保留：

```text
PROVIDER_ELIGIBILITY_UNVERIFIED
MODEL_ORIGIN_DISALLOWED
PROCESSING_REGION_DISALLOWED
STORAGE_REGION_DISALLOWED
DR_REGION_DISALLOWED
POLICY_VERSION_MISMATCH
SECURITY_ASSESSMENT_MISSING_OR_STALE
SECURITY_ASSESSMENT_DATE_INVALID
CUSTOMER_EXPORT_EVIDENCE_MISSING
USAGE_EVIDENCE_MISSING
RESTORE_TEST_EVIDENCE_MISSING
PROVIDER_OWNERSHIP_EVIDENCE_MISSING
PROVIDER_OWNERSHIP_INELIGIBLE
COLLABORATOR_OWNERSHIP_EVIDENCE_MISSING
COLLABORATOR_OWNERSHIP_INELIGIBLE
SYSTEM_LOG_AUDIT_EVIDENCE_MISSING
CLOUD_SLA_EVIDENCE_MISSING
RPO_EVIDENCE_MISSING
DATA_USE_TERMS_EVIDENCE_MISSING
```

## 5. Fail-closed 與本機自治

`TW_GOV_ELIGIBLE` activation、服務 startup/readiness 與 Model/AI capability 使用前必須重新檢查。結果為 `INVALID` 或 `INSUFFICIENT_EVIDENCE` 時，受該 Profile 管制的外部 Model capability fail closed；不得把它降級成 `STANDARD` 悄悄繼續。

Compliance validation、Management Platform 或網路失效，不得關閉客戶本機的資料存取、Customer Data Export、Backup / Restore 或已合法授權且不依賴該外部能力的核心功能。Customer Data Plane 仍可脫離 Management Platform 運作。

## 6. Audit 與 Secret Boundary

至少記錄：

```text
compliance.validation.denied
compliance.validation.insufficient_evidence
compliance.validation.succeeded
```

Event 保存 actor、tenant / deployment、profile、policy version、reason codes、correlation 與 validation timestamp；不得保存 secret、credential、客戶文件內容或 raw assessment report。

## 7. 最小 API Contract

第一個可執行 surface：

```text
GET  /api/v1/compliance/status
POST /api/v1/admin/compliance/validate
```

`status` 只返回 `profile / policy_version / validation_status / reason_codes / validated_at`。`validate` 必須從 authenticated Tenant / Deployment context、Product DB 與 release evidence 重新計算；不接受 Client 提交另一個 `tenant_id`、`eligible=true` 或 `validation_status=VALID`。Admin guard、membership 與 cross-tenant negative test 必須先於 service query 生效。Response、Event 與普通 Error 不返回 provider secret 或 raw assessment。

## 8. Release Evidence

第三方資安檢測、Customer Data Export、Usage Evidence、Backup / Actual Restore Test 必須保存 `source_commit_sha`、`release_version` 與 artifact / manifest digest。同一 release 的 eligibility 不得拼接不同 commit 的過期證據。沒有真實第三方報告時只能回 `SECURITY_ASSESSMENT_MISSING_OR_STALE`，不得製造報告或宣稱通過。

第三方資安檢測 metadata 至少包含 `assessment_id / assessor / assessment_date / valid_until / scope / commit_sha / release_version / report_sha256 / report_location_ref / status`；`report_location_ref` 必須指向受控客戶或發布 evidence 位置，不把 raw report 放進一般 API / Event。

Backup / Restore evidence 至少包含 `backup_run_id / restore_test_id / source_commit_sha / source_release / backup_manifest_sha256 / started_at / finished_at / integrity_status / restore_status / product_smoke_status`。Restore Test 必須在隔離 target 執行，不得覆蓋現有 Customer Deployment。

Customer Data Export / Usage Evidence 必須依 `docs/CUSTOMER_DATA_EXPORT_USAGE_EVIDENCE_V1.md` 產生真實 artifact，完成 parse/reopen 與 digest 驗證後才建立 `CUSTOMER_DATA_EXPORT / USAGE_EVIDENCE` record。兩者即使存在，缺少真實 `RESTORE_TEST` 或合格第三方資安檢測時仍不得回 `VALID`。
