# 資安與權限

本文件定義 AI Box 的正式安全邊界與權限原則，目前適用 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。`SAAS`、Billing、Multi-tenant SaaS 為 Future / Reserved。Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與目前 Release Gate 為準。

## 1. 權限模型

### Manual Upload 重要刪除

先核有效Tenant／User／Membership、
同 Tenant/KB/manual document、creator 與 retention；僅首次 ACTIVE→DELETING 要再次驗證。
缺 proof 建 document.cleanup_denied Event，其 event_id 為 intent，綁定上述資源與
operation=document_cleanup；回403/document_cleanup_reauth_required 及 X-AIBox-Reauth-Intent。
鎖 intent，exact-int signed auth_time/iat 滿足 0<=auth_time<=iat，且 auth_time 嚴格晚於
intent.occurred_at（同秒不足）；成功 document.cleanup_requested.payload.reauth_intent_id
與狀態/既有 queue 同交易提交。失败 rollback 不消費。已消費 intent 對 DELETING 重送唯讀；
已消費但仍 ACTIVE 回503。DELETED 終態唯讀；普通無 header DELETING 補排原 job 不變。
Web 只保存 operation/identityScope/KB/doc/intent，正常 prompt=login 後須明確再次確認；
logout/身分改變清除，不保存文件內容，不另造 readback/Identity/TTL/schema 平台。
驗證與部署尚未完成，GLOBAL REVIEW_REQUIRED 維持。

### 客戶資料匯出單次再驗證

Customer Data Export 每次須先經目前 TENANT_ADMIN 與既有有效 Identity/Membership。
缺可信 proof 時，只建立去敏 customer_data_export.denied Event，其 event_id 為單次操作
intent，occurred_at 是後端可信 UTC freshness 邊界；回403
CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED及X-AIBox-Reauth-Intent，不讀客戶內容、不產artifact。
重送須同Tenant/User/operation，鎖該Event，核已驗證access token exact-int auth_time/iat，
auth_time>=0、iat>=0、auth_time<=iat且auth_time嚴格晚於intent.occurred_at；同秒不足。
成功Audit的reauth_intent_id是消費標記，同一交易commit後不可再用；生成或commit失敗
rollback不消費。非管理員沿原RBAC拒絕，不發intent；foreign/malformed/consumed proof
不揭露原intent存在性。Web保留待操作、正常prompt=login；接回不自動匯出，需再次確認。
只限此匯出，不改Usage Evidence／重要刪除／NAS語義，不套Staff300秒或另猜TTL，
不新增Schema／Identity平台。限定實作驗證中，GLOBAL REVIEW_REQUIRED不變；不宣稱部署通過。

### NAS 存取草稿啟用再驗證（安全契約；正式驗收另列）

現有 Customer access token 的簽章保護 auth_time 需通過驗證。此切片只適用 NAS ACL activate：
在目前有效 TENANT_ADMIN、來源鎖與 exact DRAFT expected_version 核對後，任何 ACL
mutation 前，要求 exact integer（非 bool／string）的 auth_time 與已驗 iat，
auth_time <= iat，且其 UTC 時間嚴格晚於 max(DRAFT.created_at, DRAFT.updated_at)。
秒級 claim 與微秒級草稿同秒時不能證明先後，須拒絕。iat／token renew 不代替再登入。
有效範圍限同一 current DRAFT／version 與仍有效的原 JWT／Identity／Membership／Role；
不引用 Staff300秒，不另猜 wall-clock TTL。錯版仍409；缺少可信新鮮證明回403
SOURCE_ACL_POLICY_REAUTH_REQUIRED 並保存去敏 configuration.denied Audit，ACL不變。
既有持久 DRAFT 保留待操作內容；Web沿正常 prompt=login，返回後重載草稿，
不自動啟用，管理員重新確認。技術測試與正式環境驗收另列，本契約不涵蓋revoke、
匯出、刪除或通用 step-up。GLOBAL REVIEW_REQUIRED 保持。

```text
Tenant
→ User
→ Tenant Membership
→ Department / Role / Permission / Scope
→ Resource ACL / Field Permission
```

Web、LINE 與其他 Channel 共用同一套 Identity、Membership、RBAC、ACL 與 Policy。交付模式不改變 Tenant 的安全語意。

## 2. Permission-before-Data

- LLM 不得直接連線 ERP / CRM / Database。
- Gateway / Policy Layer 負責 Resource Scope、Field Permission、Tool / Action Permission。
- Knowledge Retrieval 必須先套 ACL，再進 Keyword / Vector Search。
- 無權 Document / Chunk 不得進 Candidate Set、Reranker 或 LLM Context。
- 每次 Model Call 前必須完成 Context Permission Filter。
- Prompt、LLM、Dify、Automation Runtime 不得取代 deterministic Permission Check。

### Tenant Isolation

Tenant Isolation 必須同時存在於 Request、Service / Repository、Background Work 與 Database / Storage Relation，不接受「每張表都有 `tenant_id` 所以已隔離」這種判斷。

正式規則：

- 一般 Tenant API 的有效 `tenant_id` 由已驗證的 Identity / Membership Context 決定，不信任 Client 任意提交另一個 `tenant_id`。
- Resource Lookup 同時使用 Resource ID + Tenant Scope。
- Tenant-owned Table 參照另一個 Tenant-owned Resource 時，資料庫必須防止跨 Tenant FK / Mapping；詳見 `docs/CORE_DATA_MODEL.md`。
- Membership 不得綁其他 Tenant 的 Department / Role。
- Knowledge Source / Document / ACL 不得綁其他 Tenant 的 Knowledge Base / Source / Resource。
- Background Job、Webhook、LINE、Connector Sync、Scheduled Task 都帶可信 Tenant Context。
- 發現 Tenant mismatch 必須拒絕並留下必要 Security / Audit Evidence；不得自動改寫成 Request Tenant。

### Future / Reserved SaaS Shared Infrastructure

若未來正式啟動 SaaS，可評估 Shared / Partitioned Infrastructure，但共享不能降低 Tenant Isolation；所有實際共享層必須在該 Track 逐項驗證：

