# Identity / Authentication Policy

本文件定義 AI Box 的 Authentication 與 Enterprise Identity Provider 規則；穩定 `User / Membership / Identity Link / Channel` 模型見 `docs/IDENTITY_CHANNEL_MODEL.md`。

## Current Release Requirement

Hero Demo 與 Enterprise Knowledge v1 必須具備：

- Keycloak-backed Web Authentication。
- AI Box 自有穩定 `user_id`。
- `Tenant Membership`、Department、Role、Knowledge ACL。
- Hero Demo 的安全 LINE Account Linking；Enterprise Knowledge v1 僅於客戶另行採購 LINE 加購時納入。
- Membership Disable 後立即失去 Tenant Access。
- Login / Link / Revoke / Permission 相關 Audit。

Hero Demo 不要求 Google Workspace SSO、Microsoft Entra Federation、完整 MFA、Domain Restriction 全部啟用後才能通過。

Enterprise Knowledge v1 亦不以 Google / Microsoft Federation 作為 Sellable Gate；若首批客戶需要，可以正式提前。Keycloak 與 Identity Provider Interface 從 v1 保留這些能力，避免未來重做 Identity Model。

## Stable User / Membership

外部身份先映射到 AI Box User，再由 Membership 決定 Tenant 權限：

```text
External Identity
→ Identity Link
→ AI Box user_id
→ Tenant Membership
→ Department / Role / Permission / ACL
```

Email、Google `sub`、Microsoft Object ID、LINE User ID、Telegram User ID 等都不得作 AI Box 永久 `user_id`。

一個 User 可對多個 Tenant 有不同 Membership，即使目前 UI 以單 Tenant 體驗為主。

## Web Authentication Baseline

Current Hero / Sellable baseline 可使用 Keycloak Local Account / Email Login。正式 Production 不得依賴 Development Bootstrap 或硬編碼 Demo Password。

首位 Tenant Admin 由受控 installer 以 exact Keycloak User 與 Product transaction 建立；後續成員預設採 invitation / admin-controlled membership。Authentication 成功不代表自動取得 Tenant Access。

合成人類身分fixture不得改名、重用或交給真人；真人Membership與Identity需走受控產品流程，不能借用維運帳號。

受控建立持久人類身分的路徑：只新增一筆
User、ACTIVE 零角色 Membership、KEYCLOAK IdentityLink 與 Audit，四筆 Product row 同一 transaction；
不建立通用 User CRUD，不修改既有 User、Membership、Role 或 ACL，也不改變一般登入解析或 LINE Account Link 規則。
只有規格、實作與 live gate 分別通過後，才可為一位明確核准真人執行一次正式身分配置。

後續可啟用：

- Google OIDC / Google Workspace
- Microsoft Entra ID OIDC / Microsoft 365
- Generic OIDC
- SAML 2.0
- AD / LDAP / AD FS
- Domain Restriction / Auto Join Policy
- SCIM
- MFA / Step-up

上述屬 Identity Domain 能力；是否成為某個 Release Gate 必須由 Release 文件明確指定。

## LINE / Channel Linking

### 直接連結候選契約（REVIEW_REQUIRED）

候選協定的唯一私聊指令是exact `連結帳號`，不將其他字串當作別名。
目標流程為「已登入的個人 LINE App 向已關注的官方帳號送指令 → Bot 回 AI Box 一次性連結
→ 瀏覽器只登入 AI Box → 登入成功即完成綁定 → LINE 回覆實際 AI Box 顯示名稱，
AI Box 保存該 LINE 帳號的 issuer／subject／channel mapping 與綁定紀錄」。
不要求第二次 Web 確認、個人 LINE 網頁登入、Business ID 登入或 LINE 挑戰訊息。
登入失敗、取消或逾期不得建立 IdentityLink，也不得發成功訊息。

