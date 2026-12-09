# AI Box Product Principles / 全域產品設計原則

本文件保存跨 Domain 的長期產品原則。Release Scope 以 `docs/CURRENT_SCOPE.md`、目前 Release Gate 與 `docs/SPECIFICATION_AUTHORITY.md` 為準。

正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

`SAAS`、Billing 與 Multi-tenant SaaS 為 Future / Reserved。兩種目前模式共用 AI Box Product Contract、Stable Identity、Tenant / Permission、Knowledge、Conversation / Citation、Audit / Evidence、Secret、Backup / Recovery 與 Replaceable Runtime 原則；Infrastructure / Topology / Operations 可以不同，但不得形成兩套互不相容的核心產品。

## 1. SME-first

主要客戶是 20～200 人中小企業。產品不得假設客戶具備專職 AI Engineering、DevOps、SRE 或 Security 團隊。一般使用者與管理員先看到白話結果、影響與可執行動作；底層 Runtime 細節只放 Advanced / Operator View。

## 2. Managed-by-default

Customer-owned 不等於 Customer-operated。Backup、Restore Test、Credential Health、Update、Monitoring 與日常維護應盡量由產品或維運服務主動完成，不把 Commodity Infrastructure 操作負擔推給 SME。

## 3. Preserve Existing Business Habits

AI Box 接入企業既有 NAS、Google Drive、OneDrive / SharePoint、ERP / CRM、Email、Identity 等平台，不要求員工為 AI 維護第二份正式資料。原系統保持其 Source of Truth；AI Box 保存必要 Mapping、Permission、Product State 與 Evidence。

## 4. Clear Source of Truth

AI Box 自己掌握的正式狀態包括：

- Tenant / Deployment / Instance Stable Identity。
- User / Membership / Role / Department / Identity Link。
- Knowledge Base / Source / Document / Version / ACL / Source Mapping。
- AI Box-owned Uploaded Original File。
- Runtime Mapping / Product Readiness。
- Conversation / Message / Citation / Answer Status。
- Connector Sync State / Health / Freshness。
- Event / Audit / Alert。
- Backup / Recovery / Update / Health Product State。
- SecretStore / Credential Reference。

企業 NAS / Drive 是外部文件 SOT；ERP / CRM / Accounting 是交易與業務 SOT；Dify、Parser、Vector Index、Workflow、Queue、Model Runtime 等是 Runtime / Derived Capability。不得讓 Derived Runtime 反向成為唯一恢復來源。

## 5. Customer Data Ownership and Portability

客戶資料歸客戶所有。License、Maintenance、商務爭議或 Offboarding 不得成為刪除、破壞、扣押或阻止合理取回資料的手段。不可重建的正式狀態必須具備 Backup / Restore / Export / Migration 路徑。

## 6. Tenant Isolation before Topology Optimization

Tenant 是安全邊界。Dedicated 或 Shared Infrastructure 都不能降低 Tenant Isolation。任何 Shared DB / Storage / Queue / Search / Runtime 必須有 Tenant Context、Cross-tenant Negative Test、Backup / Restore Boundary、Operational Isolation 與必要 Capacity Guardrail。

第三方 Runtime 若 License 或安全模型不適合跨客戶共享，採 Dedicated / per-tenant boundary、取得授權或替換元件。

## 7. AI Assists; Deterministic Controls Decide

AI 可以摘要、分類、解釋與提出建議；以下由 deterministic backend / policy 決定：

- Authentication / Authorization / ACL。
- Retrieval candidate scope。
- Action Risk / Approval / Side Effect。
- Connector Permission。
- Alert / Notification Rule。
- Update / Migration Compatibility。
- Entitlement / Quota。
- Citation Integrity / Answer Status 的產品判定。

模型不得自行擴張權限、創造 Citation、批准 Action 或把 Self-confidence 當產品真實狀態。

## 8. Least Privilege and Credential Separation

Connector、Cloud、Database、Backup、Remote Support、Model Provider 等 Credential 使用 Least Privilege，透過 SecretStore / `credential_ref` 管理。高影響 Security Domain 不使用跨客戶、跨能力的萬用 Credential；Secret 不進 Git、Prompt、一般 Log、前端或普通 Audit Payload。

## 9. Safe Defaults, Advanced Options Later

預設採 Private-by-default Knowledge、Read-only Source、可恢復 Update / Backup、最小公開服務面。進階 DLP、Customer KMS、Local GPU、複雜 Approval、Active-Active 等只有在風險或付費需求成立後再加入。

## 10. Recoverable Change over Clever Change

Update / Migration / Runtime Replacement 優先可恢復性：

