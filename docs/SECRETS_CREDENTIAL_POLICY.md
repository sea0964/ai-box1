# Secrets / Credential Management Policy

本文件定義 AI Box 對 Secret、Credential、Token、Private Key 的統一管理語意，適用目前兩種正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；未來啟動不得放寬本 Secret boundary。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。完整 Recovery Escrow / Vendor KMS / Fleet Credential Platform 不阻塞 Hero Demo / Enterprise Knowledge v1；目前 Release 只實作已啟用能力需要的安全 Secret Path。

## 1. SecretStore

所有敏感 Credential 透過統一 `SecretStore Interface` 管理。

Application / Connector / Workflow / Provider Configuration 只保存：

```text
secret_id
credential_ref
```

不得直接保存 Secret 明文。

Dedicated v1 預設：

```text
SecretStore Interface
└─ Local Encrypted Store
```

SaaS Delivery Track 可使用 Managed KMS / Key Vault backed Store，但必须保持相同 SecretStore Contract 与 Tenant Boundary。

Future Adapter 可包含 Vault / OpenBao、AWS Secrets Manager / KMS、Azure Key Vault、Google Secret Manager / KMS、TPM / HSM。

## 2. Encryption Model

Local Encrypted Store 使用成熟 crypto library，採 Envelope Encryption 類模型：

```text
Secret Plaintext
→ DEK
→ Ciphertext

DEK
→ Tenant / Deployment KEK
→ Wrapped DEK
```

AI Box 不自行設計密碼學演算法。

Database 可以保存：

```text
ciphertext
nonce / algorithm metadata
wrapped_dek
key_ref
key_version
```

Master / KEK / Recovery Material 不得與 Ciphertext 以同一普通資料表明文保存。

### 2.1 MasterKeyProvider 邊界

Local Encrypted Store 必須經過可替換 `MasterKeyProvider` / Key Material Provider 取得 Master / KEK，不把 Key Material Source 寫死在 Secret Table 或 Connector Code。

可接受方向：

- Development：高熵 Key 由本機環境 / Development Secret Injection 提供。
- Cloud Private / On-site：受限權限 Host Secret File、OS / Container Secret Injection、Customer KMS / Key Vault 或等價 Provider。
- SaaS：Managed KMS / Key Vault / HSM 類 Provider，具 Tenant-scoped Key Reference / IAM Boundary。

Development `.env` 只作開發 Secret Injection；不得把正式 Production Recovery 定義成「備份 `.env` 即可」。

正式資料模型保存 `key_ref / key_version` 等 Metadata；不得保存可直接解密全部 Secret 的 Plaintext Master Key。

### 2.2 SaaS Key Isolation

SaaS 共享 Infrastructure 時至少要求：

- Secret Record 帶正式 `tenant_id`。
- Read / Replace / Rotate / Revoke 必須使用已驗證 Tenant Context。
- Wrapped DEK 的认证資料 / Key Policy 能阻止跨 Tenant 解密。
- Support / Billing / Fleet 權限不自動取得 Secret Read / Export。
- Tenant Key Rotation / Offboarding 不要求解密或改寫其他 Tenant Secret。
- KMS / Key Vault Restore 能重建正確 Tenant → Key Reference Mapping。

## 3. Recoverability

使用 Local Encrypted Store 的 Deployment 在相對應 Sellable / Delivery Gate 前必須存在可驗證的 Master / KEK Recovery Path。可以先是受控人工 Recovery / Rebind，不要求完整 Vendor Escrow Automation，但 Restore Test 必須證明：

```text
restored ciphertext
+
restored / rebound key material
→ Known Test Secret decrypts correctly
```

若 Key Material 遺失且沒有 Recovery Path，Database Backup 即使成功也不能宣告 SecretStore 可恢復或 Backup `PROTECTED`。

SaaS Tenant-scoped Restore 還要證明錯誤 Tenant / Key Reference 無法解密該 Tenant Secret。

## 4. Secret 類型

可能包含：

- Model API Key。
- Dify Dataset Service API token / Runtime credential。
- Dify Answer Workflow App Service API token。
- Google Drive OAuth / Service Credential。
- LINE Credential。
- NAS / SMB Credential。
- Database / ERP / CRM Credential（進入產品後）。
- SMTP / Email Credential（進入產品後）。
- Backup Target Credential。
- SSO Client Secret。
- Webhook Secret。
- Fleet / Remote Maintenance Credential（後續）。
- SaaS Infrastructure / KMS Credential（SaaS Delivery Track）。

