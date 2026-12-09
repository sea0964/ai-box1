# 備份、復原與 Restore Test 政策

本文件定義 AI Box 目前兩種正式交付模式的 Backup / Restore / Runtime Rebuild 語意：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；相關段落只保存未來不得放寬的邊界。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Paid Pilot / Standard Bundle Gate 與 `docs/ROADMAP.md` 為準。

## 1. Core / Paid Pilot 最低要求

```text
Backup Policy
→ Backup Run
→ Integrity Check
→ Actual Restore Test
→ Product Smoke / Recovery Validation
→ Backup Health
→ Event / Alert
```

不能只確認 Backup Tool exit code = 0 或檔案存在就宣告 `PROTECTED`。

成熟工具例如 restic / rclone 負責 Execution / Transport；AI Box Own Backup Scope、Product State、Restore Test、Runtime Rebuild Contract 與 Alert。

## 2. Authoritative vs Derived

正式 Recovery 分兩類：

```text
Authoritative Restore
Runtime Rebuild / Recovery Accelerator Restore
```

### Authoritative State

至少保護：

- AI Box Product PostgreSQL。
- Tenant / Deployment / Instance / Identity / Membership / Role / ACL。
- Knowledge Base / Source / Document / Version / Source Mapping。
- Runtime Binding / Runtime Mapping / Conversation / Message / Historical Citation / Event / Audit 等已進
  Release 的 Product State。
- Authentication / Keycloak security state。
- AI Box-owned Uploaded Original Files。
- Configuration / Release / Runtime Manifest。
- Connector Metadata（不含 Secret 明文）。
- Secret ciphertext / wrapped metadata + Recovery / Rebind Path。
- 已進Release的LINE channel binding metadata、Identity Links與bounded ephemeral link-session rows；Backup只會
  包含session handoff/nonce digest與`redirect_committed_at`，不包含capsule/ticket ciphertext。raw nonce /
  official link token不可能也不應由Backup恢復；restore不得續跑任何session。

LINE Account-Link replay state不是只還原row就可安全繼續的monotonic state。Point-in-time restore期間必須停止
所有Gateway；restore後先把所有restored `PENDING` session原子轉`EXPIRED`，再於未從Backup回滾的runtime
設定中對每個Gateway設`AI_BOX_LINE_HANDOFF_RECOVERY_NOT_BEFORE >= restore completion + 305 seconds`。在共同
fence通過前，既有handoff/inspect/cancel/confirm/redirect與future issuance入口全部fail closed。此等待同時清除snapshot
後已claim/used及尚未claim但仍持有capsule的replay窗口；沒有fence不得宣告Restore完成。

Cloud Private / On-site的fence是deployment config authority中未進Backup的required canonical decimal epoch-second
string；normal必須顯式為`0`，missing/invalid/older node config不得進traffic。Restore evidence需含所有node
同一config generation、release SHA、handoff cache health與新node readiness probe，不記exact fence value。本機制不是
SaaS Shared Restore approval；SaaS Delivery Gate必須另行設計Tenant/partition-scoped non-rollback fence與key authority。
同一non-rollback deployment security authority也必須以一個atomic bundle提供current enabled switch、handoff
key policy、recovery fence、canonical positive int64 config generation與revoked-version exclusion；restore/new node不得
採用Backup內較舊的handoff policy，即使global
provider key為SecretStore rewrap仍保留。Readiness要證明current generation cache與revoked input在key lookup前被拒，
Audit不暴露version inventory。
Gateway local test只能證明Backup不是settings source、bundle grammar/一致與revoked negative probe；
「當前generation不是rollback」必須由external authority / all-node operator evidence證明，不作為程式自證。

任何含`handoff_digest`的session，包含terminal row，在server time未達`expires_at + 5 seconds`前都不得
cleanup；digest在capsule壽命與issuance skew窗內仍是Product replay tombstone。
任何會刪除handoff replay欄位/索引的downgrade同樣必須先停edge/Gateway/future issuer、把未回滾
fence提高至downgrade start + 305秒，並在re-upgrade後繼續尊重；不可刪掉tombstone後立即重開
capsule ingress。

### External Source

NAS / Google Drive 等原始檔仍由 Source of Truth 持有。AI Box Backup 保護重新對應它們所需的 Source Mapping / Version / Sync / Authorization Metadata；不假裝自己是外部原檔唯一備份。

### Derived Runtime

