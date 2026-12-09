# AI Box 貢獻與執行規則

## 產品權威與修改範圍

先讀 [文件索引](docs/PROJECT_INDEX.md)、[目前範圍](docs/CURRENT_SCOPE.md)、[產品原則](docs/PRODUCT_PRINCIPLES.md)、[規格權威](docs/SPECIFICATION_AUTHORITY.md) 與 [Review Gate](docs/SPECIFICATION_REVIEW_STATUS.md)，再依改動讀相關 Domain Policy。

目前部署模式是 `CUSTOMER_OWNED_CLOUD_PRIVATE`、`ON_SITE`。SaaS / Billing / Multi-tenant SaaS 為 Future / Reserved。公開內容整理不新增產品能力、不改正式 Scope、不代表 Release Acceptance。

一般產品 Coding 需要相應 Gate 允許；`REVIEW_REQUIRED` 期間只做規格修正、Recon / Compatibility / Validation、修正既有安全邊界衝突與必要 Security Fix。不要用文件整理或單一測試 PASS 冒稱全域 Gate 已通過。

## 資料與安全

- 保留 Tenant / Deployment / Instance Stable ID；第三方 ID 只作 Mapping。
- ACL 在 Retrieval Candidate 形成前生效，外部 Model Call 前重新核對必要的目前權限。Dify / LLM 不具有 AI Box Authorization Authority。
- `DENIED` 與 `NO_SOURCE` 分開；Citation 只能來自已授權的 deterministic Evidence Mapping。
- Secret 只由 SecretStore / `credential_ref` 持有，不進 Git、Prompt、一般 Log、前端或 Workflow DSL。
- 不提交真實客戶資料、聊天原文、個人資料、正式 `.env`、Token、私鑰或 Recovery Key。
- 保留既有修改與產物；未授權不得 reset、clean、stash、廣泛 restore、覆寫資料或改公開設定。

## 開發與驗證

Gateway 使用 Python >=3.12 與 `gateway/constraints.txt`；從 `gateway/` 執行專案虛擬環境的 `python -m pytest -q ../tests`。Web 使用 `web/package-lock.json`，從 `web/` 執行 `npm ci`、`npm run test:unit` 與 `npm run build`，需要時跑 Playwright。

依改動選擇有意義的測試。跨 Tenant Resource 要有負例；資料庫 Security Invariant 使用真實、隔離的 PostgreSQL integration test。Container Running、HTTP 200 或 mock 成功不能代替產品正式驗收。

重大架構、安全、Schema、部署、第三方邊界或跨模組變更先保存計畫，實作後記錄真實命令、版本、結果與限制，並由不同代理或 reviewer 獨立審查。依既有 Gate 判定完成，不自動 commit / push / deploy。

Codex with ChatGPT（C2C）已停用；由 Codex 在工作區完成規劃、測試、獨立審查及紀錄，不重建連接。

面向台灣使用者的 UI、文件與錯誤訊息使用繁體中文及台灣用語；程式 Identifier、API、Protocol 與第三方名稱維持英文。