不同 Security Domain 的 Credential 不應共用同一個超權限 Principal。

## 5. Secret Lifecycle

Domain 正式產品化後至少保留：

```text
Create
Replace
Rotate
Revoke
Expire
Disable
Delete
```

Sprint 0 只需完成 Release Gate 明確要求的 Store / Read / Replace 基礎與安全驗證；完整 Lifecycle UI / Automation 依 Roadmap 逐步加入。

Secret 建立後預設不可透過一般管理 UI 再次 Reveal；Application Runtime 只能在授權 Backend Path 受控取得。遺失時使用 Replace / Rotate。

Lifecycle Change 建立必要 Event / Audit。

## 6. Permission Separation

長期 Permission 可包含：

```text
APP_RUNTIME_ACCESS
SECRET_ADMIN
SECRET_EXPORT
RECOVERY_ESCROW_USE
```

Tenant Admin、Vendor Support、Fleet Admin、Remote Shell、SaaS Operations 不因管理角色自動取得 `SECRET_EXPORT / RECOVERY_ESCROW_USE`。

## 7. Security Domain Separation

Credential / 權限域至少分離：

```text
SecretStore Runtime Credential
Backup Target Credential
Recovery Escrow Credential
Fleet Device Credential
Remote Shell Credential
Customer Cloud Credential
SaaS KMS / Infrastructure Credential
```

只有目前 Release / Delivery 實際啟用的 Domain 需要建立對應 Credential；未來 Domain 不提前建立 Runtime / UI。

## 8. Runtime Secret Injection

Secret 只在 Backend / Runtime 實際呼叫外部服務時受控取得。

Knowledge Runtime Binding 只保存 `credential_ref`。Dify 1.17.0 Dataset Service token
實際為 workspace / tenant scoped backend credential；即使 Product binding 指向單一
KnowledgeBase / Dataset，也不得把 token scope 解讀成 AI Box ACL。Binding-to-secret 必須
由 Database composite relation 保證同 Tenant，worker 只在 adapter construction 時讀取
plaintext。

第一個 Dify Dataset Service token 的 exact-version Console bootstrap credential 只作受控
installer input；不得複製到 Runtime Binding、Queue payload 或一般 Runtime config。已有
SecretStore token 後，dataset / metadata provisioning 優先使用正式 Service API。

Answer Runtime Binding另保存App Service API token的同Tenant `credential_ref`，secret type固定為
`DIFY_ANSWER_APP_SERVICE_TOKEN`，不得重用Dataset token或其credential reference。App token由Dify
綁定特定App，不是Model Provider credential，也不是AI Box ACL。DSL
import、publish、Provider credential binding與App token issuance所需的Console session只作受控
bootstrap input，不可保存到Answer binding、Prompt、Workflow DSL、Message、Event或普通Log。
正式整合部署會在Product授權的`PROVISIONING` generation內建立或恢復exact App key，並把token直接保存為
同Tenant SecretStore record；客戶不登入Dify、不複製token。generation authorization Event只保存runtime、版本、
generation、DSL artifact與semantic digest。若Product已持有token，恢復時必須與remote唯一App key做constant-time
exact match；不相符、缺失或多筆時不得mint替代token。Dataset、Model Provider與Answer三種credential purpose不可互換。

Model Provider 的 Tenant Admin 設定入口只接受 write-only API Key；查詢 API 與 Web Console 不得回傳、
預填或持久化 plaintext。初次設定保存 `DIFY_MODEL_PROVIDER_CREDENTIAL`；輪換先保存同 Tenant
`DIFY_MODEL_PROVIDER_CREDENTIAL_CANDIDATE`。只有 dedicated model-provider admin worker 可取得
Dify Console bootstrap credential，並在候選值已完成 runtime validate／rebind／postcondition probe 後提升；
失敗不得覆蓋 last-known-good active secret。Gateway 僅可為安全狀態投影與保留既有 Key 的更新，在單一
request-local 記憶體範圍從 SecretStore 解密 Provider API Key；不得回傳、記錄、另行持久化或轉交該明文。
Web、一般 worker、Queue payload、Event 與普通 Log 均不得取得 Provider API Key；只有 dedicated
model-provider admin worker 可在執行 Runtime 綁定時取得 Provider API Key 與 Dify Console session material。