> 2026-09-30 DEMO-NAS 資料區 ACL 修訂候選（REVIEW_REQUIRED）：Source policy、policy subjects 與
> grant provenance 是 authoritative Product PostgreSQL state，隨現有 Product DB 一起備份／還原，
> 不新增備份平台。Restore 後只接受 current policy 的 managed provenance；缺失／不一致拒絕或收窄，
> 不 fallback KB，REVOKED 持續 deny。Dify Rebuild 與可讀 SMB credential 不得推導或建立 ACL。
> PIT restore 是否恢復較舊 ACL 沿既有全域規則；本切片不新增 NAS-only non-rollback authority。
> 必須以隔離 restore/Runtime Rebuild 負例驗證，未完成前不稱 PASS。

以下屬可重建 Derived State：

```text
Dify runtime database / workflow run logs
runtime upload copy
segment / chunk copy
embedding
vector / keyword index
runtime cache
```

Derived Runtime 可以做 Recovery Accelerator Backup，但不得成為唯一產品恢復來源。

目前 PgQueuer schema / rows 與 Product tables 位於同一 PostgreSQL database，屬隨 Product PostgreSQL Backup
保存的 recoverable operational state。Queue 不得取代 Document / Runtime / Product lifecycle 的 business
authority；但完整遺失 Queue row 後，從其他 Product row generic reconstruction 所有 pending work 尚未實作或驗證：

```text
QUEUE_STATE_RECONCILIATION = NOT_VERIFIED
QUEUE_LOSS_RECOVERY_TEST = NOT_EXECUTED
```

因此現階段 Restore Test 必須保留 PgQueuer state；若未來允許丟棄，必須先以獨立 TDD / Review slice 完成
reconciliation implementation 與 Queue-loss Recovery Test，不得由「Queue 不是 Business SOT」推導已可重建。

Manual Upload creator cleanup 的 business authority 是 Product Document `DELETING`，不是 PgQueuer row；但本輪
沒有把這項 invariant 誤寫成已具備 generic Queue-loss reconstruction。現行 Restore 必須一併保存 queue state。
未來若由 `DELETING` Document、RuntimeMapping 與 UploadedFile 重建 cleanup job，須由獨立實作／測試證明；在
Runtime / Original cleanup 與 final Product transaction 完成前，不得把 Document 恢復成 `ACTIVE`。`DELETED`
tombstone 亦不代表歷史 Backup 已被逐份改寫。

## 3. Backup Order / Consistency Baseline

Dedicated 第一版不需要分散式 snapshot protocol。

AI Box-owned Original FileStore 的基準流程：

```text
Backup Run Start
→ temporarily prevent Physical Purge
→ Product PostgreSQL dump / consistent DB backup
→ Authentication / Keycloak DB backup
→ Original FileStore backup
→ config / release / secret metadata backup
→ integrity verification
→ Backup Run Success
```

DB 先取得一致狀態後，Backup Run 期間禁止 Physical Purge，可避免 restored DB 引用到 File snapshot 中不存在的既有 original。

新的 Upload 在 DB snapshot 之後產生，可以自然落入下一個 Backup；不為第一版追求所有 subsystem 同一微秒 snapshot。

## 4. Original File Verification

Restore Test 不只執行 backup tool integrity check。

至少對 restored Product DB 所引用的 AI Box-owned Original 驗證：

```text
blob exists
size matches
sha256 matches when stored
DocumentVersion relation valid
Tenant ownership valid
```

完整驗證或抽樣比例依資料量 / Policy 決定，但 Paid Pilot / Standard Release 前至少完成一次具代表性的 actual restore validation。

## 5. Backup Target

至少需要一個經實際驗證可 Restore 的正式 Target Path；不要求第一版同時支援所有 Storage Provider。

可使用：NAS / NFS / S3-compatible / SFTP / remote backup server / approved cloud storage 等。Target 清單不改 Knowledge Source Release Gate。

Cloud Private / On-site 使用 Customer-controlled Target；all authoritative, recovery-accelerator and export payload bytes remain in customer-controlled destinations。允許 Deployment-local customer-controlled storage、Customer NAS /
NFS / SMB / backup server、Customer-designated object / cloud storage（包括 Google Cloud Storage）、其他
Customer-controlled media，以及由 Customer Admin 直接下載／匯出至 Customer custody。

對 Cloud Private / On-site，Vendor Management Platform does not receive, store, proxy or escrow Customer / Product /
Runtime Backup Payload，whether plaintext or encrypted。管理員下載不得經 Management Platform 暫存或中轉；
Vendor-procured host 亦不改變 Customer destination control。目的地若為 Vendor-controlled endpoint / bucket，或無法
證明 Customer control，必須在任何 byte 傳出前拒絕。

