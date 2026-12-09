# Identity / Membership / Channel Mapping Model

本文件定義 AI Box 客戶端 `User`、`Tenant Membership`、`Identity Link`、Channel Identity 與 Authentication Assurance 的正式長期模型。它不代表所有登入 Provider / Channel 都是 Enterprise Knowledge v1 的必做項目；Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、Hero / Sellable Gate 與 `docs/ROADMAP.md` 為準。

目前正式交付模式为 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。兩種模式共用 Stable User / Membership / Identity Link Contract；SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. 核心原則

AI Box `user_id` 是穩定的人員身分。

```text
AI Box User
├─ Tenant Membership
│  ├─ Department
│  ├─ Role
│  └─ Permission / Scope
└─ Identity Links
   ├─ LOCAL / KEYCLOAK
   ├─ GOOGLE_OIDC
   ├─ MICROSOFT_ENTRA
   ├─ LINE
   ├─ TELEGRAM
   ├─ EMAIL
   └─ GENERIC_OIDC / SAML
```

Email、Google Subject、Microsoft Object ID、LINE User ID、Telegram User ID 等第三方值不得直接作永久 `user_id`。

外部 Identity / Channel 只证明「这是谁」；Tenant Access、Role、Knowledge ACL、Tool / Connector / Action Permission 由 AI Box Membership / Policy 决定。

## 2. User

建议至少：

```text
user_id
primary_display_name
status
created_at
updated_at
```

员工离职、停权或外部帐号变更后，Conversation、Audit、Action、Knowledge Contribution 等历史仍以原 `user_id` 保持关联。

## 3. Tenant Membership

```text
User
→ Tenant Membership
  → tenant_id
  → membership_status
  → department_id
  → role bindings
```

Department / Role / Permission 与 Membership 关联，不直接绑第三方登入帐号。

同一 `user_id` 可对不同 Tenant 有不同 Membership。单 Tenant UI 可以先简化 Tenant Selection；SaaS 或集团环境出现多个 Active Membership 时，必须显式选择 Tenant / Context，不能自动猜测。

停用 Membership 后，所有 Identity Link / Channel 对该 Tenant 的 Access 立即失效。

## 4. Identity Link

建议：

```text
identity_link_id
user_id
provider
issuer
provider_subject
provider_tenant_or_org_id
assurance_capability
status
linked_at
revoked_at
metadata
```

`provider_subject` 优先使用 Provider 稳定且不可任意修改的识别；Email 只作属性 / 查找线索。

Identity Link 全局映射到 User；Tenant 权限仍由 Membership 决定。因此同一个外部帐号拥有多个 Tenant Membership 时，不得因登入成功自动获得所有 Tenant 资源。

## 5. Hero Demo / Enterprise Knowledge v1

Release Minimum：

```text
Keycloak Web Authentication Runtime
→ verified subject
→ AI Box Identity Link
→ user_id
→ Tenant Membership
→ Role / Department / Knowledge ACL
```

以及：

```text
LINE User
→ short-lived one-time Linking Token
→ AI Box Web Login
→ confirm link
→ LINE Identity Link
→ same AI Box user_id / Membership / ACL
```

Hero Demo / Sellable v1 不要求 Google Workspace Federation、Microsoft Entra Federation、SAML、SCIM 或完整 MFA 管理 UI 才能通过 Acceptance。

Keycloak 可保留这些成熟能力；是否启用由 Release / Customer Requirement 决定。

## 6. LINE Account Linking

- 採用LINE Messaging API official Account Link，不自建LINE account ownership proof。
- LINE official link token短效、一次性且不持久化；AI Box另以安全亂數產生raw nonce，只保存其
  SHA-256 `nonce_digest`；Web handoff同一session另保存不可逆`handoff_digest`與non-secret
  `redirect_committed_at` authorization marker。
- `line_channel_bindings`保存Tenant-scoped LINE Provider / Channel / bot destination mapping與同Tenant
  SecretStore references；LINE Provider是LINE user ID的issuer scope。
- Link session保存從authenticated context複製的exact Membership / User pair，DB composite relation
  同時證明Membership owner與terminal Identity Link owner一致；User ID不可由client指定。
- Public webhook先以path Product `binding_id`解析exact ACTIVE binding、Tenant與`ACTIVE LINE_CHANNEL_SECRET`，
  對exact raw body完成signature verification後，destination只作pre-resolved binding一致性確認；
  `accountLink.result = ok`且nonce仍未過期/PENDING，才可建立既有`identity_links` row。