```text
PostgreSQL / relational data
Object / file storage
Cache / queue
Search / vector index
Background worker（已啟用時）
Metrics / logs / traces
Secret / KMS backend
Runtime / model orchestration
Backup / restore
```

每一層都要有 Tenant Scope、Cross-tenant Negative Test 與 Failure / Operations Boundary。禁止只靠 UI Filter 或调用者自律隔离。

若第三方 Runtime 本身不适合安全、合法地跨 Tenant 共享，采用 per-tenant Dedicated Runtime / Workspace 或替换元件。Dify 未取得符合实际 SaaS Topology 的授权前，不建立未授权跨客户 Shared Multi-tenant Runtime。

### LINE Account Linking

**直接連結候選契約（REVIEW_REQUIRED）**：exact `連結帳號`
由已登入 LINE 個人客戶端私聊發起；Bot 回 AI Box 一次性連結，瀏覽器僅登入 AI Box，
登入成功即綁定，不再跳個人 LINE 網頁驗證或要求第二次確認。此為自建 Product 連結協定，
不是官方`accountLink` owner proof；可轉寄URL造成錯綁的剩餘風險仍須獨立安全審查與驗收，不以候選文件推定批准。
原始 LINE subject 仍只能從 exact raw-body HMAC 已驗的一對一 webhook 取得；
Web client 不得指定 subject／Tenant／binding／User／Membership。完成時必須重新驗
active Tenant／Membership／channel binding、單一 active link、同 subject 的 durable lifecycle、
一次性 pending／expiry，並在一筆 Product transaction 寫 IdentityLink 與 Audit。
任何登入失敗、取消、重播、過期、跨 Tenant／binding、停用 Membership 或不合法 rebind
均不得建立 link；恢復後 pending intent 不得重播。成功後向原 LINE subject 發具名通知，
但 provider 發送失敗與 Product commit 狀態必須分開記錄；不可把未送達當作已通知。
AI Box 自有的等待窗口至少一小時，外部 Provider 若有硬性期限仍依其期限。
本段是 `REVIEW_REQUIRED` 的正式政策修訂候選；下方官方 Account Link 說明仍代表
**目前部署的舊路徑**，不代表新流程已通過審查、Coding 或 Provider 驗收。

LINE採用Messaging API official Account Link。Product state固定為`line_channel_bindings`與
`line_account_link_sessions`；前者以same-Tenant SecretStore refs保存Channel Secret / Access Token
mapping，後者保存authenticated Membership / User / binding relation、short-lived SHA-256 `nonce_digest`；
Web handoff另保存unique SHA-256 `handoff_digest`與non-secret `redirect_committed_at` authorization marker，
不保存official link token或raw nonce。

Session的User ID只能從authenticated Identity Context複製；Database composite FK必須同時證明
Membership屬於該User，且`CONSUMED.identity_link_id`也屬於同一User，禁止cross-user link swap。

Webhook必須先對exact raw body驗證`X-Line-Signature`，不得先decode / parse / normalize / log；IP
allowlist不能取代HMAC。Adapter先由path Product `binding_id`解析exact `PROVISIONING`或`ACTIVE` binding與兩筆
distinct typed secret，驗證後再
確認bot `destination`等於pre-resolved binding；只接受
`accountLink.result = ok`、未過期PENDING nonce與active Tenant / User / Membership。LINE Provider是
LINE user ID issuer scope；LINE User ID / Channel / destination均不是Tenant selector或Authorization。

Unlinked、failed、expired、replayed、cross-binding、cross-Tenant、Membership disabled與silent rebind
一律fail closed。final mapping仍是既有`identity_links`；Link / fail / replay / revoke / rebind只保存
bounded Event/Audit，不保存raw nonce、link token、raw provider webhook/message envelope、reply token或credential。
LINE Hero query在exact raw-body signature驗證及Identity／Tenant／Membership授權後，只有normalized verified question
可依既有Conversation retention保存為`Message(channel=LINE)`；raw provider資料與LINE user ID不得進Conversation。
Tenant只能由signature-verified LINE channel binding決定，LINE user ID不得作Tenant selector；verified Tenant內若不是
exactly one ACTIVE Knowledge Base（zero or multiple），問答必須fail closed。
Outbound LINE Messaging API credential只能由`LineChannelBinding.channel_access_token_ref`讀取
same-Tenant SecretStore內`ACTIVE`的`LINE_CHANNEL_ACCESS_TOKEN`；Channel Secret與Access Token必須為不同
same-Tenant refs，Channel Secret不得作outbound credential，所有credential plaintext不得持久化或進Log／Event。

LINE Channel onboarding僅允許current-Tenant `TENANT_ADMIN`；provider bot-info validation成功後，Product transaction
必須重新驗Tenant／User／Membership／Role，才可建立兩筆distinct typed SecretStore record與singleton
`PROVISIONING` binding。第一個exact signature-valid、strict body、exact destination webhook只原子激活binding並ACK，
不得在同一request處理message或account-link；任何錯誤不激活。Public HTTPS edge為獨立LINE-only Caddy，未列入
webhook／Account Link／靜態頁面的method+path一律404，尤其不得公開Admin、health、root、Dify或Fleet／Operations。
activation transaction必須鎖current binding與兩筆current typed Secret record、重新讀current Channel Secret，並對
同一raw body／signature重驗HMAC後才可ACTIVE；resolver與activation之間的ref／secret變更必須fail closed。

Live initiation依`docs/IDENTITY_CHANNEL_MODEL.md`：只有signature-verified 1:1 user的
exact `連結帳號`指令可在普通Knowledge query前分流到official issuer。LINE user ID與reply token只來自verified
request-local event；raw provider值不得持久化。每次issuance前的bounded cleanup只可處理
`server_now >= expires_at + 5 seconds`且同Tenant／binding的舊session。時鐘向後跳動必須process-local latch並
fail closed，不得自動恢復。self-unlink只作用於目前authenticated user，並由唯一ACTIVE LINE IdentityLink與
exact durable lifecycle chain證明；ephemeral session不得作ownership authority。其他Tenant存在同一
identity_link_id的durable link authority時拒絕。`same-user rebind`只允許fresh signature-verified exact
`連結帳號`、authenticated explicit confirm與final verified accountLink completion，並以
`identity.linked → identity.link_revoked → identity.link_rebound`交替chain原地恢復同一stable row；
`DISABLED`、other-user、different Membership／binding及broken history一律fail closed。管理員代解除與
Customer Production activation另行review。

