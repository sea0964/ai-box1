# Cloud Private Development Stack

此目錄是 Sprint 0 的可執行 Development Stack，**不是 Production Compose**。目前基準與 `docs/ENTERPRISE_KNOWLEDGE_V1_TECHNICAL_BOM.md`、`docs/DEVELOPMENT_SPRINT_PLAN.md` 一致。

目前正式 `deployment_mode` 有兩種：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

這套 Development Stack 採 Cloud Private-shaped Dedicated Runtime；SaaS、Billing 與 Multi-tenant SaaS 保留為 Future／Reserved，不是目前可設定或 Bootstrap 的模式。

必要 Runtime：

```text
Caddy
AI Box React Web
AI Box FastAPI
PostgreSQL
Keycloak
Dedicated Dify
```

`n8n` 不屬 Enterprise Knowledge v1 必要 Runtime；Grafana 亦不是 Sprint 0 / Sellable Gate 必要依賴。

## 1. 準備

在 repository root：

```bash
cp .env.example .env
```

至少替換：

```text
POSTGRES_PASSWORD
BOOTSTRAP_TOKEN
SECRETSTORE_MASTER_KEY
KC_BOOTSTRAP_ADMIN_PASSWORD
```

Development `SECRETSTORE_MASTER_KEY` 必須是 32-byte base64url Key，可用：

```bash
python -c 'import secrets; print(secrets.token_urlsafe(32))'
```

`.env` 不得提交 Git。Development `.env` 只作本機 Secret Injection；正式客戶 Deployment 的 Master / KEK 必須走核准的 `MasterKeyProvider` 路徑，不以「備份 `.env`」當 Recovery 設計。

若本機 Development Master Key 從 `v1` 輪替到 `v2`，仍需解密的舊版本可暫時放在：

```text
SECRETSTORE_PREVIOUS_KEYS_JSON
```

直到既有 Secret 已受控重加密或依 Recovery Policy 可安全淘汰舊 Key。Production 使用正式 Key Provider / KMS 流程，不把 JSON Keyring 當正式金鑰管理方案。

第三方 Runtime Version Pin 由 `deploy/runtime.env` 管理，Secret 與 Version Manifest 分離。Web 的完整 npm 依賴樹由 `web/package-lock.json` 固定；Gateway 的 Python 解析結果由 `gateway/constraints.txt` 固定。正常 CI / Development 安裝應使用這兩份已提交的鎖定資料，不以每次重新解析最新傳遞依賴取代。

## 2. 啟動與停止

完整 Development Stack 使用唯一入口：

```bash
bash scripts/dev-stack.sh up
```

停止：

```bash
bash scripts/dev-stack.sh down
```

狀態：

```bash
bash scripts/dev-stack.sh status
```

`dev-stack.sh` 先以 pinned commit 準備 Dedicated Dify Runtime，再啟動 AI Box Compose。若本機 Dify 目錄與 `deploy/runtime.env` 的 commit 不一致，必須先：

```bash
bash scripts/dify-dev.sh reset
```

不得默默使用舊 Runtime。

AI Box 目前固定使用 Compose project `aibox-dify`，因為 Application Compose 會加入 `aibox-dify_default` Network。若偵測到舊版以通用 project 名 `docker` 建立的 AI Box Dify 容器或 Volume，腳本會 **fail closed**：不會自動停止、不會刪除，也不會靜默切到新的空 Volume Namespace。

若 legacy Dify 資料需要保留，先自行匯出／遷移；若確認只是可丟棄的 Development State，依腳本錯誤訊息進入目前 `.runtime/dify-*/docker` 目錄，明確執行：

```bash
docker compose -p docker down -v --remove-orphans
```

再重新執行 `bash scripts/dify-dev.sh up` 或 `reset`。不要把這個清理動作用在正式客戶資料。

預設入口：

```text
AI Box Web     http://127.0.0.1:8080
Keycloak       http://127.0.0.1:8081
Keycloak Admin http://127.0.0.1:8081/admin/
Dify           http://127.0.0.1:8082
```

Development 對外發布 Port 綁定 `127.0.0.1`。Dify 與 AI Box API 透過本機 Docker Network 通訊，不需要為容器互通把 Dify 8082 暴露到 LAN。

Dify Frontend 只作 Development / Runtime Administration，不是 AI Box 正式客戶 UI。

## 3. Health / Version

