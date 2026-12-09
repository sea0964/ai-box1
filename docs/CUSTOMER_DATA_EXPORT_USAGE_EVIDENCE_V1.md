# Customer Data Export / Usage Evidence v1 Contract

本文件定義 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE` 的第一個可執行資料可攜與使用證據邊界。它不代表已完成 Import、Migration、Backup / Restore 或 SaaS。

## 1. Build / Adopt / Extend

採用 Python stdlib `zipfile / json / hashlib / tempfile`、FastAPI `StreamingResponse`、SQLAlchemy 與 PostgreSQL `REPEATABLE READ READ ONLY`。AI Box 只維護 Tenant-safe projection、manifest、usage aggregation 與 evidence/audit transaction；不新增 Object Store、Export Framework、Queue、Broker 或 Management upload pipeline。

## 2. Customer Data Export

```text
POST /api/v1/admin/exports/customer-data
```

API 不接受 tenant、deployment、destination、path 或 filename。`IdentityContextService` 解析 Product DB identity 後，必須先確認 exact `TENANT_ADMIN`，再完成 SECURITY.md 定義的 PM79 單次匯出再次驗證及本機 release identity 檢查，最後才可讀取 Customer content 或 Original。

PM79 限定補充（Plan-Item: V1-INTEGRATED-DELIVERY）：缺少有效 proof 時回固定 `403 CUSTOMER_DATA_EXPORT_REAUTH_REQUIRED` 與 opaque `X-AIBox-Reauth-Intent` UUID，先保存安全 `.denied` Audit，不生成產物。確認請求仍不帶 body，只以該 header 核對同 Tenant／User／operation 的單次 intent；既有驗證器確認的 signed `auth_time` 必須晚於 intent，refresh 不算再次驗證。Event row lock 保持到成功 Evidence／`.generated` Audit 同一交易提交，成功 Audit 關聯 `reauth_intent_id` 作單次消費；重放拒絕，不新增 Schema 或 Usage Evidence 契約。

成功回傳 `AI_BOX_CUSTOMER_DATA_EXPORT` v1 ZIP。ZIP 在 deployment-local 匿名 temporary file 完整生成及重讀驗證後才可開始 HTTP response；process crash 或 stream completion 會關閉檔案描述符，不建立 public staging path、持久 download URL 或 Vendor Management 副本。

資料庫內容使用明確欄位 allowlist、Product stable ID、canonical NDJSON 與固定 entry 順序。Tenant-global data 以 Tenant relation 選取，deployment data 只選 current deployment；`User` 只能透過 Tenant Membership，`DocumentVersion` 只能透過 Tenant Document relation。禁止 SELECT all 後在 Python 過濾。

`events.ndjson` 保留 Event envelope 與 `payload`。Event／Audit 是 AI Box Product SOT，而 permission、compliance、restore、export 等不可重建的 bounded reason／result metadata 位於 payload；一般 Customer Export 不得靜默省略。Event producer 仍須遵守 Audit policy，不得把 Secret、Credential、Customer content、raw provider report 或 exception text 寫入 payload。

AI Box-owned、未刪除 Original 使用 `originals/{uploaded_file_id}.bin`，不得使用 `original_filename` 或 `storage_key` 作 archive path。讀取時重新核對 DB `size_bytes / sha256`；missing、digest/size mismatch、invalid path、symlink escape 或 read failure 使整次 export fail closed。

`manifest.json` closed contract：

```text
format / export_version / schema_version / export_id
tenant_id / deployment_id / scope / generated_at
source_commit_sha / source_release
data_categories / object_counts / entries(path,size_bytes,sha256)
exclusions / rebind_required
secret_recovery_material_included / secret_rebind_required
runtime_state_included / runtime_rebuild_required
```

完成後必須驗證 entry exact set、duplicate、absolute/`..` path、symlink、size、SHA-256、CRC、manifest entry contract，再計算 whole-ZIP SHA-256。

## 3. Explicit exclusions

一般 Export 明確排除：

- `identity_links` provider subject；目標端重新綁定 External IdP。
- 整張 `line_account_link_sessions` 及 nonce/handoff/redirect ephemeral security state。
- Secret ciphertext、nonce、wrapped DEK、wrap nonce、Master/KEK/recovery material；只輸出 `secret_id / secret_type / status / key_version` 與必要 credential reference。
- Dify ID、Runtime Mapping、Citation Evidence Mapping、runtime/index/chunk/embedding 及 `Message.runtime_metadata_json` derived state。

Secret recovery material 屬 Backup / Restore 或未來獨立 Secret Export，不可混入一般 Customer Export。

## 4. Usage Evidence

```text
POST /api/v1/admin/reports/usage-evidence?period_start=<UTC>&period_end=<UTC>
```

不接受 tenant/deployment。期間必須 timezone-aware、`start < end <= trusted now`，以 `[start,end)` 聚合目前 Product DB retention window。回傳 canonical closed JSON `AI_BOX_USAGE_EVIDENCE` v1，不輸出逐使用者、逐問題、逐文件或 Customer content。

指標包含 active users、questions、answers、完整 Answer Status distribution、`PARTIAL` insufficient-evidence、`permission.denied`、compliance insufficient evidence、citation 與 distinct KB/source/document、先前管理員 export event。上述 Message／Event／Citation usage metrics 使用 `[period_start,period_end)`。`NO_SOURCE` 與 `PARTIAL` 分開；若 Answer Contract 未來擴張 `PARTIAL` 語意，必須 bump report version。

Knowledge Source 沒有歷史狀態表，因此 health/freshness 不得偽裝成歷史期間重建。它固定輸出 `knowledge_source_status_snapshot { as_of, health_status_distribution, freshness_status_distribution }`，其中 `as_of = generated_at`，只代表產生報告當下的 current Product snapshot。每個 distribution 是 `{ counts, overflow_count }`：`counts` 最多保存 31 個實際 status 名稱，未列出的 row 總數獨立放入 `overflow_count`，不使用可能與真實 status 碰撞的 synthetic bucket。聚合只在 SQL 層完成，避免資料列數或未受控 status cardinality 讓 evidence artifact 無界增長。

## 5. Release evidence / Audit

兩種 artifact 都必須綁定 authenticated Tenant、current Deployment、固定 TW evidence policy version、本機 `source_commit_sha` 與 `release_version`。缺 release identity 時在 Customer content read 前失敗。

只有 artifact 完整生成、parse/reopen、digest 驗證成功後，才可在同一 DB transaction 建立 `ComplianceEvidenceRecord` 與 `.generated` Event；evidence commit 失敗不得返回 artifact。`evidence_ref` 是 opaque Product artifact identity，不是 path 或 Vendor URL。

Audit event：

```text
customer_data_export.generated / denied / failed
usage_evidence.generated / denied / failed
```

payload 只保存 operation、result、artifact/evidence stable ID、source commit、release；不得保存 filename、storage/archive path、Customer content、artifact bytes、secret、provider report 或 exception text。`.generated` 表示 artifact 已完整生成、驗證並提交 evidence，不表示瀏覽器已完整接收 TCP payload。

## 6. 客戶自助產生與下載

<!-- CUSTOMER_OPERATED_EXPORT_AND_USAGE_DOWNLOAD_V1_BEGIN -->
```text
PLAN_ITEMS = DATA-EXPORT,EVIDENCE-USAGE
SLICE = CUSTOMER_OPERATED_EXPORT_AND_USAGE_DOWNLOAD_V1
ENTRY = AUTHENTICATED_ROOT_WORKSPACE_TAB
REQUIRED_ROLE = TENANT_ADMIN
CUSTOMER_DATA_EXPORT_API = POST /api/v1/admin/exports/customer-data
USAGE_EVIDENCE_API = POST /api/v1/admin/reports/usage-evidence?period_start=<UTC>&period_end=<UTC>
CUSTOMER_DATA_EXPORT_FILENAME = aibox-customer-data-export-v1.zip
USAGE_EVIDENCE_FILENAME = aibox-usage-evidence-v1.json
PUBLIC_EDGE_ALLOWLIST = PRESERVE_EXISTING_AND_APPEND_EXACT_TWO_POST_PATHS
CLIENT_SHA256 = DISPLAY_DOWNLOADED_BYTES_DIGEST_ONLY
SERVER_DIGEST_COMPARISON = LIVE_ACCEPTANCE_OPERATOR_READBACK_ONLY
AUTOMATIC_POST_RETRY = FORBIDDEN
RAW_RESPONSE_BODY_IN_ERROR = FORBIDDEN
ARTIFACT_PREVIEW = FORBIDDEN
PERSISTENT_DOWNLOAD_URL = FORBIDDEN
EXPORT_HISTORY = FORBIDDEN
MANAGEMENT_PLATFORM_DEPENDENCY = NONE
DIFY_CONSOLE_DEPENDENCY = NONE
BACKEND_API_CONTRACT = PM79_CUSTOMER_EXPORT_REAUTH_ONLY_USAGE_UNCHANGED
DATABASE_SCHEMA_OR_MIGRATION = UNCHANGED
HERO_OR_PILOT_CLAIM = FORBIDDEN
```
<!-- CUSTOMER_OPERATED_EXPORT_AND_USAGE_DOWNLOAD_V1_END -->

Tenant Admin 從已登入的 AI Box root 工作台進入「資料匯出」。頁面不接受 Tenant、Deployment、目的地、路徑或檔名；Customer Data Export 不帶 request body，Usage Evidence 由管理員填入起訖時間，前端顯示時區並轉為 timezone-aware UTC。`end <= trusted now` 等權威檢查仍由後端執行。

同一時間只允許一個生成請求；重複點擊不重送。離開頁面、登出、切換身分或 Tenant 時取消未完成請求、丟棄遲到結果並釋放資源。401、403、400／422、503、網路中斷與下載受阻顯示固定繁中安全訊息，不顯示原始 response body，也不自動重試 POST。

只有上述固定 PM79 challenge 才進入既有正常 SSO `prompt=login`，以 sessionStorage 保存非秘密 intent／operation／identityScope，不保存產物。回站不自動 POST 或下載；同身分再次明確確認才提交 intent，新身分／Tenant 不沿用。成功即清除待操作狀態；後端仍是 proof 的判定權威，不以 UI 訊息代表再次驗證成功。

成功回應須核對 MIME 與 attachment，再完整讀取 bytes，透過短生命週期 Blob URL 交給瀏覽器下載，使用後立即釋放，不寫入 browser storage。UI 不預覽 ZIP、NDJSON、文件、問題或 Audit payload；成功訊息最多說「已交由瀏覽器下載」。瀏覽器可顯示已下載 bytes 的 SHA-256，但不能宣稱已與伺服器證據比對通過，因現有 response 不提供 digest header。

既有 public edge allowlist 與 method/path 規則保持不變；本輪只追加上述兩條 POST path，保留 Authorization 並由 backend 執行 RBAC。GET、HEAD、PUT、DELETE 的拒絕只適用於上述兩個新增 endpoint；其路徑變體、其他尚未被既有規則放行的 `/api/v1/admin/*`、廣域 wildcard、歷史下載路徑及廣域 CORS 繼續拒絕。1 KiB request body ceiling 只套用本輪新增的兩個 POST，不改變既有 NAS 入口的限制。

正式 live 驗收由真實 Tenant Admin 各產生一次並把檔案存入客戶核准的受控目錄。Customer Data Export 重新開啟後重用 `verify_customer_export_zip()` 驗證 manifest、entry set、size、SHA-256、CRC、NDJSON 與 Original；Usage Evidence 重新解析 canonical JSON 並核對期間、Tenant、Deployment、release 與 metrics。驗收者另以 `export_id`／`report_id` 做只讀核查，確認下載 SHA-256 與 `ComplianceEvidenceRecord.artifact_sha256` 相等，且每次成功各有一筆 Evidence 與 `.generated` Event。客戶不需操作 DB，UI 也不新增 server digest 查詢 API。

負向驗收至少包含未登入拒絕。若有既存、合法可登入的非 Tenant Admin，還要驗證兩個 API 都回 403、沒有 artifact bytes／Evidence／`.generated` Event，並保留既有 `.denied` Audit；跨 Tenant 隔離以重新開啟 ZIP／JSON 後的 Product stable relation 驗證，不以壓縮 bytes 字串搜尋代替。找不到合格的真人負向身分時記錄 `AUTHENTICATED_NEGATIVE_ACTOR_UNAVAILABLE`，保留匿名與本機隔離測試結果，但不得把 authenticated live 證據標 PASS；不建立測試人員、不改 Role／ACL，也不把 service account 轉成人類帳號。

Git／PR／一般證據只記 exact SHA、起訖時間、byte 數、digest 與關係比對結果，不發布檔案本體、NDJSON、Original、逐問題資料、HAR、Token、Cookie、Password 或原始錯誤。這個切片不提升 Hero Demo、Paid Pilot 或客戶簽核狀態。

## 7. Non-goals

本 Slice 不實作 Import、Backup、Restore、Actual Restore Test、Secret Export、排程、Export History UI、persistent download portal、Vendor Management upload、Dify runtime export、第三方 assessment ingestion UI 或 SaaS。