LINE public Account Link使用validated `AI_BOX_PUBLIC_ORIGIN`、`AI_BOX_KEYCLOAK_PUBLIC_ORIGIN`與`KEYCLOAK_ISSUER`作exact authority；Keycloak public origin必須與issuer的canonical origin一致，不把同域範例profile升為所有部署的固定host規則。optional line-public profile的精確範例host需由部署者依guide一致設定。Public `ai-box-web`只允許
Authorization Code + PKCE S256，Direct Grant／Implicit／Service Account關閉，redirect URI與web origin沒有wildcard。
Public edge在原LINE allowlist外只代理realm `aibox`的discovery／auth／certs GET、token POST、userinfo GET／POST、
`login-actions/*` GET／POST與`resources/*` GET／HEAD；Admin、master realm、realm root／account仍404。Gateway
驗public issuer與`ai-box-web` audience，JWKS只在private identity network讀internal Keycloak URL；public edge不持有
Keycloak Admin credential。三個Account Link browser path固定no-store、`same-origin` Referrer Policy、DENY frame、nosniff、
same-origin COOP與restrictive CSP，assets獨立。

Product service `start`使用`secrets.token_urlsafe(32)`（32 random bytes / 256-bit），completion session最多
五分鐘且Web handoff依trusted provider deadline保留bounded webhook grace；raw secret只保存SHA-256
`nonce_digest` / `handoff_digest`，另可保存non-secret redirect commit timestamp，result representation不得
顯示raw nonce。`complete`只在production adapter完成exact raw
body HMAC後接受typed verified event，且仍重新驗證destination/result/nonce/LINE user ID shape與所有
ACTIVE Product state。

Browser handoff使用existing audited AEAD primitive與MasterKeyProvider經HKDF purpose separation的derived key，
不得直接把SecretStore master key當data-encryption key。outbound handoff / browser cookie / redirect cookie
三種envelope必須versioned、purpose-bound、strict bounded、綁定canonical audience/provider deadline並支援
staged current/previous key rotation；unknown key version先比對provider公開的bounded available-version snapshot，
不得觸發任意KMS lookup。305秒只代表handoff consumer最低grace，不能取代persistent SecretStore rewrap或
授權全域key removal。invalid tag/version/shape一律bounded fail closed，exception與typed repr不得含canary。
lifespan/startup必須在request外完整載入policy接受的最多8個key並預先derive三種purpose key，
成功後才atomic publish immutable memory cache；bootstrap / inspect / cancel / confirm / redirect熱路徑不得
呼叫KMS / `get_key`。known/suspected compromise不受305秒grace保護；先在edge停止Gateway與future issuer ingress
並證明無舊node可達，全node以`AI_BOX_LINE_HANDOFF_ENABLED=false`重啟，再移除compromised
version、rotate、重建並probe replacement cache；全node證據一致是未來reopen的必要但非充分條件。
本slice只有TEST/DEVELOPMENT可執行true/reopen；PRODUCTION完成replacement probe後仍保持false/closed，
直到future reviewed activation slice明確批准。
security-tightening cache build失敗必須維持disabled，不得使用仍可開revoked version的舊snapshot。
`AI_BOX_LINE_HANDOFF_ENABLED`在每個目前 mode 都 required 且只接受lowercase true/false。Cloud Private / On-site
另外required `AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE` canonical decimal epoch second（normal顯式為0）、
key policy與positive-int64 config generation；Dedicated即使disabled仍需完整bundle/cache。`SAAS` 已是 Future /
Reserved，config/schema validation 必須在進入 bundle 邏輯前拒絕；先前的 disabled/NOT_APPLICABLE 分支只屬
pre-0018 legacy 行為，不是目前支援契約。
`AI_BOX_LINE_HANDOFF_KEY_POLICY_JSON`須為最多1024 UTF-8 bytes／8 entries的canonical JSON：key排序、無空白、
`ensure_ascii=True`、duplicate-key拒絕，parse後重編碼必須與設定值byte-for-byte相同。
`KEYCLOAK_JWKS_URL`是key authority：visible ASCII最多512 bytes，禁userinfo/query/fragment/percent-path alias/
trailing slash-dot/wildcard/default port。PRODUCTION只接受exact
`<canonical HTTPS KEYCLOAK_ISSUER>/protocol/openid-connect/certs`與正常CA驗證，不允許alternate host/IP/HTTP；
TEST/DEVELOPMENT只另允許既有exact Compose internal HTTP fixture，且不得進Production。
enabled / key policy / recovery fence必須作為一個atomic deployment bundle，並帶required canonical positive
`AI_BOX_LINE_HANDOFF_CONFIG_GENERATION` int64。External deployment authority在Product Backup外保持monotonic
generation；Gateway只驗證grammar/內部一致，不宣稱能自證operator沒有注入舊generation。
General application health不因optional channel disabled而失敗；cookie Path外的
`GET /api/v1/capabilities/line-account-link`是public unauthenticated、operator-scoped handoff primitive state
probe，不是customer `LINE`
readiness；只回HANDOFF_PRIMITIVE_READY / DISABLED_READY / NOT_APPLICABLE / RECOVERY_FENCED /
KEY_CACHE_UNAVAILABLE，不回origin/fence/key/version/time。`SAAS` config 必須在目前 validation layer 直接拒絕，
不得再以 NOT_APPLICABLE 冒充支援。Cloud Private / On-site PRODUCTION在本pre-live slice同樣只允許
disabled，只有明確TEST/DEVELOPMENT可true；full customer `LINE` health不得由此probe推導。
Dedicated mode即使disabled仍必須build/probe replacement cache；對允許的enabled值，health優先序為
cache失敗先回KEY_CACHE_UNAVAILABLE，cache ready + disabled回DISABLED_READY，enabled後才依UTC fence回
RECOVERY_FENCED或HANDOFF_PRIMITIVE_READY。
此exact GET不收query/body、不要求auth，且不得進JWT/JWKS/DB/KMS/codec；若caller提供Authorization或Cookie
固定400並無下游。它帶no-store/no-cache/no-referrer，public reachability不授予Product authority。