```bash
curl http://127.0.0.1:8080/api/v1/health
curl http://127.0.0.1:8080/api/v1/runtime/health
curl http://127.0.0.1:8080/api/v1/version
```

`/api/v1/version` 會回傳目前 Runtime 實際設定的 `deployment_mode`。Dedicated Bootstrap 必須使用這個值，不由 Browser 任意改成另一種模式。

Core Health 至少檢查：

```text
database
keycloak
```

Dify 使用獨立 Runtime Health，不因外部 Runtime 故障就把 FastAPI Process Alive 誤報成 Runtime 正常。Web 若無法取得新的 Health / Version，會清除上一次顯示的舊狀態，避免把 stale `HEALTHY` 當成目前結果。

## 4. Development Keycloak User

進入：

```text
http://127.0.0.1:8081/admin/
```

使用 `.env` 的 Development Admin Credential，切換 `aibox` Realm，建立只供本機測試的 User，設定該 User 的測試密碼後，再從 AI Box Web 走正常 OIDC Login：

```text
http://127.0.0.1:8080
→ 公司帳號登入
→ Keycloak
→ Authorization Code + PKCE S256
→ AI Box Web
```

`ai-box-web` 是 Public Client；Direct Access Grant、Implicit Flow、Service Account 均停用。Development 也不得為了方便重新開啟 Resource Owner Password / Direct Grant。

一般第一次初始化不需要操作 Browser。部署腳本透過 Keycloak 官方 Admin REST 建立或解析首位管理員，再由一次性容器內程序建立 AI Box Identity Link、Membership 與 `TENANT_ADMIN`。Web 只負責正常 Authorization Code + PKCE 登入。

Keycloak Authentication 成功本身不授予 Tenant Permission：

```text
Keycloak iss + sub
→ AI Box Identity Link
→ user_id
→ Tenant Membership
→ Role / Department / ACL
```

Development Realm 的安全基準有版本化 Keycloak Data Volume。若安全敏感 Realm Baseline 變更，Compose 會切換新的 Development Volume Generation，使 `--import-realm` 真正重新導入；舊 Volume 不會自動掛回來。

## 5. 第一次 Dedicated Deployment 初始化

標準部署先提供此部署的兩個非秘密網址（不得包含路徑、query、萬用字元或尾端斜線），再產生 root-only `.env.preprod`：

```bash
AI_BOX_PUBLIC_ORIGIN=https://box.example.com \
AI_BOX_KEYCLOAK_PUBLIC_ORIGIN=https://login.example.com \
AI_BOX_INITIAL_ADMIN_EMAIL=admin@example.com \
bash scripts/cloud-private-preprod.sh init-env
```

這兩個網址必須是實際可用的 Product 與 Keycloak 入口；初始管理員 email 也須在 `init-env` 前明確提供，避免 Keycloak 首登要求臨時補 Profile。DNS、TLS 與反向代理應指向本次部署，只使用部署者指定的端點。明確的本機測試可使用 `http://localhost:8080` 與 `http://localhost:8081`。`up` 在建立初始管理員後會同步精確的瀏覽器回呼與 origin，保留 localhost allowlist、PKCE 及既有 LINE 公開入口的獨立強化流程。

只有此次部署要啟用 Google Drive 時，才在執行 `init-env` 的環境中同時提供 `GOOGLE_OAUTH_CLIENT_ID` 與 `GOOGLE_OAUTH_CLIENT_SECRET`；兩者可同時省略，不可只提供其一或填入假值。未配置時 Google Drive OAuth 保持未啟用，不阻止安裝其他能力。

`init-env` 會產生初始管理員設定與隨機密碼：

```text
AI_BOX_INITIAL_ADMIN_TENANT_NAME
AI_BOX_INITIAL_ADMIN_USERNAME
AI_BOX_INITIAL_ADMIN_DISPLAY_NAME
AI_BOX_INITIAL_ADMIN_EMAIL
AI_BOX_INITIAL_ADMIN_PASSWORD
```

当前 Dedicated Bootstrap 只接受：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

`SAAS` 是 Future／Reserved 值；目前 Endpoint、Settings、API 與資料庫 head 都會拒絕它。未來若啟動 SaaS Delivery Track，必須先通過新的正式規格、migration 與安全 Review。

正常流程是一個 operator 動作：

```text
sudo bash scripts/cloud-private-preprod.sh up
```

