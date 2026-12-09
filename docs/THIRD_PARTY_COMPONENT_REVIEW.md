# Third-party Component Review / 第三方元件審查

本文件記錄 Enterprise Knowledge v1 目前實際 Technical BOM 的 License / Distribution / Product Boundary 審查結果，避免把「開源」誤解成可任意白牌、代管或多租戶提供。

這不是法律意見。正式商用 Release 前仍需以該次實際 Pin / Artifact 的原始 License、NOTICE、Trademark 與 Provider Terms 再確認一次。

本清單依來源的元件契約整理；正式發布須重新核對當次Artifact與適用條款，不以歷史試驗結果當成Release批准。

## 1. Release Rule

任何會隨 AI Box Deployment 一起安裝、散布，或由 AI Box 在 Managed Service 中代管的第三方元件，Release 前至少確認：

```text
exact component / version / digest
license
NOTICE / attribution requirement
commercial use
redistribution
hosting / managed-service restriction
multi-tenant restriction
branding / trademark requirement
credential / data boundary
modification status
delivery mode / topology
```

`CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE` 是目前正式 Delivery Mode。SaaS、Billing、Multi-tenant SaaS 是 Future / Reserved；Dedicated Deployment 的審查結論不自動授權任何未來 Shared SaaS topology，若啟動必須另外核對。

條款或使用模式有重大變更時，`docs/SPECIFICATION_REVIEW_STATUS.md` 必須回到 `REVIEW_REQUIRED`。

正式 `review_result` 只使用：

```text
APPROVED
APPROVED_WITH_OBLIGATIONS
BLOCKED
REVIEW_REQUIRED
```

「目前是否屬 v1 Bundle / Scope」是另一個維度，不得用第二套字串冒充 Review Result。

## 2. 目前 v1 結果

