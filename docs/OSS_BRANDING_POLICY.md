# Third-party Component / Branding / License Policy

本文件定義 AI Box 對開源、Source-available、Fair-code 與商用第三方元件的授權、再散布、品牌揭露與 Release Gate。

本文件是工程與產品交付規則；正式法律判讀遇到條款歧義時，必須取得上游書面確認或專業法律意見，不由 AI Box 自行猜測授權範圍。

## 1. 正式原則

AI Box 不以「完全白牌」作為必要條件，也不把所有可讀原始碼的第三方元件統稱 OSS。

第三方元件至少區分：

```text
OPEN_SOURCE
SOURCE_AVAILABLE
FAIR_CODE
COMMERCIAL
UNKNOWN
```

只有 License、Use Case、Distribution / Hosting Mode 與實際交付拓撲都明確符合時，才可進入正式 Release。

- 不為單純移除 Logo 優先購買商業授權。
- License 要求保留 Branding / Copyright / Attribution 時，原則上保留。
- 第三方名稱 / Logo 不得暗示官方合作、代理或背書，除非確實取得授權。
- AI Box 是整體產品與服務主品牌。
- License Review 與 Branding Review 分開；保留 Logo 不代表使用方式已符合 License。
- Dedicated、Managed Hosting、Provider-owned SaaS、Shared Multi-tenant、Embed / Resell 視為不同 Use Case，不能互相沿用審查結論。

## 2. 正式交付模式與授權邊界

AI Box 正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

Cloud Private / On-site 的目前基準是 Dedicated Customer Data Plane。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；若未來正式啟動，每個第三方元件是否能共享，仍必須由 License、Hosting / Multi-tenant 條款與安全邊界逐項決定。

不得因保留 Future SaaS 方向，就自動把 Dedicated Component 改成 Shared Runtime 或把它視為目前已支援模式。

SaaS Release 前，所有 Source-available / Fair-code / AGPL / Commercial Component 都必須針對實際 SaaS 使用方式重新做 Use-case License Review。Dedicated Deployment 的 `APPROVED` 不自動代表 Shared SaaS `APPROVED`。

## 3. Enterprise Knowledge v1 Runtime 邊界

### Dify

Dify 可作 Enterprise Knowledge v1 的 AI Workflow / Model Runtime，但必須遵守目前 pinned version 的實際 License。

目前已核准的使用方式：

```text
1 AI Box customer / tenant
→ dedicated Dify runtime / workspace
→ Dify 不作未授權跨客戶 multi-tenant service
```

這個 Dedicated 模式可用於 Cloud Private、On-site，也可在 SaaS Track 中作 per-tenant Runtime，只要實際部署、維運與授權條件一致。

正式限制：

- 不使用 Dify Source Code 經營未取得書面授權的 Multi-tenant Environment。
- AI Box 正式客戶 UI 不依賴 Dify Frontend。
- 維運人員若使用 Dify Frontend / Console，不移除或修改 License 要求保留的 Logo / Copyright。
- Dify Workspace / App ID 只作 Runtime Mapping，不作 AI Box Product SOT。
- Dify Major / License Change 必須重新 Review，不能只因 API 相容就自動升級。
- SaaS 若要跨 Tenant 共享 Dify，必須先取得符合實際使用方式的授權與安全審查；未完成前只能採 per-tenant Dedicated Runtime / Workspace 或替換成通過審查的 Model Runtime。

### n8n

n8n 不屬 Enterprise Knowledge v1 必要 Runtime，也不進 Sprint 0～8 Acceptance。

目前正式規則：

```text
Enterprise Knowledge v1
→ 不 bundle n8n
→ 不保存客戶 n8n credential
→ 不以 n8n health 阻塞產品 Ready
```

未來進入 Enterprise Integration / Business Module 時，若確認需要 n8n，必須依當時實際 Delivery Mode 與 Use Case 做 License Review。Customer-owned internal instance、供應商代管、SaaS Shared Runtime、Embed / Resell 都需分開判斷；條款不適合時改用其他成熟可替換 Runtime，不改 AI Box Action / Connector / Audit Contract。

### Queue / Worker Runtime

AI Box Product Contract 不永久固定 Queue / Worker Runtime。Manual Upload ingestion 的真實
async workload 出現後，Technical BOM 已依 Build / Adopt / Extend Recon pin PgQueuer 1.3.2
作目前實作；Valkey / Celery 不進目前 AI Box dependency set。

PgQueuer 使用 MIT License，正式 Bundle 必須保留 copyright / license text，並把 exact
package與 transitive dependencies 納入 License / Notice / SBOM Review。AI Box Domain 不依賴
PgQueuer permanent ID / schema；替換 Queue 不改 Tenant、Knowledge、Action、Audit 等正式
狀態。