`up` 等待 API 健康後，自動完成 Keycloak User 與 AI Box Product Identity 綁定。相同設定重跑為 no-op；空白部署與目前唯一受支援的 restore-only Development 狀態可收斂，其他非空、重複或歧義狀態一律拒絕。密碼只保存在 root-only candidate env，不傳給 Web 或常駐 Gateway Runtime。

若服務已啟動而只需重跑這一步：

```bash
sudo bash scripts/cloud-private-preprod.sh bootstrap-initial-admin
```

部署完成前登入只顯示「部署初始化尚未完成」；不需要在瀏覽器輸入部署密鑰，也不接受 Bootstrap Token、Invitation ID 或 Claim Token。完成後以 `.env.preprod` 的初始管理員帳號正常登入即可。

舊的 `POST /api/v1/bootstrap/tenant` 暫時保留 API 相容性，但不是標準部署流程，也不得作正常 Admin Authentication。

成功後建立：

```text
Tenant
Deployment
Primary Instance
AI Box User
Tenant Membership
TENANT_ADMIN Role
Membership Role Mapping
Keycloak Identity Link
tenant.bootstrap.succeeded Event
```

同一個精確的 installer-owned initial admin 綁定可安全重跑；任何不符合上述兩種允許狀態的修復仍須停止並明確處理。

### First Interactive Tenant Admin Enrollment

一次性 invite + 本人 Keycloak claim 保留作既有相容流程，不是新部署建立首位管理員的標準步驟，也不由 `up` 使用。
它不得取代一般 User／Membership 管理功能，或被用來修復任意歷史狀態。

在新 implementation exact SHA 完成 C2C review、同 SHA CI、部署及 fresh recovery point 後，operator 以 root-only
輸入準備邀請：

```bash
export AI_BOX_ENROLLMENT_TENANT_ID=<exact-tenant-uuid>
export AI_BOX_ENROLLMENT_DEPLOYMENT_ID=<exact-deployment-uuid>
export AI_BOX_ENROLLMENT_KEYCLOAK_SUBJECT=<target-human-keycloak-sub>
export AI_BOX_ENROLLMENT_ADMIN_DISPLAY_NAME='<display-name>'
export AI_BOX_ENROLLMENT_RECOVERY_RECEIPT_SHA256=<fresh-recovery-receipt-sha256>
export AI_BOX_ENROLLMENT_CLAIM_ENVELOPE_OUTPUT=/root/aibox-recovery/tenant-admin-claim.json
export AI_BOX_DEMO_SOURCE_COMMIT_SHA=<deployed-40-char-sha>
sudo --preserve-env bash scripts/cloud-private-preprod.sh \
  prepare-interactive-tenant-admin-invitation
```

工具只在 root-only `0600` envelope 保存 `invitation_id` 與 `claim_token`，stdout 不輸出 token。目標本人使用既有
Web Keycloak Authorization Code + PKCE 登入；看到未連結身分卡片後輸入 envelope 兩個值。Web 以本人 Bearer 呼叫
`POST /api/v1/identity/tenant-admin-enrollment/claim`，送出前從 React state 清除 Claim Token。成功後 envelope 立即由
operator 刪除；若網路結果不確定，先以同一 Web Session 重讀 `/api/v1/me`，不得重建邀請或假設 claim 未完成。

邀請只允許第一位互動管理員使用；所有歷史狀態的 `interactive_tenant_admin` IdentityLink 都會永久封閉此路徑，且
`TENANT_ADMIN` 必須仍只有 restore-test membership 一筆既有 mapping。未逾期的 active invitation、malformed payload
或同 Tenant 多筆 active invitation 一律 fail closed。只有 exact Tenant／Deployment／Purpose 且確實逾期的
expired invitation，才會在下一次 prepare 的同一交易內寫入去敏 Audit、`ACTIVE → RETIRED`，並建立一份新的
15 分鐘邀請；envelope 寫出或複製失敗不得宣告成功，待既有邀請逾期後才依同一條安全 reconciliation 重試。

## 6. Dedicated Backup / Actual Restore Test Operator Path

第一版使用已pin的PostgreSQL native tools與restic，目的地只接受本機或客戶已掛載filesystem；不經Management
Platform，也不需要AI Box public domain或inbound Internet。

先建立獨立restic password file（root-owned 0600）與全新空target，再初始化：