Future SaaS 若正式啟動，可用 AI Box managed backup infrastructure，但必須保留 Tenant Scope、Encryption、Retention、Region /
Residency 與 Restore Evidence；SaaS 規則不得反向放寬 Dedicated Private Deployment 邊界。

## 6. Backup Policy / History

Policy 至少能表達：

```text
backup_policy_id
tenant_id
deployment_id
target_id
schedule
retention_policy
encryption_policy
integrity_check_policy
restore_test_policy
status
```

每次 Backup Run 至少保存：

```text
backup_run_id
tenant_id
deployment_id
target_id
started_at / finished_at
status
backup_type
size_bytes when available
restore_point_id
integrity_check_status
encryption_status
error_class / error_code
```

產品狀態存在 AI Box PostgreSQL，不只在 restic / operator log。

## 7. Backup Security

- Remote Backup 預設加密。
- Secret / Password / Token 不得以明文寫入一般 Backup Payload。
- Backup Target Credential 與 Recovery Credential 分離。
- Product table 只保存 `credential_ref`。
- Cloud Private / On-site 的 Vendor 只可取得 Backup Health / Restore-test status metadata；不得取得 Backup Payload
  plaintext 或 encrypted bytes。
- SaaS Shared Repository 必須 Tenant-scoped。

Recovery Key / Escrow 規則見 `docs/RECOVERY_ESCROW_POLICY.md`。

## 8. Restore Test

至少驗證：

```text
AI Box Product DB Restore
Authentication / Keycloak security state
Configuration / Release metadata
Knowledge Metadata / ACL / Version
Conversation / Message / Historical Citation when enabled
AI Box-owned Originals
Secret Recovery / Rebind Path
Schema Compatibility
Basic Login / Gateway Smoke
```

如果 Runtime 本身沒有被 authoritative restore，接著執行 Runtime Rebuild Test。

## 9. Runtime Rebuild

Dify / approved Retrieval Runtime 必須存在可驗證重建路徑：

```text
empty or replacement runtime
→ pinned runtime profile / version
→ plugin packages / dependencies
→ Answer Workflow DSL
→ model / API credential rebind
→ replacement Knowledge / Answer Runtime Bindings
→ dataset / Answer App token provisioning
→ runtime dataset / object provisioning
→ rebuild active DocumentVersions from Original / External Source
→ runtime metadata mapping
→ authorized retrieval positive test
→ unauthorized / cross-tenant negative test
→ citation mapping test
→ Product READY
```

Runtime secret copy / API token 可以在重建後重新建立；真正 Provider Credential SOT 仍由 AI Box SecretStore 管理。

Restored Runtime Binding不得因舊Dify dataset或App仍可達就直接視為有效。Restore / replacement
必須重新驗證各自same-Tenant `credential_ref`、direct dataset identity、exact published Answer
Workflow與pinned runtime compatibility；重大Runtime變更建立新generation / binding，再依Product
readiness / Answer validation gate切換。

## 10. Recovery Accelerator

普通營運可備份 Dify DB / Vector / Runtime storage 以縮短 RTO；使用 Accelerator Restore 後仍需：

- Runtime version compatibility。
- Product Runtime Mapping consistency。
- ACL negative regression。
- Citation validation。

Accelerator 壞掉時仍要能從 Authoritative State 重建。

Cloud Private / On-site 的 Accelerator Backup 仍受 Customer-controlled destination 規則約束；Derived / encrypted
不構成上傳 Vendor Management Platform 的例外。

## 11. Backup Health

正式狀態：

```text
PROTECTED
AT_RISK
FAILED
NOT_CONFIGURED
UNKNOWN
```

`PROTECTED` 同時考慮最近成功 Backup、Integrity、Target Health 與 Restore Test Policy，不只看最近一次 command success。

## 12. Event / Alert

例如：

```text
backup.started
backup.succeeded
backup.failed
backup.target_unreachable
backup.integrity_failed
restore_test.started
restore_test.passed
restore_test.failed
runtime_rebuild.started
runtime_rebuild.succeeded
runtime_rebuild.failed
```

Alert 依 deterministic Event / Alert Policy。

## 13. Future / Reserved SaaS Restore

Future SaaS 若正式啟動，另需證明：