| Component | v1 Scope | Review Result | Release Note |
|---|---|---|---|
| PostgreSQL | REQUIRED | `APPROVED` | PostgreSQL License；正式 Artifact 仍需保留適用 License / Notices |
| pgvector | OPTIONAL DIFY BACKEND CANDIDATE | `REVIEW_REQUIRED` | 不屬 AI Box Product DB；需完成 Dify profile / performance / artifact promotion gate |
| Valkey | NOT IN CURRENT AI BOX CORE | `REVIEW_REQUIRED` | 若未來 Queue / Cache 選用，依 exact artifact 與 topology 重做 Release Review |
| PgQueuer | BACKGROUND INGESTION IMPLEMENTATION | `REVIEW_REQUIRED` | Pin `1.3.2` / verified tag commit `9244e71e...`；MIT；Development adoption approved，Customer Release 仍需 lock/SBOM/notice、schema upgrade、retention 與 topology evidence |
| Keycloak | REQUIRED | `APPROVED` | Apache-2.0；Pin `26.7.2`；保留 License / NOTICE / Trademark 邊界 |
| Caddy | REQUIRED | `APPROVED` | Apache-2.0；Pin `2.11.4-alpine` |
| pyca/cryptography | CUSTOMER SECRETSTORE / CRYPTO | `REVIEW_REQUIRED` | 使用既有lock的成熟crypto library；依exact wheel／transitive artifact核對License、Notices與安全性，不自行設計密碼學 |
| Dify | PINNED HERO / POC RUNTIME | `REVIEW_REQUIRED` | Pin `1.17.0` + commit；Dedicated topology 可繼續驗證，但 Customer Release 尚需 exact image/plugin inventory、SBOM、License / Notice、Security 與 regression promotion |
| Docling | EVIDENCE NORMALIZER BENCHMARK CANDIDATE | `REVIEW_REQUIRED` | Compatibility candidate 為 `docling-slim 2.123.1` + `docling-core 2.92.0`；未 promotion 為正式 Release dependency，選用時還需 pin exact model / optional dependencies |
| Microsoft MarkItDown | EVIDENCE NORMALIZER BENCHMARK CANDIDATE | `REVIEW_REQUIRED` | 只作 lightweight benchmark；不取代目前 Docling baseline，也不加入 production dependency。Production adoption 前須完成 exact-version dependency／license review、provenance validation、代表性格式資源 benchmark 與 sandbox／input-boundary review；`markitdown-mcp` 不進 production runtime scope。 |
| RapidOCR | REQUIRED WHEN OCR ENABLED | `REVIEW_REQUIRED` | Compatibility candidate 為 `rapidocr 3.9.2`；正式 Release 要 pin exact package / model weights 並逐項確認 License |
| ONNX Runtime | REQUIRED BY CURRENT RAPIDOCR ONNX PROFILE | `REVIEW_REQUIRED` | Compatibility candidate 為 `onnxruntime 1.29.0`；正式 Release 要對 Customer OS / architecture artifact 做 License / Notice / provenance / security review |
| openpyxl | REQUIRED FALLBACK | `REVIEW_REQUIRED` | 加入 Release Lockfile 時確認 exact package license / notices |
| Celery | NOT IN CURRENT AI BOX CORE | `REVIEW_REQUIRED` | 目前不在 Python dependency set；若 future async runtime 選用，再做完整審查 |
| FastAPI / SQLAlchemy / Alembic / Python libraries | REQUIRED | `REVIEW_REQUIRED` | Python dependency set 已固定；LINE handoff沿用pinned PyJWT `PyJWKSet` / `jwt.decode`作JWK/signature/claims authority，不以`get_signing_key_from_jwt`解析unverified payload；正式 Release 仍需逐項 License / Notice / SBOM 審查 |
| HTTPcore | LINE HANDOFF JWKS TRANSPORT | `REVIEW_REQUIRED` | Adopt exact `1.0.9`，BSD-3-Clause；已 promotion 為 Gateway direct dependency 並由 `gateway/constraints.txt` 固定。raw AsyncConnectionPool 本身沒有 redirect/cookie/content-decoding authority，public AsyncNetworkBackend 允許以 thin adapter 界定 resolver concurrency並保留原 host 作 TLS SNI/Host。stdlib/libc DNS與 HTTPcore shielded close都不能被 caller timeout 安全殺掉，故 Product 分別固定每 process 最多1 tracked resolver thread/future與1 whole-network task/connection；caller/route permit 準時 fail closed，late close不寫 cache，不虛稱 killable deadline。正式 Release 仍須把本列與 transitives 納入 artifact SBOM/notice |
| h11 | HTTPcore TRANSITIVE | `REVIEW_REQUIRED` | Exact `0.16.0`，MIT；constraints 固定且 LINE JWKS adapter 對 pinned incomplete/complete response-header memory behavior 有 compatibility regression。正式 Release 納入 SBOM/notice |
| AnyIO | HTTPcore TRANSITIVE / ASGI RUNTIME | `REVIEW_REQUIRED` | Exact `4.14.2`，MIT；constraints 固定。LINE adapter 不把 caller cancellation 誤當可殺死 libc resolver 或 shielded network cleanup。正式 Release 納入 SBOM/notice |
| certifi | HTTPcore TLS TRUST STORE | `REVIEW_REQUIRED` | Exact `2026.7.22`，MPL-2.0；constraints 固定，用於 Production HTTPS JWKS CA verification。正式 Release 需帶入適用 license/notice 並由 release artifact inventory 證明實際 trust-store provenance |
| React / Vite / Ant Design | REQUIRED | `REVIEW_REQUIRED` | npm dependency tree 已由 `web/package-lock.json` 固定；正式 Release 仍需逐項 License / Notice / SBOM 審查 |
| LINE Messaging API / official SDK | HERO LINE INTEGRATION | `REVIEW_REQUIRED` | 官方API／SDK僅作可替換channel adapter；Identity／ACL仍由Product持有，exact版本、License／Notice及實際Provider行為需另驗 |
| google-api-python-client | GOOGLE DRIVE HERO DEVELOPMENT CANDIDATE | `REVIEW_REQUIRED` | Adopt official `google-api-python-client==2.199.0` thin adapter，Apache-2.0、Python >=3.10、上游 maintenance mode；只使用 Drive API v3，不自行實作 OAuth protocol，不把 SDK 或 Dify plugin 變成 Product SOT。Hero development 的 `drive.readonly` 是 restricted scope；Customer Release 前仍須完成 OAuth verification／restricted-scope security assessment或證明較窄scope相容，並將 exact artifact/transitives納入 license/NOTICE/SBOM/vulnerability/provenance review。完整 wheel/sdist hash、dry-run transitive resolution、資料與失敗邊界見 `KNOWLEDGE_SOURCE_CONNECTORS.md`。 |
| google-auth | GOOGLE DRIVE AUTHORIZED-USER CREDENTIAL DEVELOPMENT CANDIDATE | `REVIEW_REQUIRED` | Direct candidate `google-auth==2.57.1`，Apache-2.0、Python >=3.10、PyPI Production/Stable；active source 已遷入 `googleapis/google-cloud-python` monorepo，舊 split repo 已 archived。第一個 machine slice 只以預先授權 Demo refresh credential 建構官方 credential；當時不加入 `google-auth-oauthlib`、不自研 OAuth flow。第三個 public OAuth slice 另行 bounded review，不改寫第一個 slice 歷史。Customer Release 前仍須 exact artifact/transitive license/NOTICE/SBOM/vulnerability/provenance與restricted-scope data-handling review；hash與邊界見 `KNOWLEDGE_SOURCE_CONNECTORS.md`。 |
| google-auth-oauthlib | GOOGLE DRIVE PUBLIC OAUTH ACCEPTANCE CANDIDATE | `REVIEW_REQUIRED` | Exact candidate `google-auth-oauthlib==1.4.1`，Apache-2.0、Python >=3.10，active source 位於 `googleapis/google-cloud-python` monorepo；只允許官方 authorization URL／backend code exchange，不成為 Product authority。wheel SHA-256 `a1be43ec69fe563ac9b2c4d6fc4334b323b21cbdc59a638b5fa34dd4d5a2a348`；sdist SHA-256 `1a83f5f2a8421dedadaa3caf25b3a710dddf85a33a63144be41c2fc79174b106`。Stage A 不安裝；Production adoption 仍須 exact dependency/license/NOTICE/SBOM/provenance/vulnerability、restricted-scope及sandbox/input-boundary review。 |
| requests-oauthlib | GOOGLE DRIVE PUBLIC OAUTH TRANSITIVE CANDIDATE | `REVIEW_REQUIRED` | Resolver candidate `requests-oauthlib==2.0.0`，ISC；wheel SHA-256 `7dd8a5c40426b779b0868c404bdef9768deccf22749cde15852df527e6269b36`，sdist SHA-256 `b3dffaebd884d8cd778494369603a9e7b58d29111bf6b41bdc2dcd87203af4e9`。只隨 exact `google-auth-oauthlib` promotion，不能被 Product code 當自研 OAuth HTTP boundary。 |
| oauthlib | GOOGLE DRIVE PUBLIC OAUTH TRANSITIVE CANDIDATE | `REVIEW_REQUIRED` | Resolver candidate `oauthlib==3.3.1`，BSD-3-Clause；wheel SHA-256 `88119c938d2b8fb88561af5f6ee0eec8cc8d552b7bb1f712743136eb7523b7a1`，sdist SHA-256 `0f0f8aa759826a193cf66c12ea1af1637f87b9b4622d46e866952bb022e538c9`。只隨 exact `google-auth-oauthlib` promotion；正式 artifact inventory 與 security review 未完成前不得標為 Release accepted。 |
| smbprotocol / smbclient | NAS / SMB EXACT-FOLDER TRANSPORT CANDIDATE | `REVIEW_REQUIRED` | `smbprotocol==1.17.0`／high-level `smbclient` 是 MIT、2026-07-07 release、Python >=3.10 且支援 Python 3.12 的 maintained candidate；wheel SHA-256 `bd1abff5417f5af83ca516a64ab8e5acece3dbdcf58d4e5e23e47f5165a77349`，review-time transitive 是 `pyspnego==0.12.2`。Dependency compatibility 已完成 recon，但 open `smbprotocol#326` 與 v1.17.0 referral path 使 exact host/share/folder scope 尚無 hard-boundary 證據，`skip_dfs=True` 不得作 Product scope enforcement proof。後續 scope review 仍判定 `SMBPROTOCOL_1_17_0_SCOPE = BLOCKED`；未關閉前不得加入 Gateway dependency或用於 exact-folder profile。這不覆蓋另行核准的 Debian kernel CIFS Dedicated Whole Share Hero profile。Customer Release 仍需 SBOM、MIT notice、artifact provenance、security/advisory與真實 NAS compatibility review；產品scope與Credential／ACL邊界見`KNOWLEDGE_SOURCE_CONNECTORS.md`。 |
| rclone v1.75.0 / cloudsoda/go-smb2 | NAS / SMB HERO TRANSPORT SCOPE CANDIDATE | `REVIEWED_NOT_SELECTED` | rclone v1.75.0 為 MIT；官方 Linux amd64 zip SHA-256 `aa2804e08f48250e71009c727124b6341cd0288465804a9a09d14663cabafbaa`，內嵌 `cloudsoda/go-smb2@d8c5600d73b8`（BSD-2-Clause）。SMB backend 的 `path.Join(f.root, rootRelativePath)` 與 share-listing surface 不是獨立 exact-folder confinement；DFS、reparse、credential channel 也缺足夠 hard-boundary evidence。故 `RCLONE_1_75_0_SCOPE = FAIL`，不作 DEMO-NAS transport；其既有 Backup Transport 角色不受此判定影響。 |
| Linux kernel CIFS / cifs-utils | NAS / SMB DEDICATED WHOLE SHARE HERO TRANSPORT | `APPROVED_FOR_REVIEWED_HERO_SCOPE` | Debian 13 live probe 使用 kernel `6.12.107+deb13-cloud-amd64` 與 `cifs-utils 2:7.4-1`（GPL-3.0）。Dedicated Whole Share 在 `ip=`、`nodfs`、SMB3.1.1、seal、read-only、private mount namespace、sealed memfd credential與capability-free scanner約束下已通過限定 Hero evidence；exact-folder profile 因 server-side symlink／reparse escape 仍維持 `DEBIAN13_KERNEL_CIFS_SCOPE = FAIL`。`CVE-2026-12505`只對 exact pinned Hero fixture作窄範圍接受，不代表一般 Customer Release。完整 current authority見`KNOWLEDGE_SOURCE_CONNECTORS.md`；歷史 negative evidence見`KNOWLEDGE_SOURCE_CONNECTORS.md`。 |
| restic | DEDICATED V1 LOCAL / MOUNTED CUSTOMER BACKUP EXECUTION | `APPROVED_WITH_OBLIGATIONS` | Adopt upstream restic `0.18.1` official GHCR multi-arch image `ghcr.io/restic/restic:0.18.1@sha256:c1958a2a1c8614f5c317347c2aaddd9f426076f0521430b55509eba43d7516ee`，upstream revision `7d0aa7f2e30546fba7c8f1c0bae4d6704e3d8423`，BSD-2-Clause。只負責Customer-controlled local/mounted repository encryption、backup/check/restore；AI Box Own scope/manifest/isolation/Product verification/evidence。不使用mutable tag、不把Management endpoint當target。正式Bundle仍須帶LICENSE/NOTICE/SBOM、保存registry provenance/attestation、執行supported-architecture round-trip與security/upgrade review。 |
| Prometheus | REQUIRED OR EQUIVALENT METRICS COLLECTOR | `REVIEW_REQUIRED` | 進入正式 Bundle 時 pin exact version |
| Grafana | OPTIONAL OPERATOR TOOL | `REVIEW_REQUIRED` | 只有正式散布 / 代管時才做 exact edition / version / plugin / AGPL / trademark review |
| n8n | OUT_OF_V1_SCOPE | `REVIEW_REQUIRED` | Enterprise Knowledge v1 不依賴；未來使用前依實際 hosting / embed / SaaS use case Review |
| Open WebUI | OUT_OF_V1_SCOPE | `REVIEW_REQUIRED` | Development / Auxiliary only；正式 Bundle / Hosting 前另做 exact-version Review |