直接連結以已驗 `X-Line-Signature` 的一對一訊息取得 LINE subject；browser 不得自行指定
subject、binding、Tenant、User 或 Membership。AI Box 正常登入後，在同一 Product transaction
以當前 active Tenant／User／Membership、exact ACTIVE channel binding、單一 active link 與
durable revoke→rebind authority 重驗並一次性消耗 pending intent，才建立或恢復 stable
IdentityLink 與 bounded Audit。新內部 pending intent 的人工作業截止不得早於真正可操作的
`ready_at + 3600 seconds`；取消、撤權、身分切換、重播及已停用 Membership 可提前終止。
從備份恢復後未完成 intent 一律失效。傳遞的短效密文／ticket 可續期，但不得延長原絕對期限。

此路線**不是** LINE 官方 `accountLink` owner proof。轉寄連結可把原發起者 LINE subject
綁到另一個已登入的AI Box帳號；這是尚需在獨立安全審查與驗收中處理的剩餘風險，不得在產品或驗收中冒稱
LINE 已獨立驗證該 Web 使用者就是 LINE 擁有人。Product commit 後向原 subject 發具名成功訊息；
通知送達失敗須記錄，不能回滾已成功的 binding，也不能宣稱 LINE 端已收到。
下方官方 token／nonce／`accountLink.result=ok` 契約描述**目前部署的舊協定**，
不得拿它充當直接連結的完成證據。本替代協定須完成 Identity／Security／Schema／Backup
Cross-domain Review 及獨立審查；目前 `REVIEW_REQUIRED`，尚未實作或部署。
截至 2026-09-30，候選已有待審的 V3 Schema、簽章私聊發起、direct intent 完成交易與
通知收據；上述「尚未實作」是 2026-09-29 當時快照，不代表目前候選完全沒有程式。
config 的 V3 admission、Gateway／runtime 完成接線與 Web OIDC 返回後自動完成仍缺；
整體未部署、未做真 LINE V3 驗收，Review Gate 不變。

LINE Channel本身由current-Tenant `TENANT_ADMIN` onboarding；request不得指定Tenant、User、Membership、Provider、
destination、status或credential ref。Service在provider validation之後的Product transaction重新驗證exact active
Tenant／User／Membership與`TENANT_ADMIN` Role。Channel destination仍只是provider mapping，不是Tenant selector、
Identity Link、Membership或授權；只有signature-verified binding可建立後續可信Tenant context。

LINE User ID 不直接授權 Tenant。

```text
LINE User
→ official Account Link token
→ AI Box Web Login
→ User Confirm
→ hashed AI Box nonce
→ signature-verified accountLink webhook
→ Identity Link
→ AI Box user_id
→ Tenant Membership
```

Product foundation使用`line_channel_bindings`與`line_account_link_sessions`。LINE official link token和
raw nonce不得持久化；session保存short-lived SHA-256 `nonce_digest`，Web handoff另保存unique SHA-256
`handoff_digest`與non-secret `redirect_committed_at` authorization marker，並以Tenant-safe relation綁定
exact Channel binding及authenticated context的Membership / User pair；terminal Identity Link也必須以
DB composite relation屬於同一User。採用Messaging API official Account Link，不自建ownership proof；
LINE Provider作Identity Link issuer scope。

只有exact raw webhook body完成HMAC verification、bot destination匹配ACTIVE binding、
`accountLink.result = ok`、nonce仍PENDING且未過期，才能在single Product transaction重查active
Tenant / User / Membership並建立`identity_links`。Linking Token / nonce必須短效、一次性、不可重放；
Link / Revoke / Rebind 都要 Audit。

Product service的`start`必須重新鎖定並檢查authenticated context exact Tenant / User / Membership與
ACTIVE LINE binding，使用`secrets.token_urlsafe(32)`產生256-bit、URL-safe Base64 nonce，Product default
最多五分鐘；Web handoff completion deadline另受trusted provider deadline + bounded webhook grace約束。
raw secret只保存SHA-256 nonce/handoff digests，另可保存non-secret redirect commit timestamp。未過期
PENDING challenge不得疊加。

