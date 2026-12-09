# Cloud Private / On-site 操作邊界

本文件是可攜式操作指引，適用 `CUSTOMER_OWNED_CLOUD_PRIVATE` 與 `ON_SITE`。這個公開候選尚未完成正式客戶安裝、無 Manager 運作或實際還原驗收；不要把開發 Stack 當成 Production Compose。

## 1. 開發環境

從乾淨的候選目錄開始，依 [開發環境文件](../deploy/cloud-private/README.md) 準備 `.env`、第三方 Runtime 與憑證。

```bash
test -f .env || cp .env.example .env
chmod 600 .env
bash scripts/dev-stack.sh up
bash scripts/dev-stack.sh status
```

`POSTGRES_PASSWORD`、`BOOTSTRAP_TOKEN`、`SECRETSTORE_MASTER_KEY`、`KC_BOOTSTRAP_ADMIN_PASSWORD`、`DIFY_SMOKE_ADMIN_PASSWORD` 必須由部署者自行產生；不使用範本提示值，不將 `.env` 或Provider credential提交至Git。

Web預設入口為 `http://127.0.0.1:8080`。真正的公開服務需要自己的HTTPS／OIDC／Provider redirect allowlist設計；以部署者控制的網域與資源設定，文件不內建任何正式主機位址或帳號。

## 2. 正式環境前置

- 核實精確Source／Artifact識別、dependency lock、Runtime Manifest及適用第三方授權。
- 明確指定Customer Data Plane的state root、Compose project與備份target，不借用既有其他環境的Namespace。
- Customer資料、Product DB、Identity Security State、Original Files與Secret Recovery／Rebind路徑由客戶控制的目標保護；不送往私有Management作Customer Backup Payload。
- 管理面（SSH、DB、Runtime Console等）限制在核准管理網路；Customer Web/API使用HTTPS。
- 先完成Recovery Point與隔離Restore Test，再授權更新、Migration或cutover；Container Running／HTTP200不能作完整通過證明。

## 3. Backup / Restore與Runtime狀態

正式備份／還原操作依[BACKUP_RECOVERY_POLICY.md](BACKUP_RECOVERY_POLICY.md)，部署工具為`scripts/cloud-private-backup.sh`、`scripts/backup_restore_operator.py`與`scripts/cloud-private-preprod.sh`。先確認選定環境與每個命令的前置條件；它們會寫入資料、建立容器或執行Migration，不是唯讀檢查。

已存在Dify或其他Runtime state時不得自動合併Volume、重建Realm或用空目錄覆蓋。任何state root遷移都須凍結來源寫入、保存原件、做完整checksum/custody核對，在Product API／worker停止時以隔離副本驗證Tenant／Dataset／Mapping與service credential一致性；失敗保留來源與失敗副本，不自動重播初始化、bootstrap或rebuild。

Runtime segment、chunk、embedding和vector為Derived State。缺少READY mapping不能只靠Container／Parser成功補成READY；Product State、Evidence與權限必須重新核對。Credential presence不是Runtime Root或資料版本的權威證據。

## 4. Update、回復與驗收

更新流程是前置核對、可恢復備份、明確變更、必要Migration、權限／失敗回歸、觀察及穩定或回復。回復不能默默降低Schema、丟失新Product事實或覆蓋不可重建資料；重大Runtime／Vector／Security邊界變更依[UPDATE_POLICY.md](UPDATE_POLICY.md)與[DEPLOYMENT_MIGRATION_POLICY.md](DEPLOYMENT_MIGRATION_POLICY.md)審查。

隔離Restore Test至少驗Product DB／Identity／Original Files與Secret可用性，並以有權／無權查詢、Citation及必要來源行為驗證結果。外部Provider、真人Web／LINE與真實資料流程只有在明確授權目標完成後才另列通過；不自動傳送測試訊息或重跑已完成副作用。

每次驗證留下版本、環境代號、命令、結果、限制與回復入口。秘密與客戶原文不進一般receipt。對外分享前重新檢查去敏；本候選未包含任何現場部署紀錄或客戶資料。

## 5. 既有專用安全控制

### NAS background drain

