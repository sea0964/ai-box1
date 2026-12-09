# Human Interaction Window Policy

<!-- HUMAN_INTERACTION_WINDOW_CONTRACT_V1_BEGIN -->
```text
STATUS = CLOSED_FOR_SPECIFICATION_REVIEW
POLICY = HUMAN_INTERACTION_WINDOW_V1
MINIMUM_HUMAN_WINDOW_SECONDS = 3600
DEFAULT_HUMAN_WINDOW_SECONDS = 3600
CTA_ACTIVATION_WINDOW_SECONDS = 3600
DEADLINE_AUTHORITY = TRUSTED_SERVER_TIME
HUMAN_READY_TRANSITION = SERVER_ATOMIC_FIRST_BROWSER_READY
BROWSER_COUNTDOWN = PRESENTATION_ONLY
REFRESH_OR_REOPEN_EXTENDS_DEADLINE = FALSE
KNOWN_EXTERNAL_DEADLINE_RULE = HUMAN_EXPIRES_AT_GTE_PROVEN_EXTERNAL_DEADLINE
EXTERNAL_PROVIDER_TOKEN_LIFETIME = PROVIDER_GOVERNED
COMPLETED_OPERATION_REEXECUTION = FORBIDDEN
```
<!-- HUMAN_INTERACTION_WINDOW_CONTRACT_V1_END -->

本文件定義 AI Box 需要等候真人完成登入、授權、連結、註冊或確認時的正式期限語意。它不建立通用工作流、Approval Platform 或第二套 Session Authority。

## 1. Closed semantics

真人視窗從該步驟已可交付使用者操作的 `ready_at` 起算。排隊、預檢、初始化、訊息派送及尚未顯示介面前的時間，不得暗中耗掉承諾的一小時。對 browser flow，`ready_at` 只能在首次有效、同源且通過 Product 驗證的 browser-ready/bootstrap request 中，由 trusted server time 做一次性原子轉換；不得由 caller 提供。第二分頁、refresh/reopen 不得再次起算，重新登入也只能回到同一 deadline。

CTA 從已證明 Provider reply 成功的 `cta_dispatch_committed_at` 起，另有至少 3600 秒的 activation window；此期限只控制尚未開啟的 CTA，不得取代開啟後的完整 human window。若 Provider reply 結果不明，不能宣稱 CTA 已可用；須保留不可重送的 side-effect狀態並走 bounded reconciliation。正式真人截止至少同時滿足：

```text
human_expires_at >= ready_at + 3600 seconds
human_expires_at >= proven_external_human_flow_deadline
```

第二條只適用於同一次真人流程中已知且可信的外部截止時間；不包含可使用數天的 refresh token、商業 entitlement、憑證或 CA。外部期限無公開數值或無法用目前固定版本證明時，必須記為 `PROVIDER_WINDOW_NOT_PROVEN`，不可用猜測宣稱相容。

截止時間由 trusted server time 決定。Browser countdown 只作顯示，不是 authority；重新整理、返回前景、重開頁面或重新登入都不會延長期限。畫面回到前景時必須向伺服器重新核對 deadline。使用者裝置時間錯誤不得延長或縮短權限。

權限撤銷、Membership 停用、明確取消、身分切換、偵測到 replay 或 side effect 結果不明，都可在 3600 秒前立即 fail closed。較長的人工作業時間不會凍結一小時前的 Tenant、Role、ACL、Credential 或資料權限快照；每個提交點都必須重新核對當下權限。

## 2. Deadline classes

| Class | Examples | Rule |
|---|---|---|
| `HUMAN_WAIT` | 登入、同意 OAuth、LINE 連結確認、Tenant Admin invitation claim | AI Box 自有部分至少 3600 秒；從 `ready_at` 起算 |
| `PROVIDER_NATIVE` | LINE account-link token、Google authorization code、外部 consent/session | 由 Provider 固定版本與官方契約決定；AI Box 不延長 |
| `MACHINE_EXECUTION` | LINE Redirect Ticket、Authorization Code Exchange、背景 token refresh | 保持完成操作所需的最短可用期限；不得冒充真人視窗 |
| `TRANSPORT` | HTTP Connect / Read / Body Timeout、DB Lock / Statement Timeout | 維持 bounded fail-fast 與 retry 規則 |
| `SECURITY_FRESHNESS` | Access Token、JWT / JWKS / DNS Cache、Privileged Re-auth Freshness | 維持短效，可續期或重新認證後回到同一未過期 intent |
| `BACKGROUND` | Background Retry / Polling Deadline、indexing deadline、health probe | 依工作契約控制；不因真人視窗延長 |
| `SPEC_ONLY` | 尚未實作的 Action approval、Fleet enrollment 或未來 Domain 流程 | 待正式 Domain slice 實作時套用，不提前改 signed artifact |

以上非 `HUMAN_WAIT` 項目不得因本政策一律延長為 3600 秒。短效安全能力若能自動續期，必須在不改變 Tenant／Permission 的前提下續期；需要重新認證時，應回到同一尚未過期的 intent，而不是要求使用者從頭重做。

## 3. Current inventory and version transition