目前 NAS / SMB cross-domain scope decision 允許符合 Customer admin preconditions 的 Dedicated Whole Share，並已為
該限定 Hero profile 選用 Debian 13 kernel CIFS。`smbprotocol==1.17.0`仍受 DFS/referral blocker 約束；rclone v1.75.0 的 scope surface仍不採用；
Dedicated Whole Share profile與exact-folder profile的安全邊界不同，依`KNOWLEDGE_SOURCE_CONNECTORS.md`與實際後端驗證。

NAS／SMB transport的Security、scope與Customer Release仍須依實際發行Artifact驗證；過去fixture的局部接受不作公開版Release批准。


`REVIEW_REQUIRED` 表示正式 Customer / SaaS Release 尚缺 exact-version / artifact / distribution / hosting、License / Notice 或 SBOM 證據；不代表技術方向已被判定不可用。

Sprint 0 / Hero / PoC Development 可以使用 pinned candidate 與尚待 Customer Release Review 的一般 Dependencies；正式 Release 前，該 Release 實際 bundled / hosted Component 必須清掉 `REVIEW_REQUIRED / BLOCKED`。這不阻止本次 Specification Review 本身在邊界清楚後標記 `PASS`。

## 3. Dify Constraint

目前 Dify 1.17.0 的 Hero / PoC 驗證基線是：