```bash
export RESTIC_PASSWORD_FILE=/root/aibox-recovery/restic-password
sudo --preserve-env bash scripts/cloud-private-backup.sh init-target /mnt/customer-backup/aibox-1
```

只有要跑隔離Restore Test演練時才建立Known Test Secret與分離probe file；普通及自動backup不需要此probe：

```bash
sudo --preserve-env bash scripts/cloud-private-backup.sh prepare-sentinel \
  <tenant-uuid> /root/aibox-recovery/restore-sentinel.json
```

執行backup前由operator提供當前Product identity；這些值不得從Browser request覆寫：

```bash
export AI_BOX_TENANT_ID=<tenant-uuid>
export AI_BOX_DEPLOYMENT_ID=<deployment-uuid>
export AI_BOX_DEPLOYMENT_MODE=CUSTOMER_OWNED_CLOUD_PRIVATE # 或 ON_SITE
export AI_BOX_SOURCE_COMMIT_SHA=<40-or-64-lowercase-hex>
sudo --preserve-env bash scripts/cloud-private-backup.sh backup /mnt/customer-backup/aibox-1
```

Actual Restore Test另需兩個與ordinary backup及來源runtime `.env.preprod`分離保存的root-owned 0400/0600檔案。
Secret recovery keyring必須是closed canonical JSON，且只能包含manifest列出的required key versions：

```json
{"current_key_version":"v1","keys":{"v1":"<base64url-encoded-32-byte-key>"}}
```

OIDC probe credential file：

```json
{"client_id":"ai-box-restore-test","client_secret":"<not-in-git>","realm":"aibox"}
```

它必須是獨立confidential service client，具`ai-box-web` audience mapper，且其service-account subject已建立受控
AI Box IdentityLink、Membership及只供restore drill的權限；不得開啟`ai-box-web` Direct Access Grant。執行：

```bash
export AI_BOX_RESTORE_OIDC_CREDENTIAL_FILE=/root/aibox-recovery/restore-oidc.json
export AI_BOX_SECRET_RECOVERY_KEYRING_FILE=/root/aibox-recovery/secret-recovery-keyring.json
export AI_BOX_RESTORE_GATEWAY_IMAGE=<tested-ai-box-gateway-image-id-or-tag>
export AI_BOX_RESTORE_SENTINEL_PROBE_FILE=/root/aibox-recovery/restore-sentinel.json
sudo --preserve-env bash scripts/cloud-private-backup.sh restore-test \
  /mnt/customer-backup/aibox-1 <backup-run-uuid>
```

成功只在deployment-local `/var/lib/aibox/recovery-results/<restore-test-uuid>/result.json`產生closed PASS result；
Tenant Admin再從已登入Gateway呼叫fixed `commit-evidence` endpoint。任何key、password、Customer content、path或
exception text都不進Evidence/Event。

Restore runner不讀取來源`.env.preprod`、`SECRETSTORE_MASTER_KEY`或previous keyring；restic restore也不透過
Product Compose解析來源runtime environment。即使來源runtime secret injection已遺失，只要獨立recovery keyring、
Customer backup與tested Gateway image仍在，restore drill仍可執行。Keyring缺少版本、包含額外版本、格式錯誤、
key錯誤或不安全檔案metadata皆fail closed。

Operator runner會短暫停止authoritative writers與Keycloak以取得cold consistency；目前不宣稱zero-downtime。
系統必要功能為自動備份＋手動還原及其正確性；主機外副本、隔離還原、每月演練等僅交付建議，不作系統／Health／Release前提。這個restore-test會清除隔離資源，不是將服務恢復為可用狀態的客戶手動還原入口。技術測試PASS不代表客戶驗收；後者依原追蹤表的實際條件記錄，不新增強制drill門檻。

開發／Release Candidate可用一次性synthetic完整演練驗證相同operator path：

```bash
bash scripts/verify-backup-restore-combined.sh
```

該腳本只在確認固定test Compose project沒有既有container / volume後才啟動，使用synthetic Tenant、Original與
ephemeral credential，並在結束後刪除該次synthetic container / volume。成功必須同時看到
`SOURCE_RUNTIME_ENV_UNAVAILABLE=PASS`、`INDEPENDENT_RECOVERY_KEYRING=PASS`與
`AI_BOX_COMBINED_RESTORE:PASS`。這不是客戶現場Backup Acceptance。

### 6.0 自動備份最小入口（214／215，本機候選）