future CTA只在AI Box same-origin URI fragment放opaque encrypted handoff；Web在任何login、render、telemetry前
立即`history.replaceState`移除，且不得寫localStorage/sessionStorage/IndexedDB/OIDC state。Fragment raw
grammar只接受`#handoff=<ALH1-token>`與`[A-Za-z0-9._-]{1,2048}`，禁止URLSearchParams、percent/plus decode、
`%`/`+`/`&`、empty/duplicate/encoded alias，scrub永遠先於錯誤處理。跨Keycloak只用
flow-scoped dynamic `__Secure-`、no `Domain` / common narrow
`Path=/api/v1/integrations/line/account-links` / `Secure`、HttpOnly、SameSite=Strict、TTL-bounded
cookie；narrow Path保證cookie不送Keycloak、`/auth/callback`、Web HTML或asset。isolated loopback
TEST/DEVELOPMENT使用不同的non-prefixed test cookie grammar，不可在PRODUCTION選用。bootstrap產生
128-bit non-secret per-tab flow ID並
authenticated bind到browser/redirect envelope與cookie name；OIDC state只可保存fixed flow enum + flow ID，
多tab與late response只能set/delete exact flow cookie，不得cross-confirm/redirect。
Cookie/body、callback query及official response `Location`必須從普通access/application log排除或redact。
所有raw `Cookie` header合計不得超過8192 bytes；不設racy flow-count cap，只選exact flow並忽略其他
flow name，不得驅逐其他tab。Caddy對non-API Web / asset upstream移除Cookie header，只有`/api/`可傳給Gateway，並對兩種
flow prefix作全域log redaction。pre-confirm cancel只可清除request實際攜帶且decrypt/flow-match的
handoff cookie，絕不發redirect-cookie tombstone。untrusted sibling subdomain的parent-domain prefix cookie bomb是
bounded availability residual；random 128-bit exact name、duplicate rejection與8KiB total-header bound防止其變成authority bypass。

Handoff / ticket plaintext與AAD都綁定canonical `AI_BOX_PUBLIC_ORIGIN`。production origin只允許HTTPS
`scheme://host[:port]`，禁止userinfo/path/query/fragment/wildcard；只有isolated development/test可明確使用
loopback HTTP。bootstrap、confirm與top-level redirect POST要求exact configured `Origin`和same-origin Fetch
Metadata，不信任client Host / forwarded header來決定audience或redirect target。五個operation共用每Gateway
non-blocking 16-permit admission，在body/JWT/JWKS/threadpool/crypto/DB前獲得permit，不排隊；飽和時固定429 /
`Retry-After: 1`，streamed body必須在2.0 monotonic seconds內完成，逾時固定408，兩者都不得進入
JWT/JWKS/KMS/crypto/DB或改cookie。valid top-level redirect對應固定local restart 303且不清cookie。
Direct ASGI header cap的exact計量為所有scope pair的
`sum(len(name_bytes) + len(value_bytes) + 4)`，超過16384固定431；所有case-insensitive `cookie` pair的
value bytes總和超過8192拒絕。這兩個ASGI formula不冒充wire parser計量。Caddy獨立固定
`read_header 5s`與`max_header_size 16KiB`，account-links API另固定`request_body max_size 4096B`。完成
header超限在upstream前回431；reverse proxy預設stream body，chunked oversize可先開ASGI並轉送prefix，
到第4097 byte才回edge 413，不宣稱zero-upstream。Gateway獨立在Product parse/JWT/crypto/DB前以stream
cap回固定JSON 413。不得加handoff `request_buffers`或短global `read_body`而破壞50 MiB Manual Upload及
Gateway 2.0秒slow-body 408。

只有authenticated inspect/confirm使用專用bounded PyJWT adapter且各要求單一Authorization；bootstrap /
cancel / redirect要求header不存在，若出現則在JWT/JWKS前拒絕。Header最多8192 ASCII bytes，JWT須exact
三段canonical base64url，protected header最多1024 bytes且只允許RS256、
`kid=[A-Za-z0-9._-]{1,128}`與optional `typ=JWT`；pre-parser只取kid，不parse unverified claims。
positive cache最多32 entries/300 monotonic秒，authoritative negative miss最多128 entries/30秒，兩者
`age >= TTL`即失效。Unknown/expired kid每process每5.0秒最多一個non-blocking refresh admission；cooldown/
in-flight unresolved固定503且不等待/不出網，只有valid fresh set確定missing才固定401/寫negative cache。

