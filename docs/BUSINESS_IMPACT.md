# Business Impact / 成效分析

本文件定義 AI Box 的 Business Impact 原則。完整成效分析屬 Reporting / Governance Domain，不阻塞 Hero Demo / Enterprise Knowledge v1。

目前正式交付模式為 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。兩種模式共用可驗證 Event / Usage / Knowledge / Connector 指標語意；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved，若未來啟動也不得把跨 Tenant 資料暴露給客戶管理員。

## 1. 原則

Business Impact 只使用 AI Box 上線後自行產生、可驗證的 Event / Usage / Workflow / Knowledge / Connector 資料。

不要求客戶為了 ROI 額外整理導入前歷史資料，也不自行推算：

- 節省金額
- ROI 百分比
- 假設人力成本
- 沒有 Evidence 支援的效率提升

沒有可靠資料就不產生該指標。

## 2. Enterprise Knowledge v1

第一個可銷售產品能力只需保留未來分析所需的可靠 Event / Metadata，並提供基本 Usage / Knowledge / Security / Source Health 可見性。

完整 Business Impact Dashboard、跨期間趨勢分析、管理層報告不阻塞 Sellable v1。

## 3. 可驗證指標

後續可逐步使用：

- Active Users
- Questions / Conversations
- `ANSWERED / PARTIAL / UNVERIFIED / NO_SOURCE / UNANSWERED` 分布
- Citation / Evidence 使用率
- Knowledge Gap 新增 / 解決
- Source Sync / Parser / Connector Success Rate
- Draft 產生與採用（有可靠事件時）
- Workflow / Tool Execution（進入產品後）
- User Feedback
- Department Adoption

不得使用未校準的 Similarity / Rerank / LLM Self-score 當作答案正確率。

## 4. 趨勢比較

只比較系統自身可驗證歷史，例如：

```text
本週 vs 上週
本月 vs 上月
最近 30 天 vs 前 30 天
某次 Knowledge / Retrieval Policy 更新前後
```

任何改善描述都必須能追溯到實際 Metric / Event。

## 5. 時間指標

若流程有可靠 Timestamp，可計算 Knowledge Gap 建立到解決時間、Upload / Parse / Index 時間、Connector Sync Duration、Workflow / Tool Duration、Approval Waiting Time 等。

不得推測「如果沒有 AI 原本需要多久」。

## 6. AI 解讀

AI 可以根據 Reporting Service 已計算的指標產生白話摘要、趨勢說明、異常整理與改善建議。

AI 不得自行製造 Baseline、金額 ROI、虛構工時或修改原始 Metric。

## 7. Source of Truth

Business Impact 使用既有 Event / Reporting Data，不建立另一套互相矛盾的統計來源。

所有重要數字必須可追溯到原始 Event / Query / Aggregation Version。

## 8. SaaS Boundary

SaaS Tenant-facing Business Impact 只能使用該 Tenant 有權資料。跨 Tenant Benchmark、平台平均值或產業比較若未來產品化，必須有明確 Aggregation / Privacy Policy，且不能讓單一 Tenant 或敏感 Business Metric 可被反推。

SaaS Shared Infrastructure Cost Attribution、Model Cost、Usage Billing Impact 可在 Pricing / Packaging 与 Usage Metering 正式启用后加入；未有可靠成本与计量资料前不制造 ROI / Margin 数字。

SaaS Platform Operations 可使用 Tenant / Partition 维度分析 Capacity / Failure Impact，但这些是内部 Operational Metrics，不自动成为 Customer Business Impact 指标。
