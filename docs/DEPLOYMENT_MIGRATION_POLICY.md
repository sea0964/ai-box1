# Deployment Migration / 部署遷移政策

AI Box 正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

近期優先實作：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

Future SaaS ↔ Dedicated Deployment 的完整 Migration Flow 只有在新的 Specification Review 通過後才設計。SaaS、Billing、Multi-tenant SaaS 是 Future / Reserved，不是目前 migration requirement。

完整 Migration Automation 不阻塞 Hero Demo / Enterprise Knowledge v1。

## 1. Identity

Migration 代表同一 Tenant 搬到新的 Deployment：

- `tenant_id` 保持。
- Target 建立新的 `deployment_id`。
- Target Runtime / VM / SaaS Partition 依目標模式建立新的 `instance_id` 或 Runtime Mapping。
- Source Deployment / Instance 保留歷史，不覆寫。

Deployment Lifecycle 欄位沿用 `docs/CORE_DATA_MODEL.md` 的 `lifecycle_status`。Source 完成退役後可表示：

```text
lifecycle_status = RETIRED
retirement_reason = MIGRATED
successor_deployment_id = <target>
```

不得另建含義重疊的通用 `status` 取代 `lifecycle_status / health_status`。

## 2. Stable AI Box IDs

AI Box 自己控制的業務 ID 優先保持，例如：

```text
user_id
membership_id
department_id
role_id
knowledge_base_id
document_id
workflow_id
connector_id
conversation_id
case_id
action_id
```

無法保持時建立明確 `migration_id_map`，不得靜默生成不可追蹤的新 ID。

## 3. Third-party Runtime Mapping

Dify / Future Automation Runtime / External Provider / Runtime Object ID 不作 AI Box 永久 ID。

```text
AI Box stable ID
→ source runtime mapping
→ target runtime mapping
```

Migration 後更新 Target Mapping，Source Mapping 留作歷史。

SaaS 若使用 per-tenant Dedicated Dify，Migration 仍以 AI Box Stable ID 為準，不把 Dify Workspace / App ID 當 Tenant ID。

## 4. Credential / Secret

Deployment / Instance 強綁定 Credential 不得直接 Copy，例如 Fleet Device Credential、Remote Maintenance Credential、Remote Shell Session Credential、License Instance Credential / Signature。

Target 重新簽發；Source 在 Observation / Rollback Window 結束後 Revoke。

Secret Migration 不輸出明文 Package。若 Source / Target Master Key 不同，Secret 在受控流程中重新加密到 Target Key。SaaS ↔ Dedicated 也遵守同一規則。

## 5. Connector / OAuth Revalidation

Target 重新驗證已啟用的 Model Provider、Google Drive / Workspace、NAS / SMB、Backup Target、LINE / Webhook、ERP / CRM（啟用時）。

結果至少支援：

```text
PASS
REAUTH_REQUIRED
INVALID
BLOCKED
UNKNOWN
```

Redirect URI、Callback、IP Allowlist、Device Binding 等 Deployment-specific 設定需重新處理。

## 6. Backup / Recovery

Target 完成前至少符合對應 Release / Delivery Mode 的：

```text
Backup Configuration PASS
Backup Run PASS
Integrity PASS
Restore Test PASS
Secret Recovery Path PASS（適用時）
```

SaaS Migration 要能做 Tenant-scoped Backup / Export / Recovery，不能要求為單一 Tenant 遷移整個 Shared Platform Backup。

## 7. Migration 與 Upgrade 分離

標準做法優先：

```text
Source same release
→ Target same release
→ Migration
→ Acceptance
→ Observation
→ Migration Complete
→ later independent Update
```

不得為方便一次同時更換 Deployment、重大 Schema、Runtime Major Version 與 Platform Major Version。

## 8. Migration Package

至少包含：

```text
manifest.json
migration_id
tenant_id
source_deployment_id
source_deployment_mode
target_deployment_mode
source_release
schema_version
migration_schema_version
checksums
PostgreSQL tenant data / export or equivalent portable state
configuration
knowledge originals or source references
knowledge metadata / ACL / mapping
workflow / prompt / policy metadata（已啟用時）
runtime mappings
audit / action metadata（已啟用時）
secret encrypted migration material / references
```