`complete`只接受adapter-owned signature-verified account-link event contract，並在server time下重新鎖定
session / binding / Tenant / User / Membership。exact duplicate可idempotent acknowledge但不得重建Event；
other-user subject、disabled/revoked Identity Link與different-subject replay禁止silent rebind。destination
mismatch不修改session，未知/mismatch回應不得洩漏Tenant或Identity existence。

Public inbound Webhook固定使用
`POST /api/v1/integrations/line/{binding_id}/webhook`。`binding_id`是untrusted Product locator；Gateway先解析
exact `PROVISIONING`或`ACTIVE` binding、Tenant與兩個distinct Secret reference，再以same-Tenant SecretStore
取得Channel Secret並驗證exact raw bytes；兩筆referenced Secret必須分別是`ACTIVE LINE_CHANNEL_SECRET`與
`ACTIVE LINE_CHANNEL_ACCESS_TOKEN`。未驗證payload的`destination`不得用來選
Tenant、binding或credential。signature成功後才parse，且全部events完成strict mapping後才開始Product寫入；
payload destination必須匹配resolved binding。`PROVISIONING`只激活並ACK，不處理events；只有原本即為`ACTIVE`的
strict success accountLink event可攜帶LINE subject進
`VerifiedLineAccountLinkEvent`；failed event不得把未證實subject帶入Product service。
激活transaction必須重新鎖定current binding與兩筆current Secret record，重新讀current Channel Secret，並對
同一raw body／signature重驗HMAC；resolver完成後若credential ref／secret改變，不得沿用先前驗證結果激活。

Web Account-Link handoff不得讓authenticated client提交LINE user ID、Tenant、User、Membership、binding、
raw nonce、expiry或redirect URL。future signature-verified LINE initiation取得channel-scoped subject並簽發
official link token與provider hard deadline後，只把token封入server-minted、最長五分鐘且不越過delivery
deadline的purpose-separated authenticated encrypted capsule；browser CTA只在AI Box URI fragment帶opaque
capsule並於pre-React立即清除history。bootstrap產生non-secret per-tab flow ID並authenticated bind入browser
cookie；跨Keycloak round-trip只用flow-scoped dynamic `__Secure-` / no `Domain` / common narrow account-links
API Path / HttpOnly / Secure / SameSite=Strict短效cookie，OIDC state只可保存
fixed flow enum + flow ID，不把capsule放入browser-readable storage。
Capsule / ticket必須驗證canonical `AI_BOX_PUBLIC_ORIGIN` audience；production只接受HTTPS，client不可控制
audience，避免相同/restore key材料造成cross-deployment replay。

LINE public Account Link的Product origin由validated `AI_BOX_PUBLIC_ORIGIN`決定；Keycloak public origin由validated `AI_BOX_KEYCLOAK_PUBLIC_ORIGIN`決定，issuer為validated `KEYCLOAK_ISSUER`。Keycloak public origin必須等於issuer的canonical origin，不要求它和Product origin在所有部署都相同。optional line-public profile仍採精確範例host，實際啟用需一致配置。Browser僅使用public client
`ai-box-web`的Authorization Code + PKCE S256；Direct Grant、Implicit、Service Account與wildcard redirect／origin
均關閉。Public edge只公開該client完成登入所需的reviewed realm discovery／auth／token／userinfo／certs／
login-actions／resources，不公開Keycloak Admin、master realm、realm root／account或一般Product登入後API。
Public Web bundle、Gateway audience／issuer、bootstrap／confirm Origin與`__Secure-` cookie authority必須使用同一組
canonical值；JWT key讀取仍可走private identity network的internal JWKS URL。