```text
pre-check
→ backup / recovery point
→ change
→ smoke / security regression
→ observation
→ stable or rollback / replacement
```

重大 Runtime 變更可採 generation replacement；普通 patch / minor 不強迫無意義地全量重建 Derived Index。

## 11. Evidence-by-default, but Lightweight

重要操作保存足以追蹤責任與恢復問題的必要 Evidence，不為 Audit 再製造一套敏感資料副本。Detailed Trace、Runtime Log、Retrieval Debug Evidence 可短期保存；Conversation / Message / Citation / Security Event 等依產品 Retention 管理。

## 12. Replaceable Runtime, Stable AI Box Identity

第三方 Runtime / Provider / Cloud / Source ID 只能作 Mapping。替換 Dify、Parser、OCR、Embedding、Vector/Search、Model Provider、Queue、Storage 等能力，不應迫使客戶重建 Tenant、Identity、ACL、Conversation、Audit 或 Business Object。

## 13. Standardized Product before Per-customer Snowflakes

優先共用 Schema、Adapter、Deployment Profile、Connector Contract 與 Policy。Customer-specific Integration 與共用產品程式分離。設計必須讓一人 / 小型供應商團隊可長期維護。

## 14. Secure Integration over Public Exposure

On-site / Customer LAN 優先 LAN、Private VPN、outbound connector/agent、TLS/mTLS 等受控方式；Database、Broker、SMB、PVE、Runtime Admin、Secret Backend 不為整合方便直接暴露 Public Internet。

## 15. Validated Usability over Process Completion

`READY / HEALTHY / STABLE / PROTECTED` 表示已通過實際可用性驗證，不只是某個程式步驟成功。例如：

- Uploaded / Parsed 不等於 Knowledge `READY`；必須能實際安全 Retrieval。
- Backup file 存在不等於 `PROTECTED`；需要 Integrity / Restore Test。
- Container 啟動不等於 Update `STABLE`；需要 Smoke / Observation。

## 16. Evidence before Confidence

對外優先呈現 Citation、Evidence、Source Freshness、Conflict、Answer Status 與限制。未校準的 Vector Similarity、BM25、Rerank Score、LLM Self-score 不得包裝成精確「答案正確率」。

## 17. Own the Product Contract; Integrate the Capabilities

核心工程策略：

> **盡量不開發 Commodity Infrastructure，只開發客戶願意付錢、且需要由 AI Box 長期掌握的那一層。**

AI Box Own：Stable Product State、Identity / Permission、Knowledge Metadata / ACL、Evidence / Citation、Conversation、Connector Product Contract、Governance、Deployment / Recovery / Update Contract。

成熟外部能力透過 API / Adapter / Plugin 整合。產品價值以企業使用效果、安全性、可靠性與可維護性衡量，不以自行開發多少基礎設施衡量。

## 18. Mandatory Recon before Large Custom Development

任何較大的新功能、基礎能力或高風險模組，在寫正式實作前先做：

```text
Requirement
↓
GitHub / OSS / Existing Runtime Recon
↓
Build / Adopt / Extend Decision
↓
Architecture / Data Boundary Fit
↓
License / Security / Maintenance Check
↓
Define Product Boundary
↓
Implementation
```

特別是 Authentication、SSO、RAG、Parser、OCR、Vector DB、Workflow、Model Gateway、Observability、Storage、Queue、Connector Protocol、Backup、Metrics 等領域，不得在未完成 Recon 前直接大量自研。

## 19. Build / Adopt / Extend Threshold

初步判斷標準：

| 可復用程度 | 預設決策 |
|---|---|
| `>=80%` | Adopt：直接使用成熟元件 |
| `50–80%` | Extend：API / Plugin / Adapter 擴展 |
| `30–50%` | 評估能否抽取成熟核心模組，再補產品層 |
| `<30%` | Build：可考慮自行開發 |

百分比不是機械 KPI；Security、License、Data Boundary、Upgrade Risk、Community / Maintenance 狀態可以推翻單純功能重疊度。但任何偏離上述預設的決策都應說明理由。

## 20. Minimize Forks

預設優先順序：

```text
Official API / SDK
→ Configuration / Extension Point
→ Plugin
→ Adapter / Sidecar
→ Upstream Contribution
→ Fork（最後手段）
```

Fork 只有在產品核心價值或必要安全修正無法透過其他方式達成時使用；必須明確承擔 Upstream Sync、Security Patch、License 與 Release Maintenance 成本。

## 21. Keep Runtime Internals out of Product Contract