Vector Index / Embedding Cache / Retrieval Cache 屬 Derived Data，可在 Target 重建。

SaaS Export 不得包含其他 Tenant 資料、Secret、Audit、Usage 或 Runtime Mapping。

## 9. Standard Migration Flow

```text
Migration Record
→ Inspect Source / Target
→ Compatibility Check
→ Target Provisioning
→ Source Backup
→ Initial Export / Import
→ Rebuild Derived Data
→ Secret / Credential Rebind
→ Connector Test
→ Target Backup / Restore Test
→ Maintenance Window
→ Source Write Freeze
→ Final Delta / Export
→ Acceptance Test
→ Cutover
→ Observation
→ Retire Source
→ Revoke old deployment credentials
→ Final Migration Report
```

第一階段不做 Zero-downtime Active-Active。

LINE Account Link的ephemeral session不進Migration package，因此cross-deployment activation必須另保護
replay窗口。只有Target能證明canonical public origin/AAD不同，或handoff key policy在key lookup前拒絕每個
Source-accepted version/material時，才可免等待啟用。否則Source與Target先停止全部Gateway/future issuer，
由不隨Product Backup回滾的deployment authority把Target recovery fence設為至少cutover-completion server
time + 305秒；等待通過前兩端不得issue/accept flow，Source之後retire或另fence。純Export但未activation不需
此等待。Migration acceptance須以舊capsule對empty Target DB的negative probe證明不能重claim。
這個stop-all / deployment-global fence目前只批准近期Cloud Private ↔ On-site的Dedicated-to-Dedicated
activation。任何涉及SAAS的activation，在SaaS Migration / Delivery Gate批准Tenant/partition-scoped
non-rollback fence與key authority前一律不得啟用；不得把本段套成停止全部Shared SaaS Gateway/issuer，亦
不得把Dedicated review當成Shared SaaS approval。

## 10. Migration Phase 與 Deployment Lifecycle 分離

Migration Phase 可使用：

```text
PREPARING
TRANSFERRING
WRITE_FREEZE
VERIFYING
CUTOVER
OBSERVING
COMPLETED
ROLLED_BACK
FAILED
```

這些值不是 Deployment `lifecycle_status`。

典型關係：Source 在 Cutover 前維持 ACTIVE；Write Freeze / Verification 時 Source 可進 MAINTENANCE、Target 維持 MIGRATING；成功後 Target ACTIVE，Observation 完成後 Source RETIRED；失敗則 Source 回到 / 保持 ACTIVE。

Write Freeze / Read-only 是 Migration 操作模式，不建立新的 Deployment Lifecycle enum `READ_ONLY`。

## 11. Acceptance

依已啟用能力檢查：

- Admin Login / Identity / Membership
- RBAC / Knowledge ACL
- Knowledge Retrieval / Citation
- Database / Gateway
- SecretStore
- Google Drive / NAS-SMB
- Backup / Restore
- LINE / Channel Callback
- Enabled Connector / Workflow / Business Module
- Tenant Isolation（Target = SaaS 時）

未啟用能力不阻塞 Migration。

## 12. Observation / Rollback

Cutover 後 Source 不立即刪除。

Rollback 必須考慮 Target 新資料、External Side Effect、Action Ledger、Schema / Release、OAuth / Secret / Backup 狀態。

外部 Side Effect 依 `docs/ACTION_POLICY_ENGINE.md` 與 `docs/UPDATE_POLICY.md` Reconcile，避免重複寄信、建單或交易。

## 13. Operations Metadata

完整 Managed Operations 可保存 Migration History / Evidence，但不因此集中 Customer Business Data、Backup Payload 或 Secret 明文。

## 14. Roadmap Timing

- 近期：Cloud Private ↔ On-site。
- SaaS Delivery Track 完成後：SaaS ↔ Cloud Private / On-site。
- 後段：Delta Migration / 更低停機時間。

目前 Cloud Private / On-site 使用同一 Migration Contract 與 Stable ID 規則；Future SaaS 若通過新 Review，不得另建不相容的 Product identity。