Handoff JWKS transport採locked `httpcore==1.0.9` lifespan AsyncConnectionPool，每個admission至多一個GET；
只有address cache/DNS在原deadline內取得才exact一個，deadline-before-connect為零GET；
HTTP/1.1 / one connection / zero retry，沒有proxy/cookie/redirect/content-decoding layer。request只帶
`Accept: application/json`與`Accept-Encoding: identity`，不帶Cookie/Authorization且body為空。HTTPcore
public AsyncNetworkBackend thin adapter保留configured host作Host/TLS SNI，TCP只連validated numeric IP。
DNS使用dedicated `ThreadPoolExecutor(max_workers=1)`與每process最多一個shielded/strong-referenced future；
結果只准最多8個unique canonical A/AAAA並cache 60 monotonic秒，TTL從future completion timestamp計且
`age >= 60`在harvest前丟棄。外層`asyncio.timeout(1.0)`只保證caller與
route permit按時返回，不虛稱kill libc resolver；pending future保持resolution admission busy，followers 503且
不重送；同一whole-network task等待並harvest resolver future，followers只harvest完成後的whole-task
result/failure，絕不直接harvest DNS或重送GET。deadline已過則inner只可寫bounded address cache後回infra
failure，不再connect/GET。永久stuck resolver令該node fail closed，CPython graceful shutdown可能等
該thread，deployment deadline可hard-stop；本slice不宣稱killable DNS。每次refresh admission另只有一個
shielded/strong-referenced whole-network task，涵蓋connect/read/parse/HTTPcore close；pool constructor固定
max connections 1、zero keepalive、HTTP/1.1、no retry/proxy。outer 1.0秒只限caller與16-route permit；timeout
後inner task不cancel、不失聯，network admission保持busy，followers固定503且不再task/DNS/connect/GET。
result記`body_validated_at`與completion；只有close在原strict 1.0秒deadline前完成且harvest時
`now - body_validated_at < 5.0`才可用，同一completed result不重送GET。equality或late close一律
infrastructure failure且不得進positive/negative cache，cache TTL從body validation而非harvest起算。
HTTPcore shielded `aclose()`若卡住，最多保留一個tracked task/connection，不能占住16個route permit；
hanging-close regression須證明解除後只harvest failure/release、strong ref與shutdown hard-stop。本slice不
宣稱killable close。3xx不跟隨；response禁止content
encoding。Pinned h11只在incomplete buffer >102400時拒絕，HTTPcore每read最多65536，因此late terminator的
complete parsed event在adapter前最多167936 bytes；這是dependency memory bound，不冒充100 KiB hard cap。
adapter再限response header最多64 pairs且
`sum(len(name_bytes)+len(value_bytes)+4) <= 16384`，Content-Type只能單一JSON/optional utf-8 charset，禁止
Location/Set-Cookie，single canonical Content-Length須<=65536並與raw stream相等。raw stream最多65536 bytes，
strict duplicate-key JSON top-level只准`keys`且最多32個unique-kid JWK。每個object最多12 fields，canonical
size固定為UTF-8 `json.dumps(jwk, ensure_ascii=True, allow_nan=False, sort_keys=True,
separators=(",", ":"))`，8192接受、8193拒絕；whole set只接受bounded flat public `RSA/EC/OKP` JWK、禁止
private/remote-key URL field與nested object。先驗全set的size/shape/kid唯一，再只選exact requested kid；
Keycloak正常附帶的unrelated RSA-OAEP `use=enc`與EC/OKP key可留在bounded set但不得進key construction。
selected key才必須是standard public RSA `kty/use/key_ops/alg/kid/n/e/x5c/x5t/x5t#S256`、`use` absent/sig、
`alg` absent/RS256；modulus 2048..8192 bits/odd/no-leading-zero，exponent odd 3..4294967295，`key_ops`
absent或exact verify。oversize/deep/many-key/duplicate-kid/selected weak或malformed provider資料一律503，
不得寫negative cache；只有requested kid在valid bounded set確實不存在才可negative-cache。

Whole set通過後只把`{"keys":[selected_jwk]}`交PyJWT `PyJWKSet.from_dict`，再以`jwt.decode(...,
algorithms=["RS256"], audience=..., issuer=..., options={"require":["exp","iat","iss","sub"]}, leeway=0)`
驗signature/claims；禁止`get_signing_key_from_jwt`。`exp/iat`及optional `nbf`須exact JSON integer且非bool，
`iss`須exact string、`sub`須non-empty string，aud沿用PyJWT string/list semantics；`now >= exp`拒絕，future
iat/nbf拒絕而equality接受。有效signature後才strict reparse最多6144-byte/depth8/128-key claims，拒絕
duplicate/non-finite並與PyJWT claims一致後才能使用。
Malformed JWT/signature/claims或authoritative missing kid固定401 `AUTHENTICATION_REQUIRED`；cooldown/in-flight
unresolved與JWKS transport/timeout/response failure固定503 `TEMPORARILY_UNAVAILABLE`。全部都不改cookie或開
DB transaction；ordinary `/me`維持既有PyJWKClient authority。
Direct ASGI超過16384 raw header bytes固定JSON 431，streamed route body超過4096 bytes固定JSON 413；Caddy
同status的edge response不屬Product JSON contract。所有oversize path皆無downstream/cookie mutation。

Handoff五個Web operation的Identity context與Product DB path使用same canonical single-host PostgreSQL的
專用SQLAlchemy `NullPool` session factory，
不使用ordinary `get_db()` QueuePool、不排checkout queue且`pool_pre_ping=False`。每次fresh psycopg connection
固定`connect_timeout=2`與startup `options=-c statement_timeout=2000 -c lock_timeout=1000`；multi-host URL拒絕，
其中connect timeout只是每個resolved address的network-handshake budget；libpq在timer前同步`getaddrinfo`，
且一個hostname可產生sequential address attempts，不得冒充DNS/address-fan-out/end-to-end establishment hard
deadline。first `SET LOCAL`/candidate SELECT前已有server statement/lock defaults。每個Product transaction仍
立即重設exact LOCAL值。ordinary pool exhaustion不得阻塞handoff；connection failure固定503/redirect restart、
無partial mutation。16個injected pre-connect resolver/address-fan-out或post-connect driver stall最多占既有16個handoff permit/worker，第17個立即429；
unblock後permit/connection全回收且下一flow成功。這些是separate connect/statement/lock bounds，不宣稱whole
transaction兩秒內完成，也不虛稱Python可安全中斷同步mutating commit；post-connect kernel/driver network
stall是由16 admission封頂並由node readiness/deployment hard-stop處理的residual。Signed webhook completion
仍使用既有request Session；它只在checkout後取得SET LOCAL server bound，本slice不宣稱其有專用NullPool/
connect bound。

