# 版本更新、Runtime Upgrade、Database Migration 與 Recovery 政策

本文件定義 AI Box 目前兩種正式交付模式的 Release / Update / Runtime Upgrade / Migration / Rollback / Replacement 語意：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；相關未來 shared update boundary 不構成目前 Requirement。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Paid Pilot / Standard Bundle Gate 與 `docs/ROADMAP.md` 為準。

## 1. Core / Paid Pilot 最低要求

```text
Versioned Release
→ Pre-check
→ Pre-update Recovery Point
→ Update / Runtime Upgrade
→ Database Migration when needed
→ Smoke Test
→ Security / Citation Regression when relevant
→ Observation
→ Success / Recover / Rollback / Replace
→ Event / Audit
```

不要求完整 Fleet Update Orchestration、SaaS Release Ring 或進階 Drift Platform才可進 Paid Pilot。

## 2. Release Artifact / Manifest

正式 Release 必須 immutable；同一 Version 不得重新發佈成不同內容。

至少追蹤：

```text
platform_version
gateway_version
schema_version
configuration_schema_version
connector_bundle_version
answer_workflow_version
policy_version
migration_bundle_version
parser_profile_version
retrieval_runtime_profile_version
third_party_runtime_manifest
```

第三方 Runtime 使用 immutable digest / commit / equivalent artifact reference。Development 可用固定 tag 測試，但 Production provenance 不依賴可漂移 tag。

## 3. 兩種 Runtime Upgrade 模式

Derived Runtime 可用兩種策略，不把「可重建」誤解成每次 patch 都全量 re-embed。

### NORMAL_RUNTIME_UPGRADE

適合 compatible patch / minor：

```text
pre-check
→ authoritative backup / optional runtime accelerator snapshot
→ upstream runtime DB migration
→ start target runtime
→ smoke
→ ACL positive / negative regression
→ citation / workflow compatibility
→ observation
→ continue using existing compatible runtime data
```

### RUNTIME_GENERATION_REPLACEMENT

適合：

- Major runtime version。
- Vector backend change。
- 重大 security / tenant boundary change。
- Migration rollback 不可靠。
- Plugin runtime 大變更。
- 從 Dify 換其他 Runtime。
- Disaster recovery / corrupted runtime。

流程：

```text
build new runtime generation
→ bootstrap version / plugins / workflow
→ credential rebind
→ rebuild active DocumentVersions
→ security / retrieval / citation regression
→ cutover current RuntimeMappings
→ retire old generation
```

Runtime Generation Replacement 不改 AI Box Tenant / Document / Conversation Stable ID。

## 4. Update Mode

Cloud Private / On-site 可支援：

```text
AUTO
NOTIFY_AND_UPDATE
MANUAL_APPROVAL
PINNED
```

實際預設由 Delivery / Maintenance Policy 決定；不要求 SME 自己操作 Linux / Docker。

SaaS 更新由 AI Box 管理；Release Ring / Cohort / Progressive Rollout 等在 SaaS Track 需要時再產品化。

## 5. Pre-check

至少檢查：

```text
Current / Target Release
Schema Compatibility
Disk / Memory / Storage headroom
PostgreSQL
Backup Health / Recovery Point
Secret Recovery / Rebind Path
Enabled Connector compatibility
Parser / Retrieval / Workflow runtime compatibility
Third-party license / hosting change when applicable
```

結果可使用：

```text
DIRECT_COMPATIBLE
UPGRADE_INTERMEDIATE_REQUIRED
TARGET_RUNTIME_CHANGE_REQUIRED
BLOCKED
```

SaaS 另檢查 shared capacity / tenant isolation / migration blast radius。

## 6. Pre-update Backup

正常 Update 前必須存在符合 `BACKUP_RECOVERY_POLICY.md` 的可用 Recovery Point。Update Policy 不建立更窄 Backup Scope。

Authoritative state、AI Box-owned Originals、Authentication security state、Secret recovery/rebind、Source Mapping 等都需依正式 Backup Scope保護。

Pre-update Backup 失敗時正常 Update = `BLOCKED`；Emergency Override 需 strong auth / reason / audit。

## 7. Database Migration

優先：

```text
EXPAND
→ MIGRATE DATA
→ VERIFY
→ CONTRACT
```

新增 Tenant-owned FK / Mapping 時，必須驗證 `CORE_DATA_MODEL.md` 的 Tenant-bound Relational Integrity；Existing cross-tenant data fail closed，不自動猜測修正。