- raw nonce、link token、raw provider webhook/message envelope與reply token不得進Product table / Event /普通Log。
  LINE Hero query通過exact raw-body signature、既有Identity Link與Membership驗證後，normalized verified question
  可依Conversation policy保存為`Message(channel=LINE)`；raw provider envelope與LINE user ID不得進Conversation state。
- Tenant authority是signature-verified LINE channel binding；LINE user ID不是Tenant selector。verified Tenant內必須
  exactly one ACTIVE Knowledge Base，zero or multiple時fail closed，不得猜測或跨Tenant查詢。
- Outbound credential只能沿`channel_access_token_ref`讀取same-Tenant SecretStore內`ACTIVE`
  `LINE_CHANNEL_ACCESS_TOKEN`；Channel Secret與Access Token必須為不同refs，Channel Secret不得用於outbound，
  plaintext不得進Product state／Event／Audit／普通Log。
- Product service使用32-byte CSPRNG URL-safe Base64 nonce與最多五分鐘Product completion expiry；Web
  handoff依trusted provider deadline保留bounded webhook grace。raw secret persistence只允許SHA-256
  `nonce_digest` / `handoff_digest`，另可保存non-secret `redirect_committed_at` authorization marker；raw
  nonce只在redacted challenge result回傳一次。
- official link token依`docs/IDENTITY_CHANNEL_MODEL.md`，只由signature-verified 1:1 LINE
  exact指令`連結帳號`取得，並只封入server-minted AEAD handoff；每次issuance前的bounded cleanup不得早於
  `expires_at + 5 seconds`；
  browser只接觸URI fragment中的opaque ciphertext並於pre-React立即清除；跨Keycloak只用SameSite=Strict
  HttpOnly短效cookie，OIDC state只存fixed enum + non-secret flow ID。raw token、capsule plaintext與nonce不得進
  OIDC state或browser-readable storage；redirect ticket止於trusted provider deadline前30秒，Product completion
  session另保留至少60秒signed-webhook grace且總長仍受五分鐘Product上限。
- authenticated explicit confirm把unique `handoff_digest`與nonce digest寫入同一session；top-level fixed-origin
  redirect以flow-bound HttpOnly ticket把`redirect_committed_at`只轉一次。相同handoff不得被不同Membership
  claim，未commit session不得完成；commit timestamp不是LINE acceptance proof。
- Database強制任何`PENDING` session必須有`handoff_digest`，使舊binary也無法在cutover後新增
  繞過redirect gate的live null-handoff row；歷史null terminal row仍可保留。
- `CONSUMED` duplicate只有exact destination / Provider issuer / subject / User / Identity Link全部一致時才
  idempotent；other-user、disabled link與different subject禁止silent rebind。`REVOKED`只可經fresh
  signature-verified `連結帳號`、authenticated explicit confirm及exact durable lifecycle chain完成受限
  same-user rebind，並原地恢復同一IdentityLink；不得建立新row或修改Membership／Role／ACL。
- failed account-link event沒有trusted source，只能把exact pending nonce session轉`FAILED`；unknown或
  destination mismatch不得修改其他session。
- Link / Revoke / Rebind 需 Audit；本輪只允許目前authenticated user自助撤銷自己的Link。
- 解除與same-user rebind以目前User／Tenant／Membership、唯一stable LINE IdentityLink及exact durable
  `identity.linked → identity.link_revoked → identity.link_rebound`交替chain證明；ephemeral Account Link
  session不得作ownership authority。若同一IdentityLink存在其他Tenant的durable authority必須fail closed；
  `DISABLED`、other-user、different Membership／binding不得rebind。
- Tenant Admin / authorized admin 代撤销 Link 不在本輪live slice。
- 不以人工贴 LINE User ID 作主要绑定流程。
- Membership `DISABLED` 后既有 LINE Link 不得取得 Tenant Access。

Schema foundation固定為：

```text
line_channel_bindings
line_account_link_sessions
```

`line_account_link_sessions`可保存hand-off random identifier的lowercase SHA-256 digest與one-time redirect
authorization commit timestamp；兩者仍屬bounded ephemeral security metadata，不保存official link token、
encrypted capsule/ticket或raw nonce，也不建立第三套Identity state。Customer Export排除整張ephemeral
session；DR restore必須expire PENDING並等待305秒replay fence。
Cross-deployment activation若沿用canonical origin與Source可接受的handoff key亦須cutover + 305秒fence；
只有不同origin/AAD或Target在lookup前拒絕全部Source key material才可免等待。