沿用systemd timer呼叫同一authoritative backup，不另建備份引擎或Product排程平台。設定持久保存在部署本機root-owned `0600` regular、非symlink canonical JSON；不提交Git。例子只含安全代號／檔案參照，實際Tenant／Deployment／Target須與既有 `/etc/ai-box/backup-expected-scope.json`及target marker相等，不能照抄sample ID：

```json
{"compose_overlays":["/opt/aibox/deploy/cloud-private/compose.line-public.yaml"],"compose_project_name":"aibox-customer-preprod","deployment_id":"22222222-2222-4222-8222-222222222222","deployment_mode":"CUSTOMER_OWNED_CLOUD_PRIVATE","enabled":true,"env_file":"/etc/ai-box/deployment.env","format":"AI_BOX_BACKUP_SCHEDULE","interval_seconds":86400,"password_file":"/root/aibox-recovery/restic-password","source_commit_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","source_root":"/opt/aibox","state_root":"/var/lib/aibox/preprod-state","target":"/mnt/customer-backup/aibox-1","target_id":"33333333-3333-4333-8333-333333333333","tenant_id":"11111111-1111-4111-8111-111111111111","version":1}
```

檔案以排序keys／無額外空白或尾端換行的canonical JSON保存；env與password另沿既有root-owned0400/0600私有檔。source_root必須是正在執行此script的canonical部署目錄。overlay是精確檔案陣列，不能用COMPOSE_FILE、任意shell command或自訂Environment。沒有額外overlay時可省略。SHA是來源metadata，不取代映像／部署版本讀回。

```bash
sudo /usr/bin/python3 /opt/aibox/scripts/cloud_private_backup_schedule.py render --config /etc/ai-box/backup-schedule.json
sudo /usr/bin/python3 /opt/aibox/scripts/cloud_private_backup_schedule.py install --config /etc/ai-box/backup-schedule.json
systemctl list-timers aibox-authoritative-backup.timer
journalctl -u aibox-authoritative-backup.service
sudo /usr/bin/python3 /opt/aibox/scripts/cloud_private_backup_schedule.py disable
```

`interval_seconds`預設86400秒，可調正整數；`enabled`預設true，可設false。更改設定後重跑install更新timer。此排程為**完成後間隔＋開機5分鐘觸發**，不是每天固定時刻；`Persistent=false`，不承諾補跑關機期間每個週期。安裝／啟用可能立即觸發已到期的boot timer，應在核對target／scope／exact部署後執行。

run先驗私有設定／scope／marker，進既有fcntl lock後再驗digest與執行context，才允許publisher／停止writers／backup。backup與restore仍互斥；TERM/INT通知持鎖程序，等待child cleanup完成才釋鎖。install只動兩個aibox-authoritative-backup unit：active backup時拒絕更新，失敗恢復舊unit bytes及timer啟用／執行狀態；rollback本身失敗會明確非零回報。首次安裝失敗移除本次半安裝unit，不碰其他服務。disable只停／禁用timer，不kill正在收尾的backup，不刪config或snapshot；要持久停用再把config.enabled設false。

215補正：scheduled路徑取得既有backup lock後，在publisher前核對固定 `aibox-nas-smb-sync-drain.timer` 原狀；原active先暫停，原inactive不stop/start。兩種情況都有900秒pause／idle等待窗口，只有固定service的 `LoadState=loaded`、`ActiveState=inactive`、`Job=`空值才視為idle；active／activating／deactivating／reloading或非空Job不能當完成。每個systemctl由既有GNU coreutils `timeout`包住，最長30秒或剩餘窗口，TERM後5秒仍未退出即KILL；停止／查詢不會因service的infinity設定無限等待，總窗口可能另含這5秒收尾。cleanup的timer恢復另有30秒＋5秒上限。缺timeout工具在pause前明確拒絕。等待後再次核對設定digest、scope、target及來源環境，才發布Run。未知／缺漏／重複狀態、query或stop失敗、timeout均不進publisher/core。這個固定NAS部署入口要求兩unit已存在；未安裝或狀態未知會明確失敗，不以布林is-active或Job=0猜測。

