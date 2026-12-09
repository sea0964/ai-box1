# 使用統計、Audit 與 Reporting Policy

本文件定義 Reporting / Audit Domain 的正式語意。它不代表 Enterprise Knowledge v1 必須一次完成完整報表平台；Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、`docs/SELLABLE_KNOWLEDGE_V1.md` 與 `docs/ROADMAP.md` 為準。

規則目前適用 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。AI Box 的 Audit 定位是 Operational Accountability / Service Evidence；第一階段不做司法鑑識、WORM、Blockchain、不可否認性或完整 SIEM。

## 1. Enterprise Knowledge v1 最低要求

`AI Box Enterprise Knowledge` 至少要求：基本 AI / Knowledge 使用量、Answer Status、Citation / Source 使用、Permission Denied / Insufficient Evidence、管理員匯出事件、Knowledge Source Health / Freshness、Backup / Restore Test / Update / Core Health，以及可下載的 Usage Evidence。

完整 Daily / Weekly / Monthly Report、Custom Template、Scheduled Delivery、Risk Review 与 Case Workflow 属后续 Governance Domain。

## 2. 使用量與採用

可逐步統計 Conversation / Question Count、Active Users / Days、Channel、Model / Provider、Token / Cost（可取得時）、Knowledge Retrieval / Citation、Tool / Connector Call、Answer Status、Permission Denied、Response Latency。

所有 Tenant-facing 统计必须 Tenant-scoped；SaaS Shared Infrastructure 中的运营指标不能通过 Customer Dashboard 泄漏其他 Tenant 的 Usage、Cost、Error 或容量信息。

## 3. Knowledge Quality

优先使用可验证指标：Retrieval Success Rate、Citation Rate、Answer Status 分布、Knowledge Gap / Resolution、Source Freshness、Conflict Count、Failed Document / Sync Count。

不得把未校准 Similarity、Rerank 或 LLM Self-score 包装成精确答案正确率。

## 4. Knowledge Gap / Technical Issue

`NO_SOURCE` 等真正缺资料的问题可形成 Knowledge Gap；`TOOL_FAILED` / Connector Failure 是 Technical Issue；`DENIED` 是 Permission / Security Event。三者不混算。

## 5. Event / Alert / Risk Finding

```text
Event
→ deterministic Alert Rule
→ Alert
→ Notification
→ optional Case
```

Risk Finding 可提供趋势与建议，但不能自行绕过 deterministic Rule 产生正式 Notification / Case。

## 6. Reporting Domain（後續）

可支持 DAILY_SECURITY、WEEKLY_AI_USAGE、WEEKLY_KNOWLEDGE_QUALITY、MONTHLY_MANAGEMENT、Custom Template、Scheduled Report、Web / Email / PDF / CSV、Department / Role scoped report。

统计由 deterministic Reporting / Audit Service 计算；AI 只做摘要、解释与建议。

## 7. Evaluation / Regression

RAG / Permission / Citation 使用可重跑 Evaluation Set，并追踪 model / provider、prompt / workflow version、knowledge / index version、retrieval policy、connector version、permission policy version。

Evaluation 不与一般使用统计混成无法追溯的单一分数。

## 8. Audit 原則

- Permission 由 Gateway / Policy 强制，不靠 Audit 补救。
- Permission Denied、高风险 Action、重要 Configuration Change、Backup / Restore、Secret / Credential、Update / Rollback 等需 Event / Audit。
- Audit Record 不允许一般 UI 任意改历史内容。
- 敏感 Audit 受 RBAC / Content Access Policy 控制。
- 查看敏感 Audit / Conversation 本身也应 Audit。
- Secret 不进一般 Audit Payload。
- Retention 依 `docs/RETENTION_EXPORT_POLICY.md`。

LINE handoff的`enabled/disabled`變更、key-policy generation / compromise revoke、derived-key cache
probe與restore fence activation屬deployment/release security Audit，不建Tenant Product Event。證據只保存
bounded actor/service identity、fixed reason code、optional incident/reference ID、non-secret config generation、
node-count/probe result、release SHA與UTC time；禁止raw key、key/policy inventory、fence exact value、token/cookie/
nonce/digest。Restore完成證據必須記錄all-node generation一致、cache health與新node readiness probe通過，
不得只記單一node或operator口頭確認。

Future SaaS Platform Operation 若啟動还需记录：

```text
staff / service actor
affected tenant / partition / cohort
platform operation
before / after or release reference
result
reason / incident reference
```

Shared Operation 若影响多个 Tenant，必须保留实际 Affected Scope，不能只记「平台更新成功」。

## 9. 数据模型方向

可逐步建立 usage_events、knowledge_usage_events、feedback、permission / security audit、risk_findings、audit review / schedules / rules、reports、evaluation sets / runs / results。

这不是要求 Enterprise Knowledge v1 一次建立所有 Table。

## 10. Future / Reserved SaaS Delivery Minimum

本節不構成目前 Requirement。Future SaaS 若重新通過 Review，在宣稱 Ready 前至少需要：

- Tenant-scoped Product Usage / Health。
- Shared Platform Health / Capacity 仅供有权 Staff 使用。
- Cross-tenant Analytics 默认禁止向 Tenant Admin 暴露。
- Tenant / Partition / Release Cohort 作为 Operational Audit 维度。
- Production / Break-glass Staff Access Audit。
- Billing / Usage 数据若启用，和 Product Usage / Security Audit 分开管理。

完整 SaaS Billing Report、Management Report 与高级 Cross-tenant Operations Analytics 可按 Roadmap 后续增加。

## 11. Current executable Usage Evidence slice

目前 Dedicated mode 已提供 Tenant Admin 可下載的 `AI_BOX_USAGE_EVIDENCE` v1 closed JSON。聚合只使用 Product DB Tenant-bound relations；不輸出逐人、逐問題、逐文件或 Customer content。Message／Event／Citation usage metrics 使用報告 `[start,end)`；Knowledge Source health/freshness 沒有歷史 state，故明確標為 `as_of = generated_at` 的 current snapshot，不宣稱可重建歷史期間狀態。`PARTIAL` 依目前 Answer Contract 計為 Insufficient Evidence，`NO_SOURCE` 獨立；若語意改變必須 bump report version。Artifact 綁定 Tenant、Deployment、commit、release 與 policy version，完成驗證後才建立 evidence/audit。完整 contract 見 `docs/CUSTOMER_DATA_EXPORT_USAGE_EVIDENCE_V1.md`。