- Tenant-scoped restore / recovery。
- 不帶入其他 Tenant data / secret / audit / runtime mapping。
- Shared DB / Object Storage 不迫使單 Tenant Recovery 只能整个平台 rollback。
- Tenant final purge 後 restore 會重新套用 deletion ledger / tombstone requirement。
- Platform-wide DR 與 Tenant-level Recovery 分開。

## 14. Release Boundary

- Hero Demo：不要求完整 Managed Backup，但不可把 demo-only runtime 當 production recovery design。
- Enterprise Knowledge Core / Paid Pilot：Authoritative Backup + 至少一次 actual Restore Test + Runtime Rebuild / Rebind path。
- Standard Bundle：Connector state / source recovery semantics 納入驗證。
- Cloud Private / On-site：完成該 Dedicated Deployment 的 Target / Restore / Handover Acceptance。
- Future SaaS：重新通過 Review 後完成 Tenant-scoped Backup / Restore、Shared Repository Isolation 與 Platform DR Boundary。

某模式的 Backup Acceptance 不自動代表其他交付模式通過。

## 15. Private Deployment Offline Autonomy

Cloud Private / On-site 的 Backup scheduler、Target credential resolution、Backup Run、Integrity check、Restore、
Recovery、Customer-admin Export 與 Local Health 必須在 Management Platform unreachable、Maintenance expired、
unbound 或 permanently disconnected 時仍可由 Customer Data Plane 完成。

Management heartbeat、Fleet connectivity、Remote channel 或 Service Entitlement refresh 不是 Backup / Restore 的
online prerequisite。中央不可達可使 Vendor monitoring、Remote service、SLA automation 或 Maintenance-only Update
不可用，但不得停止本機 Backup / Restore / Recovery / Export，也不得把 Vendor destination 當 fallback。

Customer Backup、Restore與離線自主邊界由本政策與`PLATFORM_BOUNDARIES.md`共同定義。

## 16. Dedicated v1 可執行 Operator Slice

目前第一條可執行路徑是 `scripts/cloud-private-backup.sh`，只支援
`LOCAL_OR_MOUNTED_CUSTOMER_FILESYSTEM`：deployment-local 客戶儲存，或客戶已掛載到主機的 NAS / NFS /
SMB filesystem。GCS、S3、SFTP、rclone transport、排程器與 Backup UI 尚未實作，不得由這條路徑推導為
已完成。

本路徑採用已鎖定的 PostgreSQL 16 `pg_dump -Fc / pg_restore --single-transaction` 與 restic 0.18.1。
`backup` 以 Python standard-library `fcntl.flock(LOCK_EX | LOCK_NB)` host file lock串行化，並在 short maintenance boundary 內停止 `aibox-api / worker /
cleanup-worker / keycloak`；PostgreSQL只保留作consistent dump。成功範圍固定為Product PostgreSQL dump
（包含PgQueuer schema / rows與SecretStore ciphertext / wrapped metadata）、AI Box-owned Original volume、
stopped Keycloak data volume，以及non-secret release / config / runtime metadata。

`.env.preprod`、SecretStore Master / KEK / previous keys、restic repository password與restore-test OIDC client
secret不進ordinary backup。Manifest只記required key versions與`EXTERNAL_MASTER_KEY_REBIND`；recovery material
與Known Test Secret probe file由root-owned 0400/0600檔案分離保存。Actual Restore Test不得讀來源
`.env.preprod`的Master Key或previous keyring；只可把closed canonical recovery keyring的exact required versions
投影到isolated Gateway的temporary 0600 env file。來源runtime secret injection不存在、但分離recovery keyring正確時
必須仍可還原；來源key正確、recovery keyring錯誤時必須失敗。

Target初始化要求absolute、canonical、empty、non-symlink path；拒絕repository worktree、Product volume path、
Vendor URL或既有非空客戶目錄。restic repository與receipt只位於Customer-controlled target。

`restore-test`只能建立UUID派生的全新isolated Docker network、PostgreSQL volume、Keycloak container、Gateway
container及temporary restore root；沒有restore到current deployment的參數。任一同名resource已存在、receipt /
manifest digest不符、schema不相容、Original hash不符、PgQueuer遺失、wrong/missing Master key、Known Test
Secret不符、Keycloak/OIDC/Gateway/Product authorization失敗或LINE fence未套用，皆fail closed且不得產生PASS。
Manifest的`deployment_mode`必須原樣帶入隔離Gateway；Product-state probe須確認runtime設定與restored
Deployment的Tenant、Deployment ID、`deployment_mode`及ACTIVE狀態完全一致。Cloud Private與On-site不得互相
代換或共用錯誤的PASS證據。
正式v1 backup與restore-test的restic integrity gate固定使用`restic check --read-data`；不得以5% sampling結果寫入
`restic_integrity_status=PASS`。