Dedicated `/line/account-link`、result與`/auth/callback`必須no-store / `same-origin` Referrer Policy / nosniff / frame denial /
`Cross-Origin-Opener-Policy: same-origin`。
`same-origin`是此流程的安全必要條件：canonical same-origin form POST必須產生exact public `Origin`供Gateway拒絕
CSRF；後續跨origin導向LINE仍不得傳送`Referer`。不得改成接受`Origin: null`或移除Origin驗證。
Production CSP固定`default-src 'none'`、`script-src 'self'`（禁止inline/eval）、exact Keycloak
`connect-src`、`style-src 'self' 'unsafe-inline'`、`img-src 'self' data:`、`font-src 'self'`、
`worker-src 'none'`、`frame-src 'none'`、`object-src 'none'`、
`base-uri 'none'`、`frame-ancestors 'none'`與`form-action 'self' https://access.line.me`。所有套用此dedicated CSP的
Vite dev/preview一律關閉HMR/Fast Refresh，不加inline或ws例外。Callback pre-React coordinator必須先將
一次讀取的bounded browser-serialized `window.location.href`原樣收入request-local variable、同步clean URL，
再不經decode/re-encode交oidc-client做驗證/交換；query中的
code/state不得進asset Referer、history殘留或普通log。

Confirm必須是Bearer-authenticated same-origin explicit POST，不接受client-controlledIdentity/binding/nonce/
expiry/URL；session保存unique handoff digest防cross-user replay。redirect使用最大60秒flow-bound HttpOnly
ticket，top-level same-origin form只送fixed intent + flow ID。Gateway先validate/precompute fixed URL，Product
transaction再把exact session `redirect_committed_at`由NULL轉一次，才回fixed
`https://access.line.me/dialog/bot/accountLink` 303。Commit marker不代表delivery/LINE acceptance；只有signed
webhook是proof。standard percent encoding、no-store/no-referrer與fixed scheme/host/path封住CRLF/open
redirect；Origin/Fetch/form/cookie/flow未完整驗證前不得DB mutation或Set-Cookie，避免CSRF cookie-clearing DoS。
敏感account-links prefix只接受正式method/path pair；trailing slash、percent-encoded alias與框架auto-307
一律sanitized 404/no Location，HEAD/OPTIONS/其他method一律sanitized 405，全部無DB/cookie mutation。

Row lock與terminal lifecycle保證one-time；exact duplicate只能idempotent返回既有Link，不重複Event。
other-user subject、disabled/revoked Link、expired/inactive state與different-subject replay一律fail closed。
destination mismatch不得使session terminal，避免另一合法channel以已知nonce取消challenge。

Inbound adapter route固定為`POST /api/v1/integrations/line/{binding_id}/webhook`，必須先以path中的
untrusted Product `binding_id`解析唯一`PROVISIONING`或`ACTIVE` binding與same-Tenant
`channel_secret_ref`／`channel_access_token_ref`；禁止以尚未驗證body中的`destination`選Tenant或secret。request body以256 KiB
硬上限stream讀取，在decode / parse / normalize前對exact raw bytes計算HMAC-SHA256並Base64，比對使用
constant-time primitive。signature通過後才允許strict UTF-8 / JSON parse；destination必須等於resolved
binding，events最多50筆。duplicate signature與non-canonical Base64、JSON duplicate key與NaN/Infinity
一律拒絕；整份payload須先完成strict validation與typed mapping，才可執行第一筆Product mutation。
兩筆Referenced Secret必須distinct，並分別是same-Tenant `ACTIVE LINE_CHANNEL_SECRET`與
`ACTIVE LINE_CHANNEL_ACCESS_TOKEN`；不得把Access Token當作HMAC key。Resolver的Binding / Secret row lock持有到
HMAC完成後才釋放；`PROVISIONING` activation另起transaction後，必須鎖current binding／兩筆current Secret、重讀
current Channel Secret並對同一raw body／signature重驗HMAC，才可commit ACTIVE，避免兩段transaction間的
rotate／revoke／ref-change TOCTOU。後續JSON parse與一般Product completion不跨resolver transaction。同步DB / SecretStore / Product service不得
阻塞public ASGI event loop。

missing/invalid signature、oversize、malformed signed payload與inactive/unresolvable binding都採bounded公開
錯誤；普通Log、Event、trace與error response不得保存或回顯raw body/signature、nonce、LINE subject、
destination、reply token、webhook ID、credential或raw exception。IP allowlist、Content-Type或SDK parser均
不能取代exact-byte HMAC。

## 3. Permission Denied

```text
Decision = DENIED
→ permission.denied Event / Audit
→ deterministic Alert Rule（符合條件時）
→ optional Alert / Notification
```

所有正式 Denied 都有 Event / Audit；高敏感资料或短时间重复 Denied 才依 Rule 升级 Alert。`DENIED` 不属于 Knowledge Gap。

KnowledgeBase-scoped Query必須在Runtime前區分 `NOT_FOUND / DENIED / AUTHORIZED`。same-Tenant
active KnowledgeBase存在，但current active Membership / Department / Role沒有任何matching base或
active-document READ grant時是 `DENIED`；不得因READY allowlist同樣為空而降級成 `NO_SOURCE`。
後續public Query layer建立bounded `permission.denied`，不得把question、retrieved text、title、
Runtime ID或technical detail放入Event。`NOT_FOUND / cross-Tenant`不建立可作存在性oracle的Denied
detail。

對指定 Knowledge Document / Version 的 metadata / status read，ACL denied 與不存在、跨 Tenant、
inactive 或 parent 不符使用相同公開 404，避免形成 resource-existence oracle；只有確實存在於
caller Tenant、但 current Knowledge READ ACL 拒絕的資源建立 `permission.denied`。Event 不得
複製文件 title、filename、內容、technical failure、Runtime ID 或 Secret。

Manual Upload creator cleanup 只以 Product DB 重新核對 active Tenant / User / Membership 與
`Document.created_by_membership_id`，不信任 context role name、Dify ownership、token scope 或
ACL metadata。非 creator 與不存在 / cross-Tenant / wrong-parent / non-upload target 使用相同
404；真實 same-Tenant creator authorization refusal 建立 bounded `permission.denied`。cleanup
worker 與 ingestion worker 分離，後者的 authoritative Original mount 永遠維持 read-only。

## 4. Answer / Issue 分類

正式 Answer Status：

```text
ANSWERED
PARTIAL
UNVERIFIED
NO_SOURCE
TOOL_FAILED
DENIED
UNANSWERED
```