```text
1 AI Box customer / tenant
→ dedicated Dify runtime / workspace
```

AI Box 正式客戶 UI 是 AI Box Web；Dify Console 只作 Runtime Administration / Development。

已確認的限制包括：

- 未取得符合條款的書面授權，不使用 Dify Source Code 經營跨客戶 Multi-tenant Environment。
- 使用 Dify Frontend 時遵守其 Logo / Copyright 要求。
- Dify Runtime ID 只作 Mapping，不作 AI Box Product SOT。
- Dify 1.17.0 Dataset Service API token 是 workspace / tenant scoped backend credential；
  Service API 的 Tenant Owner impersonation 不得被解讀為 Dataset ACL 或 AI Box Authorization。
- Dataset 建立與 metadata provisioning 優先採正式 Service API。第一個 Dataset Service API
  token 因缺少 Service API bootstrap path，才允許 exact-version Console installer boundary；
  Console owner credential / session 不得進 Product DB、Runtime Binding、Queue、Log 或一般設定。
- Runtime Binding 只保存 SecretStore `credential_ref` 與 remote dataset mapping；token plaintext
  只在 backend adapter construction 時短暫解析，不發給 AI Box user。

這個 Dedicated topology 可繼續用於 Cloud Private、On-site，以及 SaaS 的 per-tenant Runtime 驗證；它不是 Customer Release Approval。