LINE User ID 只作 Identity Mapping，不作 `user_id`。

## 7. Identity Providers

后续按客户需求可接：

- Google OIDC / Google Workspace
- Microsoft Entra ID / Microsoft 365
- Generic OIDC
- SAML 2.0
- LDAP / AD
- SCIM
- Teams / Entra Identity
- Telegram
- Email Channel Identity

所有 Provider 沿用相同 `Identity Link → user_id → Membership` 模型，不能各自建立新的 Permission Authority。

## 8. Email / Teams

Email `From` 不单独视为高可信企业身份。Graph / Workspace API 可提供较可靠组织 Identity；单纯 MIME `From` 属较低可信。

Teams 若能可靠取得 Entra Claims，映射既有 Microsoft Identity Link，不另建永久 User。

## 9. Authentication Assurance

长期保留：

```text
LOW
STANDARD
HIGH
```

典型：安全绑定 LINE = `STANDARD`；Web 依据 Authentication Runtime / MFA 状态映射；一般 Email Sender = `LOW`；可信 MFA / Upstream Assurance 可达 `HIGH`。

Policy 可指定 `minimum_assurance`。Assurance 不足时要求 Web Re-auth / MFA Step-up，不让低可信 Channel 自行提升权限。

## 10. Membership Lifecycle

至少：

```text
INVITED
ACTIVE
SUSPENDED
DISABLED
```

离职、停权与终止 Tenant Access 优先使用 `DISABLED`，停止 Access 同时保留必要历史关联。

若 Retention / Legal / Customer-requested Data Lifecycle 需要 `DELETED` 或 Physical Purge，走受控 Delete / Retention Policy；不得用一般 Membership Delete 破坏 Audit / Evidence Reference。

Identity Link 可保留历史 Mapping，但标记 `REVOKED / DISABLED`。

## 11. Schema Direction

长期可包含：

```text
users
tenant_memberships
departments
roles
membership_roles
identity_links
identity_link_events
authentication_events
step_up_sessions
invitations
```

实际 Sprint Schema 以 `docs/DEVELOPMENT_SPRINT_PLAN.md` 为准。

## 12. Future / Reserved SaaS Identity Boundary

本節不構成目前 Requirement。Future SaaS 若重新通過 Review，身份实现可以采用 Shared Identity Runtime、Realm / Organization Partition，或 per-tenant Dedicated Identity Runtime；选择取决于 Isolation、运维和实际 Provider 能力，不把其中一种拓扑写死进 Product Contract。

SaaS Ready 前至少验证：

```text
Identity subject cannot grant tenant access by itself
multiple memberships require explicit tenant context
membership disable terminates tenant access
invitation / membership creation is tenant-scoped
staff identity is separated from customer identity
cross-tenant admin is restricted to explicit platform permissions
login / link / revoke / tenant-switch audit
```

Self-signup / Trial、Domain Auto-join、SCIM、复杂 Cross-tenant Enterprise Admin 可按 Packaging / Roadmap 后续增加；这些功能尚未完成不代表 SaaS 本身是 Future Reserved。

## 13. 正式決策

1. AI Box `user_id` 是稳定人员身份。
2. Tenant Permission 由 Membership / Role / ACL 决定。
3. 第三方登入 / Channel 通过 Identity Link 映射 User，不直接授权。
4. Hero Demo 先完成 Keycloak Web Authentication + LINE Account Linking；Enterprise Knowledge Core 以 Web Authentication 為基礎，LINE Account Linking 僅在加購時納入交付。
5. Google / Microsoft / SAML / SCIM 等 Provider 能力按需求进入，不阻塞 Enterprise Knowledge v1。
6. Identity 与 Authentication Assurance 分离；高风险能力可要求 Step-up / HIGH Assurance。
7. Membership 停用后所有登入 / Channel Access 对该 Tenant 失效。
8. 目前 Cloud Private / On-site 共用 User / Membership / Identity Link Contract；Future SaaS 若通過新 Review，也不得改變該 Contract。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE Account Link V2 reference

V2 仍以 official Account Link completion 作帳號所有權證明。長效 Product intent、短效 Provider token與正式 IdentityLink是三個不同生命週期；redirect或 Product confirm都不得冒充 official signed completion。