`NO_SOURCE` 表示缺少可用企业来源；`TOOL_FAILED` 是技术 / Connector 问题；`DENIED` 是权限 / 安全事件。三者不混用。

## 5. 外部模型與資料保護

外部模型当前产品能力基线采用 BYOK：

```text
Request
→ Permission
→ Retrieval / Tool
→ Context Permission Filter
→ Data Protection Policy Hook
→ Approved Model Endpoint / Optional Router
→ Output Guard
→ User
```

`STANDARD` 可使用 pass-through Data Protection Hook；Local DLP、PII Detection、Classification、Mask / Redact、第三方 DLP 依 Roadmap 加入。

Provider Trust 与 User Access 分离。SaaS 后续若提供 Platform-managed Model Credential，也不得绕过 Tenant Permission、Context Filter、Usage Attribution 与 Secret Boundary。

Enterprise Knowledge的`DENIED`與authorized empty retrieval均不得呼叫Answer Workflow。Model call
必須在Product DB transaction外執行；回傳後使用新snapshot重算current PermissionScope並重驗模型
選取Evidence的READY mapping、active version、segment、locator與content hash。Race期間ACL / Membership
失效必須轉為`DENIED`；stale mapping / evidence不得產生Citation或標為`ANSWERED / PARTIAL`。

Dify Answer Workflow必須透過Tenant-scoped Product `answer_runtime_binding`與獨立App Service API
token呼叫；不得重用Knowledge Dataset token。傳給Dify的`user`不可包含AI Box Tenant / User /
Membership / Conversation stable identity，也不能成為authorization input。DSL import、publish、
Provider credential與App token issuance只允許在受控bootstrap/operator path，不進一般Query。

## 6. Action / Approval

UX 可使用 `L0_READ / L1_DRAFT / L2_APPROVAL / L3_AUTO_EXECUTE`；正式后端以 `effect / initiation / approval_mode / risk_level` 判断。

目前 Approval Mode：

```text
NONE
USER_CONFIRM
ROLE_APPROVAL
TWO_PERSON
```

`MANAGER_APPROVAL`仍為Future。`TWO_PERSON`只允許對應Domain／operation manifest明確批准的封閉範圍，兩名有效approver須彼此不同、不得是requester，Service Account／Agent／LLM不能填Human approval slot。enum存在不授權尚未實作的管理或Customer-local recovery能力；正式名稱是`TWO_PERSON`，不另建`TWO_PERSON_APPROVAL`。

付款、薪资修改、大量删除与其他高财务 / 不可逆动作采用强安全预设；AI 只能提供 Draft、说明与建议。

## 7. Conversation Visibility

默认：

- Employee：查看自己的完整对话。
- Department Manager：默认看统计、趋势与 Gap，不自动取得部属完整聊天。
- Auditor / Compliance：依授权查看完整内容与 Security Event。
- IT Admin：管理系统，不因角色自动取得业务明文。
- Tenant Admin：完整内容可见性由 Tenant Policy 控制。
- Vendor Support / Operations：一般 Platform / Fleet 权限不自动取得客户业务明文。

查看他人完整 Conversation 必须 Audit。SaaS 平台 Staff 即使拥有基础设施管理权限，也不能把该权限当作 Customer Content Permission。

目前 Sprint 2 schema 只建立 `OWNER_ONLY` Conversation。Message 與 Historical Citation child
relation 必須在資料庫層綁定相同 Tenant；User Message 必須有 same-Tenant Membership，Assistant
Message 不得偽造 Membership actor。`OWNER_ONLY` 的 User Message 必須匹配 Conversation owner；
Citation optional Source 必須匹配 cited Document。Citation snapshot 不保存 retrieved chunk text、
Runtime ID、Secret 或 raw provider payload。

Public Query request不可自行指定Tenant、Membership、Channel、Runtime / Dataset / Workflow、Provider
或Citation locator。Conversation不存在、Cross-Tenant、non-owner或不可append時使用uniform 404。
History只允許current Tenant / owner讀取；ordinal pagination必須bounded。`DENIED` Assistant finalize
要在同一Product transaction建立`permission.denied` Event，但Event不保存問題原文、Evidence text、
Prompt、Runtime ID、raw provider payload或raw error。

## 8. Knowledge ACL

支持：

```text
TENANT_WIDE
DEPARTMENT
ROLE
SELECTED_USERS
PRIVATE_TO_CREATOR
```

新 Knowledge Base 未明确设置权限时默认 `PRIVATE_TO_CREATOR`。

External Source 若可可靠取得 ACL，可映射 / 继承；无法可靠映射时不得扩大可见范围。ACL Entry 也必须 Tenant-safe。

## 9. Secret / Credential

> DEMO-NAS 資料區 ACL 修訂候選（2026-09-30，REVIEW_REQUIRED）：既有 Dedicated NAS Source 的
> versioned Product policy 只接受 same-Tenant active MEMBERSHIP/DEPARTMENT/ROLE，mutations 每次重驗
> Tenant Admin 與 expected version。首次 legacy 全區取代必須明確指定，不能用 creator 形狀推論。
> ACTIVE 只授權當前 SOURCE_POLICY_MANAGED provenance 與 ACTIVE document grant；REVOKED deny，
> 兩者均不得 KB fallback／union unmanaged grant。同步與 activation 鎖同 Source，交易 rollback 不可
> 短暫擴權；外部模型前及持久化前仍走既有 current PermissionScope 二次驗證。詳細契約見
> KNOWLEDGE_SOURCE_CONNECTORS.md；不變更其他 Source、一般 ACL、SecretStore 或 LINE。

- Secret 统一通过 SecretStore Interface 管理。
- Application 只保存 `secret_id / credential_ref`。
- Secret 默认不可 Reveal。
- 支持 Replace / Rotate / Revoke / Expire。
- Secret 不进一般 Log、Error、Prompt、Workflow JSON、Git 或普通 Telemetry。
- 只有 Domain Policy 明確列為可匯出的 secret class，Secret Export 才可使用獨立 Permission、Re-auth / MFA、
  加密封裝與 Audit；不存在通用「可匯出所有 Secret」權限。