EXIT／INT／TERM復原在pause前已安裝：先恢復已停止的Compose writers，再恢復原active的NAS timer，絕不enable/disable NAS timer。主失敗exit保留；備份已凍結SUCCEEDED但timer復原失敗時，Product事實仍為SUCCEEDED，operator非零且不輸出PASS。直接手動backup的現有操作契約不變。協調只涵蓋**timer-originated NAS drain**；外部操作者直接 `systemctl start aibox-nas-smb-sync-drain.service` 目前不取backup common lock，仍可能競態，屬明確限制，不宣稱所有NAS入口已互斥，也不引入任意writer hook或通用平台。

214／215驗證層次只為本機contract／真bash程序及systemctl／Compose／publisher外部stand-in，不是VPS systemd、真restic、自動24h自然到期驗收。批准的7日／4週／3月可調retention尚未接執行；本入口不接受retention keys、不執行forget/prune。可用服務的手動還原入口另列未完成，不以restore-test冒稱PASS。

### 6.1 既有部署的隔離 Restore Test 準備

`scripts/cloud-private-restore-test-setup.sh` 只用於可拋棄測試環境中、已由同一安裝流程寫入
`AI_BOX_INITIAL_ADMIN_TENANT_ID`／`AI_BOX_INITIAL_ADMIN_DEPLOYMENT_ID` 的
`existing non-empty Dedicated Deployment`。兩個 ID 必須在 root-only candidate env 各出現一次且為 canonical UUID；
Product DB 仍須驗證 Tenant ACTIVE、Deployment 屬於該 Tenant 且為 DEVELOPMENT 的
`CUSTOMER_OWNED_CLOUD_PRIVATE`。它不建立新 Deployment／Instance、不複製客戶資料，也不執行
Restore Test；只對帳專用 Keycloak service account、AI Box Identity／Membership／TENANT_ADMIN mapping，並把
測試需要的 OIDC credential 與 SecretStore v1 recovery keyring 寫入新的 root-owned 私有目錄。若精確的前次
setup 在 Product identity 交易前中止，腳本也可用 fail-closed 的 `RESUME_EXISTING` 路徑驗證並沿用既有材料；
不會重生 client secret 或覆寫 recovery file。

執行時必須由 root 提供 canonical 絕對路徑。第一次執行可明確要求 `FRESH`：

```bash
AI_BOX_PREPROD_ENV_FILE=/var/lib/aibox-customer-preprod/candidate.env \
AI_BOX_PREPROD_STATE_ROOT=/var/lib/aibox-customer-preprod \
AI_BOX_RESTORE_SETUP_RECOVERY_ROOT=/root/aibox-recovery/restore-drill-a496634-v1 \
AI_BOX_RESTORE_SETUP_EXPECT_STATE=FRESH \
bash scripts/cloud-private-restore-test-setup.sh
```

來源 candidate env 必須是 root-owned `0400`／`0600` regular file。`FRESH` 要求 recovery root 尚不存在；
`RESUME_EXISTING` 則要求 root-owned `0700` non-symlink directory，且裡面只能有下列兩個 root-owned
`0400`／`0600` regular non-symlink file：

```text
restore-oidc.json                 mode 0600
secret-recovery-keyring.json     mode 0600
```

續跑可明確要求：

```bash
AI_BOX_PREPROD_ENV_FILE=/var/lib/aibox-customer-preprod/candidate.env \
AI_BOX_PREPROD_STATE_ROOT=/var/lib/aibox-customer-preprod \
AI_BOX_RESTORE_SETUP_RECOVERY_ROOT=/root/aibox-recovery/restore-drill-a496634-v1 \
AI_BOX_RESTORE_SETUP_EXPECT_STATE=RESUME_EXISTING \
bash scripts/cloud-private-restore-test-setup.sh
```

續跑會核對 keyring 與 candidate `SECRETSTORE_MASTER_KEY` 完全一致、OIDC JSON 是 canonical exact schema、
既有 Keycloak confidential service-account client 與唯一 audience mapper 符合契約，並以既有 credential 完成
`client_credentials`。續跑期間不呼叫 client／mapper 建立 API、不讀取 Keycloak client-secret endpoint，且前後
兩個 recovery file 必須 byte-identical。缺檔、多檔、symlink、錯誤 owner／mode、錯誤 expected state 或任何
credential／Keycloak drift 都以 `INVALID_PARTIAL_STATE` 或具體 fail-closed marker 中止。