PgQueuer drain 會持續處理到 queue empty。處理中工作與殘留排程需先核對，不能以短暫沒有新輸出當作完成，也不是Timer每次只drain一筆。專用drain使用`batch-size=1`／`max-concurrent-tasks=2`，對應systemd timer維持`Persistent=false`，避免主機重新啟動後補跑舊排程而重播副作用。

### Public ingress request body

已知 Content-Length 超限會由 edge 在開啟 API upstream 前回 413。unknown-length／chunked body仍採bounded streaming，最多只向 upstream 傳遞設定上限內的 partial body；upstream可能已收到部分內容，不能宣稱它等同完整upstream前拒絕。HTTPS、Origin／Redirect Allowlist與Provider signature仍各自驗證。

### Automatic Initial Tenant Admin

Automatic Initial Tenant Admin應先於首次Manual Upload驗證完成，不把deployment secret送入browser。首次初始化由受控operator／bootstrap authority執行；同一已完成環境的二次bootstrap須no-op，不以manual SQL、restore-test service account或其他維運身分代替正式產品Tenant Admin。後續操作仍依當前有效Identity／Membership／Role驗證。

## 6. Google Drive OAuth設定

Google Cloud OAuth application的`GOOGLE_OAUTH_CLIENT_ID`與`GOOGLE_OAUTH_CLIENT_SECRET`由部署者提供，只存於root-only部署配置；不放前端、URL、CLI argv或一般Log。設定canonical public origin後，Google Console的redirect URI必須精確對應該origin加上：

```text
/api/v1/integrations/google-drive/oauth/callback
```

callback的scheme／host／port／path必須與allowlist完全一致，不使用wildcard或臨時任意redirect。OAuth state、staged credential與finalize仍依[SECURITY.md](SECURITY.md)的one-time、browser binding及目前Tenant Admin權限驗證；Google callback不能自行create Source或改scope。

## 7. 既有部署環境設定相容（Legacy candidate env transition）

既有candidate environment升級時，需先保存原配置與可用Recovery Point，避免用新範本覆寫既有secret、state root或source identity。首次Tenant Admin的非敏感描述與operator-only初始化憑證由部署者明確提供：

```text
AI_BOX_INITIAL_ADMIN_TENANT_NAME
AI_BOX_INITIAL_ADMIN_USERNAME
AI_BOX_INITIAL_ADMIN_DISPLAY_NAME
AI_BOX_INITIAL_ADMIN_EMAIL
AI_BOX_INITIAL_ADMIN_PASSWORD
```

不要把缺值自動補成合成管理員，也不要在每次啟動重新建立Identity。初始化已完成時仍需保持二次no-op；既有User／Membership狀態由Product與Identity Provider權威決定。配置檔只允許owner讀寫：

```bash
chmod 600 .env
# 若使用已明確選定的preproduction設定檔：
chmod 600 .env.preprod
```

上述命令不建立或修改secret值；檔案不存在時先依部署程序準備。環境變更、初始化、Migration與Backup命令各有副作用，不能當作未授權正式目標的配置查詢。

## 8. 公開候選與部署Bundle的差別

目前交付的無`.git`source匯出僅供內容審查，不是正式deployment bundle。既有preproduction bundle會保存Git差異，僅可針對可驗證的exact Customer Data Plane Git來源執行；HEAD或待匯出paths含Manager／archive、存在symlink或非exact Git來源時，工具應fail closed且不得建立output。一般Customer source的dirty／untracked支援仍保留，使用exact bytes、manifest與diff識別。

無`.git`候選需先形成獨立乾淨Git來源與真實版本識別，才具備使用這項工程bundle命令的前提。不要複製原私有Git、舊history、刪除diff或隔離worktree的`.git`，也不要填入偽造source SHA。內容匯出、工程Bundle、Build、部署及正式驗收是不同步驟。

optional `line-public` profile使用精確範例host `aibox.example.com`。實際使用前須把Caddy／Compose／Keycloak、public-origin與必要Provider redirect allowlist一致設定，不能只改一個URL或假定任意網域已受支援。本候選尚未驗證部署者的實際host。

Backup reader／restore verification對repository使用read-only mount（`/repository:ro`）；writer的可寫mount與reader分開。readonly metadata probe不能取得一般寫入權或以修復／prune／snapshot建立副作用。部署者需依實際target確認source、mount與credential scope，不能靠reader可以列出metadata推定完整Restore成功。