一般維運角色不自動取得Customer Secret的read、reveal或export權限。

Knowledge Runtime Binding 的 `credential_ref` 必須由 Database composite relation 指向同 Tenant
Secret record。Dify Dataset Service token 即使在 upstream 具 workspace / tenant scope，也只作
backend Runtime credential，不作 AI Box ACL；token plaintext 與 Console bootstrap session 不得進
Queue payload、Event、普通 Log / Error、API response 或前端。

Answer Runtime Binding 的App token `credential_ref`也必須由Database composite relation指向同
Tenant Secret record，且和Dataset token分離。App token只授權Dify App Service API，不代表
Model Provider Trust、AI Box User Permission或Knowledge ACL。

SaaS Shared Secret Backend / KMS 必须有 Tenant-scoped Key / Policy Boundary；平台 Staff 的一般 Operations 权限不自动取得 Secret Export / Recovery 权限。

详见 `docs/SECRETS_CREDENTIAL_POLICY.md`。

### Google Drive OAuth consent

`PUBLIC_GOOGLE_OAUTH_ACCEPTANCE_V1` 只允許目前已登入的 Tenant Admin 從 AI Box 啟動 Google consent。
start 與 finalize 都必須以目前 Bearer 驗證 active membership 與同 Tenant authority；Google callback 不會攜帶
目前 OIDC Bearer，且不得因此新增 server login session。callback／finalize 都不得信任 client 傳入的 Tenant、
Knowledge Base、Source、cursor、generation 或 credential reference。redirect URI 必須由 canonical public origin
形成並與部署 allowlist 完全匹配。

OAuth state 是 SecretStore 內加密、一次性、可消耗的短期紀錄，且綁定 host-only、HttpOnly、Secure、
SameSite=Lax 的 browser nonce：

```text
OAUTH_STATE_MAX_AGE_SECONDS = 600
```

```text
CALLBACK_PRODUCT_MUTATION = FORBIDDEN
FINALIZE_AUTHORITY = CURRENT_OIDC_BEARER_PLUS_FLOW_IDENTITY_REVALIDATION
PUBLIC_OAUTH_FINALIZE = POST /api/v1/knowledge-sources/google-drive/oauth/finalize
```

callback 只能以 one-time state／browser binding 驗證 provider response，使用官方 `google-auth-oauthlib` 完成 exchange，
並將 staged credential 加密寫回 existing SecretStore flow record；不能 create Source、rotate final credential 或改
folder／cursor／generation。result page 再以目前 Bearer 對 finalize 發 empty body；finalize 重新 resolve AI Box Identity
Context 並核對 flow 綁定 Tenant／User／Membership、active membership、Tenant Admin、flow phase／TTL／未消耗狀態，
才可呼叫既有 Product create／reauthorize transaction。

過期、replay、nonce 不匹配、目前 Bearer 無效、membership／Tenant Admin 權限撤銷或 flow identity 不匹配時一律
fail closed，且不得覆寫既有有效 credential。Google authorization code、raw OAuth credential、refresh token、client
secret 與 provider payload 不得送回 Web、放入 URL fragment、一般 log、Event、Audit、Prompt 或 job payload。

OAuth application client secret 的唯一 operator input authority 是 root-only deployment config；Google 官方
authorized-user credential contract 所需的 `client_secret` derived copy，只能存在同 Tenant 加密 SecretStore record。
authorized-user credential 只由 SecretStore保管並以 `credential_ref` 使用；application secret與derived copy都不得
出現在Web、一般log、Event、Audit、job payload或其他service environment。重新授權只replace credential，不得由
callback修改既有Source folder、cursor、generation或last known good evidence；後續sync仍依既有Product authority執行。

```text
OAUTH_APPLICATION_SECRET_INPUT_AUTHORITY = ROOT_ONLY_DEPLOYMENT_CONFIG
AUTHORIZED_USER_CREDENTIAL_CUSTODY = AI_BOX_SECRETSTORE_ONLY
AUTHORIZED_USER_CLIENT_SECRET_DERIVED_COPY = TENANT_SECRETSTORE_ENCRYPTED_ONLY
OAUTH_APPLICATION_SECRET_WEB_LOG_EVENT_JOB_OUTPUT = FORBIDDEN
```

## 10. Vendor / Staff Access

任何外部維運都需明確授權、最小權限與Audit，不能繞過Customer Data Plane的Tenant、ACL或Secret邊界。私有管理平台實作不屬本候選；它不是Core功能、Backup／Recovery或Export的線上前置。

## 11. 網路與基礎設施

- 客户 Web / API 使用 HTTPS。
- PVE、Database、Broker、SSH、Runtime Admin 等管理面不直接暴露 Public Internet 作为标准做法。
- Customer Service Plane、Management Plane、Vendor / SaaS Operations Plane 保持权限边界。
- Snapshot 不等于正式 Backup。
- Shared SaaS Database / Broker / Search / Object Storage 只开放给必要内部 Service / Management Network。

## 12. Future / Reserved SaaS Security Gate

本節不構成目前 Requirement。Future SaaS 若重新通過 Specification Review，在宣稱 Ready 前至少必须有可验证证据：

```text
Tenant isolation across every shared data/runtime layer
Cross-tenant negative integration tests
Tenant-scoped secret / KMS boundary
Tenant-scoped backup / restore / export / purge
Staff production-access RBAC / audit / break-glass
Shared dependency rate / capacity protection
Noisy-neighbor protection
Incident affected-tenant / partition identification
Third-party hosting / multi-tenant license review
```

Billing、Trial、完整 Staff Portal、完整 SIEM、WORM 等可依 Roadmap 后续产品化；Tenant Isolation、Production Access、Secret Boundary、Backup / Restore 与 Offboarding 安全不能因为这些后段功能尚未完成而省略。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 secret boundary

V2 Provider token 與 raw nonce 不得進普通 Product state、Event、Audit、log、錯誤或 browser-readable storage。purpose-bound encrypted subject、handoff、browser與redirect capability不可互換；每次 inspect／confirm／completion仍重驗現行 Tenant、Membership、binding與 lifecycle。