Runtime internal migration 與 AI Box Product DB migration 分開管理；Dify internal schema 與
PgQueuer `aibox_queue` schema 都不成為 AI Box Product Schema Contract。PgQueuer schema 使用
該 exact version 的 install / upgrade / verify lifecycle；Product tables 仍只由 Alembic 管理。

## 8. Rollback / Recover

Schema / Configuration 仍相容時可 Application Rollback。

不相容 Migration 後需要 Application + Database + Configuration 回到一致 Recovery Point，或走 approved forward recovery / runtime generation replacement。

不得留下未驗證的：

```text
old app + incompatible new schema
new app + partially migrated product data
new runtime + stale/invalid permission mapping
```

External Side Effect 不會因 DB Restore 自動撤銷；仍依 Action / Idempotency / Reconciliation Policy。

## 9. Smoke Test：Capability-based

依已啟用能力至少測：

- Web / Login。
- Gateway / Product API。
- Product PostgreSQL。
- SecretStore / recovery binding when relevant。
- Active Runtime Binding 的 same-Tenant credential、dataset identity 與 direct validation。
- Knowledge Runtime health。
- Authorized Retrieval + Citation。
- Unauthorized / cross-tenant negative retrieval when Runtime changed。
- Answer Workflow structured output。
- BYOK Model Endpoint / approved Router。
- Critical enabled Source / Connector。
- Backup health when update touches recovery boundary。

**不把 AI Box Valkey / Celery 寫成固定 Smoke dependency。** 目前啟用 background ingestion
的 Release 必須測 Knowledge Processing capability，包括 queue schema compatibility、enqueue /
dequeue、bounded retry、stale recovery、safe terminal failure 與 backlog health；Customer API
不固定 PgQueuer component name。

Dify internal worker / Redis / plugin daemon 由 Knowledge Runtime operator probe 展開，不作 Customer Product API 固定 component list。

## 10. Dify / Retrieval Runtime Upgrade Gate

Dify / retrieval runtime 版本或 metadata filter 行為改變時至少跑：

```text
active Runtime Binding resolve / direct dataset validation
authorized positive retrieval
unauthorized negative retrieval
cross-department negative
cross-tenant negative
empty-scope returns empty
retired / failed mapping excluded
citation evidence mapping valid
Answer Workflow structured output valid
```

這些 security regression 是 promotion gate。

普通 compatible patch 可 revalidate 既有 binding；重大 Runtime / Vector / Security boundary
改變建立新 `PROVISIONING` generation / binding，完成 compatibility 與 rebuild 後再原子
retire 舊 binding。不得原地改寫歷史 generation / dataset mapping。

## 11. Observation / Health

Smoke 後可進 `OBSERVING`，看：

```text
Application errors
Login failures
DB errors
Knowledge Runtime errors
Retrieval / Citation failures
Model failures
Connector failures
Backup / storage health
```

Customer-facing 用 capability health；Operator 才展開 runtime component telemetry。

## 12. Third-party Runtime Version / License

Dify major / license change，或任何 bundled / hosted component 發生 Hosting / Multi-tenant / Copyleft / Distribution Requirement 變化時，Update 先進 Review / Blocked，完成審查或替換元件後再放行。

不因第三方新版本存在就自動 upgrade。

## 13. Event / Audit

至少：

```text
update.started
update.blocked
update.succeeded
update.failed
rollback.started
rollback.succeeded
rollback.failed
runtime_replacement.started
runtime_replacement.succeeded
runtime_replacement.failed
migration.started
migration.succeeded
migration.failed
```

保存 Operator、From/To Version、Schema、Recovery Point、Runtime Generation、Result、Reason、Release Manifest Reference。SaaS 額外保存 rollout scope / partition / affected tenant reference。

## 14. Delivery Boundary

- Cloud Private / On-site：Dedicated Deployment 為主要 Update Unit。
- SaaS：受控 Platform / Partition / Cohort 為 Update Unit；Tenant Data / Isolation / Recovery 必須保持可驗證。
- 目前 Cloud Private / On-site 共用 immutable Release Manifest、Backup-before-risky-change、Smoke / Observation、Audit、Runtime Replaceability 原則；Future SaaS 若通過新 Review也不得降低這些原則。

## 15. 正式摘要

- 可重建 Runtime 不代表每次 update 都重建 embedding/index。
- Normal compatible update 優先 upstream migration + regression。
- Major / risky change 使用 Runtime Generation Replacement。
- Smoke Test 以 Product Capability 為單位，不硬編碼 Valkey/Celery 等可替換元件。
- Runtime upgrade 只在 ACL / Citation security regression 通過後 promotion。