一般 Identity resolution 持續要求 exact `(provider, issuer, provider_subject)`，登入時不得自動搬移 IdentityLink。
唯一相容例外是installer以root-owned exact Tenant／Deployment target重跑initial-admin時，只能將installer-owned bootstrap IdentityLink由程式明列的`LEGACY_INITIAL_ADMIN_ISSUER`（固定為`http://localhost:8081/realms/aibox`，僅是legacy相容來源）一次性收斂至目前validated `KEYCLOAK_ISSUER`，且只接受HTTPS exact issuer。其canonical origin必須等於validated `AI_BOX_KEYCLOAK_PUBLIC_ORIGIN`，不是把origin與完整issuer URL當成同一字串。只有 current Keycloak subject、ACTIVE User、唯一 ACTIVE Membership、
唯一 TENANT_ADMIN assignment、exact bootstrap metadata 與唯一 restore-test graph 全部一致，且不存在 current issuer
collision或其他 same-subject link時才可在同一 transaction改一筆 issuer並寫去敏 security Event；其他欄位與
restore-test identity均不得改變。任一條件不符 fail closed，不提供 manual SQL、caller-supplied old issuer、通用
issuer migration或login-time migration。

User必須在有效AI Box Identity Context中明確POST confirm。Product `start`重新鎖定active context與capsule
binding，並把unique handoff digest和nonce digest綁入同一session；不同User不可重用同一handoff。raw link
token + raw nonce只封入最多60秒、flow-bound的HttpOnly redirect ticket；top-level same-origin POST只送fixed
intent + non-secret flow ID，對exact Product session作one-time `redirect_committed_at` transition後，只能303到
fixed LINE official account-link endpoint。completion只接受已commit且仍在reserved webhook window的session；
任何response-loss採fail-closed expiry/restart，不建立raw token/nonce recovery副本。

Membership `DISABLED` 後，即使 Identity Link 為歷史追蹤而保留，也不得繼續存取 Tenant。

## Authentication Assurance

模型保留：

```text
LOW
STANDARD
HIGH
```

一般 Web 有效登入與安全綁定 LINE 可作 `STANDARD` 基線；高風險 Action、Secret Export、Permission Change、Remote Shell 等可要求 `HIGH` 與 MFA / Step-up。

Assurance 不足時應導向更強 Web Authentication，而不是讓低可信 Channel 自行提升權限。

## Email / Teams

Email `From` Address 不得單獨作高可信身份。Teams 若可取得可信 Entra Claims，可映射既有 Microsoft Identity Link；若身份資訊不足則降低 Assurance 或要求 Linking / Step-up。

這些 Channel 不阻塞目前 Enterprise Knowledge v1，除非對應 Release / Customer Requirement 正式提前。

## Lifecycle

一般 Membership Lifecycle 至少支援：

```text
INVITED
ACTIVE
SUSPENDED
DISABLED
```

離職、停權或 Offboarding 優先使用 `DISABLED`，一次終止該 Tenant 的所有 Login / Channel Access，同時保留歷史 Conversation、Action、Approval、Audit 與 Identity Mapping。

若 Retention / Legal / Customer Request 需要邏輯 `DELETED` 標記或最終 Physical Purge，必須走受控 Data Lifecycle / Purge Policy；不得用一般 Membership Delete 破壞仍需保存的 Audit / Evidence 關聯。

## Security

- Authentication 與 Authorization 分離。
- IdP / Channel 不直接授予 RBAC / ACL / Tool / Action Permission。
- Client Secret / Token / Private Key 走 SecretStore，不進一般 Log / UI。
- Identity / SSO / Role Mapping 變更需 Audit。
- 高權限角色與高風險操作必須保留 MFA / Step-up 能力。
- Google / Microsoft / SAML / SCIM 等 Provider-specific ID 只作 Mapping，不污染 AI Box 核心 User Model。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
### LINE Account Link V2 implementation boundary

V1 的指令時預簽 token／五分鐘 capsule 不適用 V2。V2 只在本人最後確認、重新核對當前 Tenant／User／Membership／binding及 IdentityLink eligibility，並 durable commit唯一 issuance reservation後，才可透過官方 SDK即時取得 Provider token；LINE subject仍不得成為 Tenant或權限來源。