Queue、Vector Backend、Parser Library、Runtime DB Schema、Dify Worker、Redis/Celery 等內部實作可以出現在 Technical BOM / Runtime Manifest / Operator Telemetry，但不得在高層 Product Scope、Customer API 或 Stable Domain Model 被寫死，除非客戶真的依賴該語意。

Customer-facing Health 應描述能力：Application、Identity、Knowledge Runtime、Model Provider、Connector、Backup、Storage 等；底層 component health 放 Operator View。

## 22. Security Boundary before Runtime Convenience

正式 Knowledge 路徑必須：

```text
Identity / Membership
→ Permission Scope
→ authorized candidates
→ Retrieval / Rerank
→ authorized Context only
→ Model Runtime
→ Citation Integrity / Answer Decision
```

不能把完整資料送進 Runtime / Model 後，再只靠 Prompt 要模型「不要回答」。Runtime 的 RBAC、Dataset permission 或 UI permission 不取代 AI Box Authorization。

## 23. Derived Runtime must be Rebuildable

Chunk、Embedding、Vector、Keyword Index、Runtime Workflow Log 等 Derived State 可以有 Accelerator Backup，但產品災難恢復不能只依賴它們。至少要能從：

```text
AI Box Product SOT
+ Original / External Source
+ Runtime Profile / Version
+ Plugin / Workflow Artifacts
+ Secret Rebind Path
```

重建有效 Runtime，並通過 ACL / Citation / Retrieval Negative Regression。

## 24. Connector Core and Connector Certification are Separate

Source Connector 是可插拔產品能力。Transport / OAuth / SMB Protocol / SDK 優先復用成熟官方能力；AI Box 自己掌握 Stable Object Mapping、Reconcile、Confirmed Delete、ACL Mapping、Freshness、Health 與 Product State。

未使用的 Connector 不應阻塞其他客戶的 Paid Pilot。Core Product Gate 與 Connector Certification 分離；Standard Bundle 可以要求特定 Connector 組合。

## 25. Build by Release Gate, Preserve Delivery Strategy

Release Gate 決定「現在做到哪裡」，也不把 Future / Reserved 平台工程提前到目前版本。Hero Demo、Paid Pilot、Enterprise Knowledge Core、Connector Certification 與兩種私有化 Delivery Readiness 分開判斷；Future SaaS 必須重新進 Review 才能成為正式 Track。

## 26. Avoid Premature Enterprise Complexity

目前客戶沒有實際風險 / 合約需求時，不提前造完整 SIEM、WORM、Blockchain、Fleet CRM、Case Suite、Active-Active、複雜 DLP、複雜 Model Router、完整 Billing Platform 等。安全底線不能省，但平台化必須由真實交付需求驅動。

## 27. Human Interaction Window / 人工作業期限

`HUMAN_INTERACTION_WINDOW_V1` 的產品原則是：需要使用者登入、授權、連結、註冊或確認的 AI Box 自有步驟，從介面真正可操作的 `ready_at` 起，必須滿足 `human_expires_at >= ready_at + 3600 seconds`。外部 Provider 的期限仍由 Provider 決定；AI Box 不宣稱能延長 LINE、Google 或其他第三方簽發的短效能力。

使用者等待時間與完成確認後的機器安全能力必須分層。短效 Access Token、Redirect Ticket、API Timeout、網路 timeout、cache、背景 retry 或 privileged re-auth freshness 不得因本原則一律延長；但它們也不得在可安全續期或重新認證的情況下，提前毀掉尚未到期的人工作業。重新整理或重開頁面不延長絕對截止時間，權限撤銷、Membership 停用、明確取消、身分切換、重播或不確定副作用仍可立即終止。

詳細 closed contract、現行盤點與例外見 `docs/HUMAN_INTERACTION_WINDOW_POLICY.md`；LINE Provider token 必須在最後確認時才即時簽發的設計見 `docs/IDENTITY_CHANNEL_MODEL.md`。

## Cross-domain Review Protocol

重大 Architecture / Product Topic、Release Gate、Third-party Boundary 或 Schema 改變後，至少檢查：

- Domain 文件是否互相衝突。
- 是否存在兩個 Source of Truth。
- 是否把 Commodity Capability 錯誤升格成 Product SOT。
- 是否有 Tenant / Permission / Secret 旁路。
- 是否新增不必要長期資料副本。
- 是否能 Backup / Restore / Replace Runtime。
- 是否把某個 Connector / Delivery Mode 的需求錯誤變成所有客戶的串行依賴。
- 是否先完成 Build / Adopt / Extend Recon。
- 是否有不必要 Fork。
- Release Gate 是否被 Future Domain 誤擴張。

正式 Review 未完成前維持 `REVIEW_REQUIRED`。
