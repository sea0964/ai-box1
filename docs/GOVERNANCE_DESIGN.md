# 治理與企業控制規劃

本文件是治理能力摘要索引，不自行擴張目前 Release Gate。規格權威與時序以 `docs/SPECIFICATION_AUTHORITY.md`、`docs/CURRENT_SCOPE.md`、`docs/ROADMAP.md` 與對應 Domain Policy 為準。

正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

兩種目前模式共用 Tenant / Identity / Permission、Knowledge ACL、Secret、Audit、Retention、Backup / Recovery 與安全控制語意。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved，不提前阻塞 Hero Demo / Enterprise Knowledge v1。

## 1. Tenant / Identity / Permission

```text
User
→ Tenant Membership
→ Department / Role / Permission / Scope
→ Resource ACL
```

第三方 Identity / Channel 透過 Identity Link 映射 AI Box `user_id`，不得直接授予 Tenant、Knowledge、Tool 或 Action 權限。

Gateway / Policy Layer 在 Retrieval、Tool、Action 與 Model Context 前執行 deterministic Permission Check；LLM 不擁有最終授權權。

SaaS Shared Infrastructure 不能用平台 Staff / Service Account 取代 Tenant Authorization；Background Job / Webhook / Connector / Worker 同樣必須帶可信 Tenant Context。

## 2. Knowledge ACL / Answer Contract

Knowledge ACL 支援 `TENANT_WIDE / DEPARTMENT / ROLE / SELECTED_USERS / PRIVATE_TO_CREATOR`，未明確設定時預設 `PRIVATE_TO_CREATOR`。

ACL 在 Retrieval 前套用；無權 Document / Chunk 不得進 Candidate、Reranker 或 LLM Context。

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

`DENIED` 是 Permission / Security Event；`TOOL_FAILED` 是技术 / Connector 问题，不能误算 Knowledge Gap。

## 3. 外部模型 / BYOK

```text
Permission
→ Retrieval / Tool
→ Context Permission Filter
→ Data Protection Policy Hook
→ Approved Model Endpoint / Optional Router
→ Output Guard
```

Enterprise Knowledge v1 以 BYOK 为主要方向；SaaS 最终可依 Packaging 支持 Platform-managed Provider 或 BYOK，但无论 Credential 模式如何，Tenant Permission / Context Filter 都不能降低。

## 4. Action / Approval

正式后端语意以 `docs/ACTION_POLICY_ENGINE.md` 为准。

目前 Approval Mode：

```text
NONE
USER_CONFIRM
ROLE_APPROVAL
TWO_PERSON
```

Future：`MANAGER_APPROVAL`。

`TWO_PERSON` 只可用於 `ACTION_POLICY_ENGINE.md` 已核准的 purpose-closed selector 與 current versioned manifest；
其他 Domain、Phase B / C / D 或 Customer-local 候選仍須各自 Specification / Runtime Manifest Review，不能由 enum
存在推導 implementation authority。

AI 可解释风险与产生 Draft，不可绕过 Permission、Risk Rule 或 Approval。

## 5. Event / Alert / Case

```text
Event
→ deterministic Alert Rule
→ Alert
→ Notification
→ optional Case
```

AI Risk Finding 只能作分析输入，不能替代 deterministic Alert Rule。

Hero Demo / Enterprise Knowledge v1 只要求 Release Gate 列出的最小 Event / Alert / Admin View。SaaS Delivery 另需 Platform / Partition / Tenant Health Event 与 Affected Scope Evidence；完整 Case / On-call 平台可后续完善。

## 6. Reporting / Audit

Audit 定位是 Operational Accountability / Service Evidence。

Enterprise Knowledge v1 只需基本 Usage、Security、Knowledge / Source Health 可见性；完整 Reporting / Risk Review / Case 后续产品化。

SaaS Tenant-facing Usage 必须 Tenant-scoped；Shared Platform / Cross-tenant Analytics 只向有权 Staff 显示。Production / Break-glass Staff Access 需要独立 Audit。

## 7. Backup / Recovery / Update

Enterprise Knowledge v1 至少需要 Backup、实际 Restore Test、可恢复 Update、基本 Health / Alert。

目前 Cloud Private / On-site 共用恢復契約。Future SaaS 若通過新 Review，還需 Tenant-scoped Recovery、Shared Infrastructure Failure Boundary、Purge-after-restore Protection 與 Release Blast Radius Control。

## 8. Provisioning / Fleet / Support

完整 Operations CRM、Fleet Dashboard、Remote Shell、Support CRM、Provisioning Wizard、On-call Platform 不阻塞 Enterprise Knowledge v1。

Cloud Private / On-site repeatable delivery 需要其 Dedicated Deployment 最小運維能力；Future SaaS 若通過新 Review，才需要 Tenant Provisioning / Lifecycle、Shared Platform Health、Production Access Boundary、Tenant-to-runtime Mapping、Capacity / Incident Scope 等最低能力。

## 9. Data Portability / Migration

目前 Cloud Private / On-site 共用 portable Schema、Stable ID、Version Metadata、Export / Retention Contract；Future SaaS 若通過新 Review也必須延續相同 Product Contract。

优先实现 Dedicated Migration：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

SaaS ↔ Dedicated 的 Export / Import、Secret Rebind、Connector Reauthorization、Cutover / Rollback 在 SaaS / Migration Phase 完成。

## 10. Future / Reserved SaaS Governance Gate

本節不構成目前 Requirement。Future SaaS 若重新通過 Review，在宣稱 Ready 前至少确认：

- Tenant Isolation / Cross-tenant Negative Tests。
- Staff Production Access / Break-glass Boundary。
- Shared Secret / KMS Tenant Boundary。
- Tenant-scoped Backup / Restore / Retention / Offboarding / Purge。
- Shared Capacity / Noisy-neighbor Protection。
- Platform Change / Release Affected Scope Audit。
- Third-party Hosting / Multi-tenant License Review。

Billing / Trial /高级 Reporting 可以按 Packaging 时序加入，但上述安全与数据治理不能因为商务模块尚未完成而省略。

## 11. 正式摘要

- Current Scope / Release Gate 决定现在做到哪里。
- Domain Policy 决定能力启用时怎么做。
- 目前 Cloud Private / On-site 共用同一 Product Contract。
- SaaS-specific 複雜度維持 Future / Reserved；只有新 Specification Review 通過後才進 SaaS Delivery Track，不提前到 Hero Demo / Enterprise Knowledge v1。
- 成熟、可替换、可治理的通用能力优先整合。
