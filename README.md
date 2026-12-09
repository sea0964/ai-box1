# AI Box

AI Box 是以企業資料與文件為核心的 AI 助手。客戶操作由 Web 與 LINE 進入，產品層負責身分、Tenant、Membership、ACL、知識來源、Conversation、Message、Citation 與可恢復的資料狀態。

本儲存庫提供 **Customer Data Plane 可審查原始碼候選**。產品契約、程式實作、測試結果與正式客戶驗收各有獨立證據。

## 產品與資料邊界

目前交付模式為 `CUSTOMER_OWNED_CLOUD_PRIVATE` 與 `ON_SITE`。`SAAS`、Billing 與 Multi-tenant SaaS 是 Future / Reserved，不是目前可設定的部署模式。

AI Box 自己掌握產品資料、權限與引用；Parser、OCR、Retrieval、Workflow 和 Model Runtime 採可替換的第三方元件。第三方 Runtime 不具有 AI Box 的授權權威，無權文件不得進入 Retrieval Candidate、Reranker 或模型 Context。

私有 Management Platform 不是這個候選樹的啟動前置。客戶資料、原始檔案、Identity Security State 與必要的 Secret Recovery 路徑由客戶資料平面保護；公開版不包含私有管理平台、客戶原文、營運收據或內部工作紀錄。一次性人員供配、專用資料修復和特定事故復原工具留在私有維運流程。無 Manager 的完整安裝、還原與離線運作仍須以實際環境驗收，不從原始碼分離推定完成。

## 本機開發

需要 Git、Bash、Python >=3.12、Node.js 與 npm，以及 Docker / Docker Compose。Runtime 版本見 [deploy/runtime.env](deploy/runtime.env)，依賴使用既有 constraints / lockfile。

在根目錄準備環境檔，避免覆寫既有設定：

```bash
test -f .env || cp .env.example .env
chmod 600 .env
```

自行設定 `POSTGRES_PASSWORD`、`BOOTSTRAP_TOKEN`、`SECRETSTORE_MASTER_KEY`、`KC_BOOTSTRAP_ADMIN_PASSWORD` 與 `DIFY_SMOKE_ADMIN_PASSWORD`。Bootstrap token 至少32字元，Master Key 必須是32-byte base64url。不要提交 `.env` 或沿用範本提示值。外部模型、Google Drive 與 LINE 的憑證及必要授權須另行準備。

```bash
bash scripts/dev-stack.sh up
bash scripts/dev-stack.sh status
```

Web 預設為 <http://127.0.0.1:8080>。首次 Tenant / Identity 設定、第三方 Runtime 與停止方式見 [開發環境文件](deploy/cloud-private/README.md)。此 Stack 是 Development Stack，尚不能當成已驗收的正式安裝包。

## 開發驗證

在隔離虛擬環境安裝 Gateway 開發依賴：

```bash
python3.12 -m venv gateway/.venv
. gateway/.venv/bin/activate
python -m pip install --constraint gateway/constraints.txt -e './gateway[dev]'
(cd gateway && python -m pytest -q ../tests)
```

PostgreSQL / Caddy 等 integration tests 需要明確隔離的測試環境。不得把本機正式資料庫或既有客戶服務當成測試目標。

```bash
(cd web && npm ci --no-audit --no-fund)
(cd web && npm run test:unit)
(cd web && npm run build)
```

Playwright 與完整 Stack 驗證另需對應瀏覽器與 Runtime。持續整合入口見 `.github/workflows/`；測試分類與正式驗收分別判定，已知限制見 [公開候選準備範圍](docs/PUBLIC_PREPARATION.md)。

## 文件與貢獻

從 [文件索引](docs/PROJECT_INDEX.md) 開始。修改前遵守 [AGENTS.md](AGENTS.md)、目前 Scope 與安全政策；跨 Tenant、權限、Secret、備份與還原變更需要相關負例與獨立審查。請勿在 Issue、PR 或範例中貼上憑證、客戶內容、個人資料或正式環境設定。

## 授權與發布狀態

Copyright 2026 AI Box contributors.

AI Box 自有原始碼依 [Apache License 2.0](LICENSE) 授權。授權範圍與第三方條款見 [授權說明](docs/LICENSING.md)，隨附材料的第三方通知見 [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt)。

第三方元件依其自己的授權與商標條件使用。正式發布前仍需完成適用 License / Notices、素材來源、可重現依賴與完整交付驗收，詳見 [公開候選準備範圍](docs/PUBLIC_PREPARATION.md)。