對已授權的精確 Tenant／Deployment，若尚無任何 `TENANT_ADMIN` role、restore-purpose identity 及相同 provider
subject，setup 可在同一 Product DB transaction 內建立唯一 ACTIVE role 與專用
User／Membership／MembershipRole／IdentityLink；若已有唯一 ACTIVE role 則沿用。既有 identity 缺 role、inactive
role、identity／subject conflict 或非精確 deployment 一律中止，不會補建 replacement role，也不授權既有一般
membership。此例外不提供通用 Role 管理 API，亦不建立 Instance。

這個 keyring 是 `CUSTOMER_ONLY` synthetic custody，只供這次隔離演練，不是 Production KMS／KEK 實作。腳本不會
顯示 secret；成功只輸出 `AI_BOX_RESTORE_TEST_SETUP:PASS:FRESH` 或
`AI_BOX_RESTORE_TEST_SETUP:PASS:RESUME_EXISTING`。setup 成功後仍維持：

```text
BACKUP_ACCEPTANCE = DEFERRED
RUNTIME_REBUILD_STATUS = REQUIRED_NOT_EXECUTED
PRODUCTION_SECRET_PREFLIGHT = NOT_EXECUTED
```

## 7. Stable Identity

Container / Runtime 重啟不得重建：

```text
tenant_id
deployment_id
instance_id
user_id
membership_id
```

`deployment_mode` 是正式欄位名稱；不得建立 `deployment_type` 別名。

## 8. Tenant Isolation

Tenant-owned Relation 需要 Database-level Constraint。Migration 必須拒絕 Cross-tenant Department / Role / Knowledge Base / Source / Document / Creator / Event Resource 關聯，不能只依 Application Query Filter。

Audit Event 若帶 `deployment_id` 或 `instance_id`，也必須帶對應 `tenant_id`。

Alembic 的 `target_metadata` 必須包含 AI Box Domain Model 與 SecretStore Schema；CI 會執行 `alembic check`，ORM Metadata 與實際 Migration Head 有漂移時直接失敗。

## 9. Development State Reset

只有確定不需要本機測試資料時才可：

```bash
bash scripts/dev-stack.sh down
docker compose \
  --env-file .env \
  --env-file deploy/runtime.env \
  -f deploy/cloud-private/compose.dev.yaml down -v
bash scripts/dify-dev.sh reset
```

這會刪除目前 AI Box Compose Generation 的 Development PostgreSQL、Keycloak、Caddy 與受管理的 `aibox-dify` Runtime State。Dify reset 不會代替你刪除偵測到的 legacy `docker` project state；過去已淘汰的 Keycloak Volume Generation 也可能仍留在 Docker 中，應只在確認不再需要其本機測試資料後人工清理。

不得把這個流程用在正式客戶環境。

## 10. Test

Backend 快速測試：

```bash
python -m pip install --constraint gateway/constraints.txt -e './gateway[dev]'
cd gateway
pytest
```

未設定 `RUN_DATABASE_INTEGRATION=1` 時，PostgreSQL-specific Integration Tests 會明確 Skip；這條命令只適合快速檢查非資料庫測試。

CI 的 `backend-and-database` Job 會啟動標準 PostgreSQL，執行完整 Alembic Upgrade / Downgrade / Upgrade Round-trip，並在 Migration 後執行 `alembic check` 驗證 ORM Metadata 與 Schema 一致；再以 `RUN_DATABASE_INTEGRATION=1` 執行完整測試，涵蓋 Bootstrap、Deployment Mode、Identity Access、Cross-tenant FK / Event Reference、Local Encrypted SecretStore、Key Rotation Recovery 與加密資料 Corruption Fail-closed。

Web：

```bash
cd web
npm ci --no-audit --no-fund
npm run build
npm run test:e2e
```

Database Integration / Migration Test 必須使用真實標準 PostgreSQL；SQLite 不足以驗證 PostgreSQL FK / Constraint 行為。

Playwright 依 `docs/DEVELOPMENT_SPRINT_PLAN.md` 驗證 Web App Shell / Login Entry、首次部署不提供 Browser Secret 輸入、Health Refresh 不保留 stale 綠燈，以及已初始化 Deployment 的未連結 User 不會取得 Bootstrap 入口。

## 11. Sprint 0 完成條件

本 README 描述啟動與驗證方式，**不自行宣告 Sprint 0 完成**。只有 `docs/DEVELOPMENT_SPRINT_PLAN.md` 的 Acceptance 全部通過，且 `docs/SPECIFICATION_REVIEW_STATUS.md` 允許 Coding，才可標記 Sprint 0 = PASS。