Customer Release promotion 尚需 exact image/plugin inventory、SBOM、License / Notice、Security、ACL / Citation regression 與 upgrade/rebuild evidence；未通過時保持 `REVIEW_REQUIRED`。

SaaS Track 若要使用 Shared Dify Runtime / Workspace，必須在實作前重新做該 SaaS Topology 的 License / Hosting / Multi-tenant Review並取得必要授權；未通過前只能維持 per-tenant Dedicated Runtime，或改用通過審查的替代 Model Runtime。

## 4. Queue / Worker Decision

Sprint 0 的 AI Box Core 沒有 Queue / Worker dependency。Manual Upload 後續的 Evidence
normalization / Runtime ingest 已形成真實 async workload，Build / Adopt / Extend Recon 已選擇
`pgqueuer[psycopg]==1.3.2`，使用既有 PostgreSQL 的 dedicated `aibox_queue` schema 與 durable
tables。MIT 允許商用與散布，正式交付須包含適用 copyright / license notice。

AI Box Extend 範圍只包含中立 dispatcher/payload、同 transaction enqueue、safe handler、
bounded retry 與 Product-state fencing。PgQueuer job ID / heartbeat / attempt / log / statistics
不作 Stable ID 或 Product SOT；DocumentVersion、RuntimeMapping 與 Event 仍是正式狀態。
PgQueuer 完整 traceback retention 要求 handler 先把 provider/body/token/evidence 錯誤改寫成
bounded safe code，並配置 queue log retention。