LINE Product binding使用`line_channel_bindings`，Channel Secret與Channel Access Token必須是兩個不同的
same-Tenant SecretStore references；`ACTIVE`前須完成受控direct validation。`line_account_link_sessions`
不得保存credential、official link token或raw nonce，只保存SHA-256 `nonce_digest`、可選的SHA-256
`handoff_digest`與one-time `redirect_committed_at`。Channel Secret只供
exact raw webhook body HMAC verification；Access Token只供backend Messaging API call，兩者都不作
AI Box Identity / Membership / ACL或Tenant authority。

Channel onboarding 只由 current-Tenant `TENANT_ADMIN` 的窄 PUT API 接受兩個 write-only plaintext；API 不接受
credential ref或Tenant／Provider／destination authority。Access Token 先透過 pinned official SDK 的 read-only bot-info
primitive驗證並取得canonical bot destination；只有成功後的Product transaction才重新驗Admin context、寫入兩筆
distinct same-Tenant `ACTIVE` SecretStore record與唯一`PROVISIONING` binding。任一失敗整筆rollback；status／response／
Audit／error／普通Log不得顯示plaintext、ref、hash、fragment或length。本切片不提供credential reveal／rotate／delete。

Account-Link handoff codec不讀Channel Secret或Channel Access Token。它只可使用injected
MasterKeyProvider的current / previous 32-byte key，經HKDF-SHA256以outbound handoff / browser / redirect三個
purpose分離後再交給AES-256-GCM；不得直接重用master key、credential plaintext或SecretStore record作key。
Provider須提供bounded immutable available-version snapshot，unknown version不得先觸發任意KMS lookup。
Handoff另以non-secret version→accept-until policy限制舊version lookup；305秒old-key grace不是全域retirement；
只要任何persistent SecretStore row仍引用舊version，
未完成與驗證rewrap就不得移除該provider key。official link token與raw nonce只在request-local decrypted
memory存在，不寫SecretStore、Product DB、cookie plaintext、response JSON、OIDC state或普通log；opaque
ciphertext cookie與route Location同樣按bearer-like value redaction。

Handoff startup必須在request外載入policy接受的最多8個master key並derive三種purpose key，
完整成功後才atomic publish immutable memory cache；公開bootstrap/inspect/cancel/confirm/redirect不得呼叫
KMS / `get_key`。known compromise不受305秒normal grace保護；maintenance必須先stop ingress /
disable所有node，remove/rotate/build/probe replacement後才重開。security-tightening build失敗不得使用
仍可開revoked version的舊snapshot；global key可只為受控SecretStore rewrap保留。
Restore/new node必須從未回滾的deployment security authority取得current handoff enabled/policy/
recovery fence / canonical positive int64 config generation / revoked exclusions的atomic bundle，不得使用Backup內舊policy；negative probe必須證明revoked input在
key lookup前被拒，不在Audit暴露version inventory。

Inbound LINE Webhook只能由path中的Product `binding_id`查得exact `PROVISIONING`或`ACTIVE` binding、Tenant與
`channel_secret_ref`後，使用該same-Tenant context呼叫SecretStore `read`。不得從unverified body的
`destination`、LINE user ID、event或header推導Tenant / secret；也不得掃描或逐一嘗試多個Channel Secret。
Resolver必須同時確認referenced Secret record為`ACTIVE LINE_CHANNEL_SECRET`，不得把
Channel Access Token或其他same-Tenant credential誤作HMAC key。
同時必須確認另一distinct ref是same-Tenant `ACTIVE LINE_CHANNEL_ACCESS_TOKEN`。`PROVISIONING`只有在exact HMAC、
strict body與destination全部通過後才可原子轉`ACTIVE`；該首筆request不處理message／account-link。
Resolver的Binding / Secret row lock須持有到exact raw-byte HMAC完成；transaction在UTF-8 / JSON parse與Product
completion前結束。`PROVISIONING` activation transaction須再鎖current binding與兩筆current Secret、重讀current
Channel Secret並對同一raw body／signature重驗HMAC後才可ACTIVE，以拒絕兩段transaction間的rotate／revoke／
ref-change TOCTOU。plaintext只保留於resolver/verifier request-local記憶體，
不得進response、Event、普通Log、trace、exception或重試payload。

不得：