Restore的受控Identity probe使用獨立confidential service client的`client_credentials`，不重新開啟
`ai-box-web`的Direct Access Grant、Implicit Flow或Service Account。該client及其AI Box IdentityLink /
Membership只供受控restore drill，credential由獨立root-owned檔案提供，不能進result、Event或Git。

成功runner只寫fixed local `AI_BOX_ACTUAL_RESTORE_TEST_RESULT` closed canonical JSON；Gateway endpoint
`POST /api/v1/admin/recovery/restore-tests/{restore_test_id}/commit-evidence`無request body，先完成OIDC與exact
`TENANT_ADMIN` guard，再從fixed read-only result root讀取。Tenant、Deployment、deployment mode、source commit、release、current
policy與所有PASS欄位完全一致後，才建立`RESTORE_TEST` ComplianceEvidence與bounded
`restore_test.passed` Event；replay idempotent，不建立第二筆。

本實作不聯絡Management Platform，不設定Vendor URL，不備份或還原Dify；result固定記錄
`runtime_backup_used=false`、`runtime_rebuild_required=true`、
`runtime_rebuild_status=REQUIRED_NOT_EXECUTED`。因此單次Actual Restore Test不等於`PROTECTED`，也不等於
Runtime Rebuild Acceptance。客戶Delivery仍需在實際Customer-controlled target、獨立recovery key material與
受控restore-test OIDC identity下完成一次現場drill。

`scripts/verify-backup-restore-combined.sh`提供一次性synthetic preprod完整驗證：建立真實PostgreSQL migration /
PgQueuer、Keycloak confidential service identity、Tenant / Membership / IdentityLink、AI Box-owned Original與Known
Test Secret，執行cold backup後故意移走來源runtime `.env`，再跑隔離PostgreSQL、Original、Secret rebind、cold
Keycloak、OIDC `client_credentials`、Gateway health及`/api/v1/me`。這個synthetic PASS證明runner可執行，不替代
客戶現場Target / Handover Acceptance，也不把`runtime_rebuild_status=REQUIRED_NOT_EXECUTED`提升為PASS。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 non-rollback recovery

既有 305 秒 recovery fence 只適用 V1。V2啟用前必須以例行Product DB備份之外的既有正式 authority驗證 versioned generation及至少7893秒 non-rollback fence；還原到 reservation之前不得讓舊 intent重新 issuance。無法證明時只可停新V2簽發並保留 dual-read，不得由 restored row自行宣告安全。

### LINE direct-link V3 恢復契約候選（`Plan-Item: DEMO-LINE`，`REVIEW_REQUIRED`）

此段僅供 Cross-domain Review；目前部署的 V1／V2 恢復程序不因本段改變。V3 的 Bot 一次性連結可由使用者在 `ready_at` 後一小時內完成，故 V1 的 305 秒 fence **不足**以保護 V3。若復用 V2 的 non-rollback generation／7893 秒 fence，必須先以真 PostgreSQL、隔離 restore 與跨節點測試證明以下全部成立，才能啟用 V3：

1. 每個 V3 pending intent、瀏覽器 ticket 與完成交易都受同一 generation 及 `absolute_not_after <= created_at + 7893 seconds` 約束；ticket 重發不延長 Product 的一小時人工窗口或絕對期限。
2. Point-in-time restore 停止所有 Gateway 寫入後，將還原出的 V3 pending intent 原子標為不可完成；在非回滾 authority 的 fence 與 generation 已於全部節點生效前，發起、inspect、完成及通知均拒絕舊 ticket。備份中的 pending row 或密文 ticket 不得自行恢復可用性。
3. 驗收同時覆蓋「備份後已消耗再還原」、「備份時未消耗但已發連結」、跨節點競態及到期邊界；不得以單一節點配置值或資料庫 row 狀態推論 replay 已被擋住。若現有 V2 authority 無法覆蓋所有 V3 入口，須保持 V3 停用並重新審查，不另行假設 305 秒等待已足夠。

V3 的具體 schema、Service、通知與真 LINE 驗收仍見 `IDENTITY_CHANNEL_MODEL.md`；本段不是 Product 實作、部署放行或恢復測試 PASS。