Valkey / Celery 不進目前 AI Box dependency set。Dify internal Celery / Redis 仍只屬 Dify
subsystem，不能被 AI Box Product queue 共用。

若某 Release 選用 Shared Queue / Cache Runtime，還需做 Tenant Namespace、Queue Isolation、Capacity / Noisy-neighbor、Failure Blast Radius 與實際 License Review。

## 5. n8n Decision

Enterprise Knowledge v1 的 User Journey 不需要 Automation Runtime 才能完成：

```text
Manual Upload / Google Drive / NAS
→ Knowledge
→ Web / LINE
→ Retrieval / Citation
```

所以 n8n 不進 v1 Runtime、Sprint 0 Acceptance 或 Customer Bundle。

等 ERP / CRM / Email / Business Module 出現實際 Orchestration 需求時，再比較 n8n、其他成熟 Automation Runtime 或直接 Connector / Job Flow，並按當时 Delivery Mode 重新檢查 License / Hosting / Embed 條件。

## 6. Grafana Decision

Enterprise Knowledge v1 需要 Metrics Collection + AI Box Product Health。

Grafana 可以提供 Operator Dashboard，但不屬 Product SOT，也不屬 Sellable Acceptance Gate。若正式 Customer Bundle 要內建，或 SaaS Operator Environment 要代管，需對 exact edition / version / plugins 做相應 Distribution / Hosting Review。

## 7. Dependency Lock / SBOM Gate

目前已完成 Sprint 0 可重現依賴基線：

- Python dependency set：`gateway/constraints.txt`。
- npm dependency tree：`web/package-lock.json`，CI / Container 使用 `npm ci`。
- Gateway / Web Development base image 已使用 immutable digest。
- CI Action 與標準 PostgreSQL image 已使用 immutable commit / digest。
- Third-party Runtime Version Manifest：`deploy/runtime.env`；正式 Release Artifact 仍需把實際散布／代管的 Runtime 固定為 immutable reference 或等價可驗證 provenance。

正式 Release 仍必須補齊：

- Open Source Notices / Third-party Software 清單。
- 可重建 SBOM 或 equivalent dependency inventory。
- Release 實際 Runtime / Parser / OCR / Backup / Metrics Artifact 的 exact version / digest / provenance。
- 對 lockfile / SBOM 中實際 bundled / hosted dependency 做 License / Distribution / Hosting Review。

Sprint 0 Development 可以使用目前已提交的可重現依賴基線；Sellable / SaaS Release 不得只有鬆散 `>=` range、浮動 image tag 或未審查 dependency inventory。

## 8. 官方來源 Baseline

本次人工核對的官方來源包括：

- Dify 1.17.0 tag / commit `09a855dcef24c0edc7431c46c0cfaa494481daf5`、`LICENSE`、
  Dataset Service API、Console dataset / token bootstrap 與 Service API token validation source