- 傳到一般前端。
- 寫進普通 API Response。
- 寫入 Prompt / Workflow JSON 明文。
- 提交 Git。
- 寫入一般 Log / Error。

## 9. Redaction

至少遮罩：

```text
Authorization: Bearer ***
api_key=***
password=***
client_secret=***
refresh_token=***
private_key=***
recovery_key=***
```

Support / Error UI 不原樣顯示 Authorization Header、Connection String 或 Secret Payload。

## 10. Backup / Recovery

Backup 可以保存 Ciphertext、Wrapped DEK / Key Metadata，不保存 Plaintext Master / KEK / Recovery Key。

Key Material Backup / Escrow / Handover 與一般資料 Backup 分離，避免一份普通 Backup 同時帶齊全部解密材料。

Actual Restore Test的SecretStore recovery keyring必須獨立於ordinary backup與來源runtime `.env`保存；runner只接受
closed canonical、root/operator-owned 0400/0600 JSON，且key versions必須exact match backup manifest。Restore
不得從來源runtime讀取`SECRETSTORE_MASTER_KEY`或`SECRETSTORE_PREVIOUS_KEYS_JSON`，也不得把key material輸出到
stdout、result、Event或ordinary log。

使用 SecretStore 的 Release，Restore Test 必須驗證 Secret Recovery Path。SaaS 使用 Shared Backup / KMS 時仍保持 Tenant-scoped Recovery Boundary。

完整 Recovery 規則見 `docs/RECOVERY_ESCROW_POLICY.md`。

## 11. Secret Export

一般 Tenant Export 不含 Secret 明文。

正式 Secret Export 若未來啟用，至少需要：

- 獨立 Permission。
- Re-auth / MFA。
- 強風險提示。
- Audit。
- Encrypted Export Package。
- 解密 Key 與 File 分離。

某些 Provider Token 可只輸出 Metadata 並要求重新授權。

Sellable v1 不要求先完成通用 Secret Export Portal。

目前 Customer Data Export v1 只輸出 `secret_id / secret_type / status / key_version` 與必要 stable credential reference；明確排除 ciphertext、data nonce、wrapped DEK、wrap nonce、Master/KEK/recovery material。這些 recovery material 只可由 Backup / Restore 或未來獨立 Secret Export 安全流程處理，不得因一般 Export 已可下載而宣稱 Secret Recovery 已完成。

## 12. Credential Health

可使用：

```text
ACTIVE
EXPIRED
REVOKED
INVALID
EXPIRING_SOON
REAUTH_REQUIRED
UNKNOWN
```

這是 Credential Domain State，不與 Deployment / Instance Health Enum 混用。

Google Drive / Model / NAS 等 Sellable v1 Credential，以及另行採購並啟用的 LINE Credential，必須有可理解的 Failure / Reauth State。

## 13. Enterprise Knowledge v1

至少需要：

- Model Credential 安全保存。
- Google Drive Credential / Authorization State。
- LINE Credential（僅於該加購已採購並啟用時）。
- NAS / SMB Credential Reference。
- Backup Credential Reference。
- Secret Redaction。
- `MasterKeyProvider` / Key Material Provider 邊界。
- Backup / Restore 中的 SecretStore Recovery Path。

完整 Vendor Escrow、Fleet Device Credential、Remote Shell、Secret Export Portal 等不阻塞第一個收費產品能力。

## 14. Delivery Boundary

- Cloud Private / On-site v1：Local Encrypted Store 是預設實作，正式 Key Material 不與 PostgreSQL 同庫明文保存。
- SaaS：可沿用 Local Encrypted Store per Tenant / Partition 或採 Managed Secret/KMS Adapter，但須通過 Tenant Isolation、Backup / Restore、Key Rotation、Offboarding Evidence。
- 目前 Cloud Private / On-site 使用同一 `secret_id / credential_ref` Contract，避免 Connector 因部署模式分叉保存 Secret；Future SaaS 若通過新 Review 也必須延續此 Contract。

## 15. Dedicated v1 Restore Sentinel

Dedicated v1的Actual Restore Test只可解密固定`RESTORE_TEST_SENTINEL`，不得挑選任意Customer credential作
restore probe。Probe expected value與Master / previous keyring皆是ordinary backup之外的root-owned recovery
input；result只記`secret_rebind_probe=PASS`，不保存secret ID、key inventory、plaintext或exception text。