<!-- HUMAN_INTERACTION_INVENTORY_V1_BEGIN -->
| ID | Authority/current limit | Classification | Implementation | Required treatment |
|---|---|---|---|---|
| `LINE_ACCOUNT_LINK_V1` | `line_account_link_initiation.py`：handoff 300 秒，Provider token 先簽發 | `HUMAN_WAIT_CONFLICT` | `IMPLEMENTED` | V2 使用至少 3600 秒 activation + 首次 browser-ready 後至少 3600 秒 human window；最後確認才 JIT issuance；V1 drain |
| `GOOGLE_DRIVE_OAUTH_V1` | `google_drive_oauth_service.py`：state/cookie/callback/finalize 600 秒 | `HUMAN_WAIT_CONFLICT` | `IMPLEMENTED` | V2 AI Box window至少 3600 秒；Provider code立即交換；V1 dual-read、只新簽V2 |
| `TENANT_ADMIN_INVITATION_V1` | `tenant_admin_enrollment_service.py`：invitation 900 秒 | `HUMAN_WAIT_CONFLICT` | `IMPLEMENTED` | 新 invitation至少 3600 秒；舊 object不回填、不復活 |
| `WEB_OIDC_AUTHORIZE_STATE` | `oidc-client-ts==3.1.0`：repo未明列 abandoned-state清理期限 | `SECURITY_FRESHNESS_REVIEW` | `IMPLEMENTED` | 鎖定版本實測；re-auth不得遺失未過期 Product intent |
| `KEYCLOAK_LOGIN_ACTIONS` | `Keycloak 26.7.2` realm template未明列 login/action期限 | `HUMAN_WAIT_REVIEW` | `IMPLEMENTED_CONFIG_UNPROVEN` | 核對 live realm及exact fields；既有更長值不得降低；不得重建 realm |
<!-- HUMAN_INTERACTION_INVENTORY_V1_END -->


Google Drive 的 AI Box state 與 Google authorization code 是兩個期限。Provider callback 收到 code 後，必須立即以既有官方 library 交換；不得為等待真人把 code 保存一小時。若 callback 後仍需真人重新登入或確認，應啟動獨立 `PROVIDER_COMPLETE` 人工作業視窗，並繼續以 SecretStore 保存 staged credential，finalize 時重新核對 exact Tenant／User／Membership／Tenant Admin／Source。

Keycloak 後續實作只可管理確實等待人的欄位，例如 `accessCodeLifespanLogin`、`accessCodeLifespanUserAction`、`actionTokenGeneratedByUserLifespan`、`actionTokenGeneratedByAdminLifespan` 與固定版本實際適用的 email verification、forgot-password、execute-actions overrides。短效 access token、PKCE、issuer/audience、authorization-code exchange timeout、refresh rotation 與 session revocation不因本政策放寬。

## 4. UX contract

所有等待真人的畫面必須顯示完整本地日期、時間、時區或 UTC offset、剩餘時間。台灣介面預設以 `Asia/Taipei` 呈現，跨日不得只顯示時分秒。倒數應由 server deadline 與 server time 基準估算，頁面恢復前景時重新讀取；Browser 本機時鐘只影響動畫，不影響 authority。未開啟 CTA 的 activation deadline與已開啟後的人工作業 deadline必須使用不同名稱與提示，不能暗藏較短門檻。

過期、已取消、已完成、等待 Provider、Provider 拒絕及結果不明必須分開呈現。若同一 authenticated User／Tenant 已可查核正式結果，應顯示該結果；不得用共用 `FLOW CLOSED` 將成功、逾時與未知混成同一畫面並誘發重做。

## 5. Security and recovery

較長 intent 增加 bearer 暴露面，因此新版本必須同時保留：bounded pending intent 數量、既有 rate limit、明確取消、短效 bearer、提交前重新授權、一次性 reservation、terminal tombstone、redacted log、Tenant-bound lookup、SecretStore 與 deterministic Audit。

LINE V1 的 305 秒 restore／key grace 是依300秒 handoff推導，不能直接沿用V2。LINE V2啟用前，須納入15秒 pre-dispatch、3600秒 CTA activation、3600秒 browser-ready human window，以及從 durable reservation起算且包含啟動／網路／結果判定的8秒 attempt acceptance、Provider尾端、webhook grace、clock與 tombstone margin；目前 fixed profile完整上界為7893秒。key retirement、restore、downgrade及 cross-deployment activation fence不得短於該 versioned bound，並須以 fake clock／restore negative test證明舊 intent不會重播。

Google V1/V2 必須 versioned dual-read；Tenant Admin invitation 只改新簽發的絕對截止時間。所有 flow 都禁止延長已簽發 object、禁止復活 used/revoked/expired state，也禁止用較長期限繞過 current membership、ACL 或 step-up authentication。

## 6. Acceptance and stop conditions

使用 fake/test clock，不以 sleep 一小時測試。每個正式實作至少證明：第 30／59 分鐘仍可操作、exact expiry boundary 拒絕、refresh/reopen 不延長、短 bearer 可續期或重新登入後回復、User/Tenant/Membership/Role 改變時拒絕、重複點擊與 crash/restart 不產生第二次 side effect。

以下任一情況必須停止在 `REVIEW_REQUIRED`：Provider deadline 或 API contract 不明、同一次外部流程的 deadline 無法證明相容、UNKNOWN side effect 沒有可靠 one-time 界線、需要放寬 Tenant／Identity uniqueness、restore 可能重播、舊 client 無法安全 dual-read、或驗證需要接觸未授權正式 Secret／客戶資料。

本政策本身不授權 Product implementation、live Keycloak configuration、部署、LINE 新指令、真人重測或恢復已耗盡的 Demo 操作額度。