- Valkey 8.1.9 `COPYING`
- Keycloak 26.7.2 `LICENSE.txt`
- pgvector 0.8.1 `LICENSE`
- Caddy 2.11.4 `LICENSE`
- HAProxy upstream `LICENSE`（GPLv2 core、LGPL headers、OpenSSL exception）
- OpenBao `2.6.1` release/artifact verification與 MPL-2.0 `LICENSE`、official 2.6.x integrated-storage Raft/storage security、
  Shamir seal/unseal、TLS cert-auth/Agent auto-auth、Raft snapshot save/restore、upgrade/downgrade warning及 security advisory/release notes
- smallstep `certificates` / step-ca upstream `LICENSE`、community feature boundary與 release/security metadata
- VictoriaMetrics upstream `LICENSE`/README（single-node、vmagent、vmalert OSS baseline）
- Prometheus Alertmanager `LICENSE` / `NOTICE`
- Ansible Receptor upstream `LICENSE.md` / security / release metadata
- RFC 9180 mode/suite/encoding/test-vector requirements；pyca/cryptography `50.0.1` official HPKE `Suite` API、
  `enc||ct` contract、changelog、`LICENSE.APACHE` / `LICENSE.BSD` 與 wheel bundled-dependency metadata
- AWS DynamoDB consistency/transactions、KMS Ed25519、S3 Object Lock、IAM Roles Anywhere、API Gateway mTLS、CloudTrail與適用 Service Terms
- Docling `LICENSE`
- RapidOCR `LICENSE`
- ONNX Runtime package license metadata / upstream `LICENSE`
- restic v0.18.1 `LICENSE`
- Prometheus v3.7.1 `LICENSE`
- LINE Messaging API Account Link / webhook signature / user-ID scope官方文件、`line/line-openapi`與
  Apache-2.0 `line/line-bot-sdk-python`（本schema slice未加入dependency）
- Google Drive API v3 quickstart／download／files／changes／OAuth scope／Picker 官方文件，以及
  `google-api-python-client==2.199.0` PyPI artifact、Apache-2.0 license、maintenance mode 與 upstream Security Policy；
  `google-auth==2.57.1` PyPI artifact／changelog／Apache-2.0 license、active `googleapis/google-cloud-python` monorepo
  與 Security Policy
- `smbprotocol==1.17.0` PyPI artifact／MIT license／2026-07-07 release、high-level `smbclient` v1.17.0 source、
  GitHub Security page、open DFS issue `smbprotocol#326`，以及 `pyspnego==0.12.2` PyPI artifact／MIT metadata
- rclone v1.75.0 official artifacts／checksums／MIT license／Security Policy、exact SMB backend source與內嵌
  `cloudsoda/go-smb2@d8c5600d73b8` BSD-2-Clause source
- Debian 13 `cifs-utils 2:7.4-1`、kernel CIFS module、Samba fixture與官方 `mount.cifs(8)`／mount namespace文件；
  live negative probe 證明 selected subfolder 的 server-side symlink escape
- Python installed-distribution metadata與隨包 license files：HTTPcore `1.0.9`（BSD-3-Clause）、
  h11 `0.16.0`（MIT）、AnyIO `4.14.2`（MIT）、certifi `2026.7.22`（MPL-2.0）

若 Runtime Pin、Dependency Lock、Repository Source、Delivery Mode 或 Hosting / Multi-tenant Use Case 改變，不能沿用歷史判斷，必須重新對照實際 Artifact 與使用方式。

LINE outbound SDK沿既有pin `line-bot-sdk v3.25.0`（Apache-2.0）；webhook raw-body驗簽與嚴格解析採既有stdlib adapter邊界，SDK或parser本身不成為Product Identity／ACL權威。實際發行仍需exact Artifact／Notices與Provider行為驗證。