SaaS 若共享 Queue / Cache Runtime，除 License Review 外還必須完成 Tenant Context、Queue / Key Namespace、防 Cross-tenant Access、Capacity / Noisy-neighbor 與 Failure Blast Radius 驗證。

### Grafana

Grafana 可作 Optional Operator Tool，不是 Enterprise Knowledge v1 Customer Product Contract 或 Sellable Acceptance 必需元件。

若某 Release 要正式散布、修改、代管或在 SaaS Operator Environment 使用 Grafana，依當時 exact edition / version / plugins 與實際使用方式確認 AGPL / Notice / Source Availability / Trademark Requirement。可以不 bundle Grafana，或改用其他核准工具。

### Open WebUI

Open WebUI 只保留 Development / Optional Auxiliary Use，不作 Enterprise Knowledge v1 正式 UI、Authentication SOT、Knowledge SOT 或 Acceptance Requirement。

正式 Customer UI 使用 AI Box Web。

## 4. 其他第三方元件

PostgreSQL、Keycloak、Caddy、Prometheus、restic、rclone、React、Vite、Ant Design、FastAPI、SQLAlchemy、Alembic、Playwright、PgQueuer，以及某 Release 實際選用的 pgvector、Docling、RapidOCR / ONNX Runtime、openpyxl、Valkey、Celery 等，都必須跟隨 pinned Release Manifest 做 Version-specific License / Notice Review。

「目前常見為 permissive / open-source」不能取代實際 Artifact Review。

若新版本出現以下任一變化，Upgrade / Delivery 先進 Review：

- License Change
- Commons Clause / Source-available Restriction
- Network Copyleft
- Multi-tenant / Hosting Restriction
- Embed / Resell Restriction
- Trademark / Branding Requirement
- Commercial-use Restriction

## 5. Release License Manifest

正式 Release 至少保存：

```text
component_name
component_version / image_digest
source_reference
license_class
license_name / SPDX identifier when applicable
license_text / notice reference
approved_use_case
delivery_mode
distribution_mode
hosting_mode
multi_tenant_use
frontend_exposed
modification_status
attribution_requirement
source_availability_requirement
reviewed_at
review_result
```

`review_result`：

```text
APPROVED
APPROVED_WITH_OBLIGATIONS
BLOCKED
REVIEW_REQUIRED
```

Runtime / Dependency 版本、Delivery Mode 或使用方式改變後，原 `APPROVED` 不自動沿用。

## 6. Release Gate

正式 Release 前至少確認：

1. 實際 pinned Version / Image 與 Review Version 相同。
2. 使用方式符合上游 License；不能只看 Component Name。
3. Required License Text / NOTICE / Attribution 已提供。
4. Source / Modification Disclosure Requirement 已符合。
5. Branding Requirement 已符合。
6. 未把 Source-available / Fair-code 誤稱為「無限制開源」。
7. 未因 Customer-owned Infrastructure 就假設 Hosting / Managed Service 限制消失。
8. SaaS Shared / Multi-tenant 使用沒有沿用 Dedicated Deployment 的審查結果。
9. 條款存在實質歧義時，Release 保持 `BLOCKED / REVIEW_REQUIRED`，取得書面確認或替換元件後再放行。

## 7. Third-party Software / Notices

正式產品需提供 Third-party Software / Open Source Notices 頁面或交付文件，至少列出：

```text
Component Name
Version
License / License Class
Source / Project Reference
Copyright / Attribution
Modification Status
Required Notice / Source Reference
```

這是交付與合規資料，不要求一般 SME 使用者理解這些技術細節。

## 8. Own vs Integrate

第三方元件可以替換，但 AI Box 必須保留自己的：

- Stable ID / Product Contract
- Identity / Permission
- Knowledge / Retrieval / Citation Contract
- Connector / Action / Approval
- Event / Audit
- Backup / Recovery / Update State
- Customer-facing Health State

因 License Change、Delivery Mode 或 Runtime Topology 替換第三方元件時，不得迫使客戶重建上述正式資料。

## 9. Future / Reserved SaaS Release Rule

本節不構成目前 Requirement。Future SaaS 若重新通過 Scope Review，仍必須有獨立的 Third-party Hosting / Multi-tenant Review。

Provider-owned Shared Dify、Shared Automation Runtime、Shared Database / Cache / Search 等不能因技術上可運行就直接視為允許。每個 Component 需要同時通過 License、Security / Tenant Isolation、Data Boundary、Backup / Recovery、Capacity / Failure Isolation Review。

未通過 Shared Review 的元件可採 per-tenant Dedicated / Partitioned Topology；若仍不符合條款則替換元件。
