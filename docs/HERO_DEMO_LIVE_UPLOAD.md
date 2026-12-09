# Hero Demo Live Upload / 現場客戶文件上傳

本文件補充 `docs/FIRST_HERO_DEMO.md`，定義企業資料 / 文件助手 Hero Demo 的現場文件上傳能力。

這是第一個 Hero Demo 的必要能力與 Acceptance Gate，不是後續選配功能。

## 1. Demo 目的

當潛在客戶對 AI Box 有興趣時，Demo 必須能直接使用客戶現場提供的一份文件進行實測，而不只展示預先準備好的虛構資料集。

預期體驗：

```text
客戶提供自己的文件
→ Web Upload
→ 檔案驗證
→ Parse / Normalize
→ ACL / Sensitivity
→ Chunk / Index
→ READY
→ LINE / Web 問答
→ Answer + Citation 指向剛上傳文件
```

客戶應能直接看到：「這是我剛剛自己的文件，現在已經可以問了。」

## 2. 第一版支援格式

沿用 Hero Demo 正式格式：

- PDF
- DOCX
- XLSX
- PPTX

現場 Demo 不要求所有極端格式、巨大檔案、複雜加密文件都成功；遇到不支援或解析失敗時必須明確顯示原因與狀態，不得假裝已成功進入 Knowledge。

## 3. 上傳入口

第一版現場文件上傳以 **Web** 為主要入口。

LINE 是主要問答入口，但第一版不要求使用者直接從 LINE 傳企業文件建立正式 Knowledge。這可避免 LINE Attachment Lifecycle、檔案大小、來源身分與 ACL 設定讓第一個 Demo 複雜化。

Web Upload 完成後，同一個已綁定使用者可立即回到 LINE 詢問該文件內容。

## 4. 上傳時的權限預設

不得因 Demo 方便而把客戶上傳文件自動設成全公司可見。

沿用 `docs/PRODUCT_DEFAULTS.md`：若建立者未指定分享範圍，預設：

```text
PRIVATE_TO_CREATOR
```

Demo UI 可以提供簡單選項：

```text
只限本人
指定部門
指定角色
全公司
```

高敏感文件可以另外標示 Sensitivity。正式 Retrieval 仍必須 ACL-before-retrieval。

## 5. 上傳狀態

使用者不能只看到「Upload 成功」。至少需要能區分：

```text
UPLOADING
PROCESSING
READY
FAILED
```

`READY` 代表文件已完成必要 Parse / Index Validation，可以被目前有權限的使用者實際查詢。

因此 Upload 的預設 uploader READ ACL 必須與 Document / Original / Queue 一起成功提交；
只有 Runtime metadata mapping 而沒有 matching AI Box ACL，不得標記 `READY`。

若檔案已上傳但 Parser / Index 失敗，不得標記 `READY`。

介面要用一般使用者看得懂的文案，例如：

- 正在整理文件，完成後即可提問。
- 文件已準備完成，可以開始詢問。
- 文件處理失敗：目前無法讀取此格式 / 此檔案，請更換文件或查看詳細原因。

技術 Error Code 放 Advanced View。

Web 以已驗證使用者輪詢以下 Product API，等待背景處理進入終態：

```text
GET /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/{document_version_id}
```

此 API 只回 `PROCESSING / READY / FAILED`、active pointer 結果、必要時間與安全的 Product
failure category / 繁體中文文案；不得回 storage key、Original path / hash、Runtime Dataset /
Document / Segment ID、credential、raw worker / provider error 或 ACL internal detail。技術錯誤仍
只供 Advanced / Operator View。

狀態查詢使用目前 active Tenant / Membership / Department / Role 與 Knowledge READ ACL，但
不要求文件已 `READY`；否則 uploader 無法觀察 `PROCESSING / FAILED`。Document-level active ACL
明確 override KnowledgeBase inheritance。不存在、跨 Tenant、inactive、parent 不符與 ACL
denied 都回相同 `404 document_version_not_found`，避免洩漏文件是否存在；只有同 Tenant 真實
文件的 ACL denied 建立 bounded `permission.denied` Event，不保存 title、filename、內容、
technical failure 或 Runtime ID。

若 Knowledge Processing 尚無可用的 active Runtime Binding，上傳在 Original / Document
建立前以 `503 knowledge_processing_unavailable` 拒絕；一般 UI 顯示「知識處理服務暫時
無法使用，請稍後再試」，不得把不存在的 Document 顯示成 `PROCESSING` 或 `FAILED`，也不得
顯示 dataset / credential 細節。

### 5.1 Manual Upload 增量更新

既有 Manual Upload Document 的更新使用正式新 `DocumentVersion`，不得覆寫舊 Original：

```text
POST /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}/versions/uploads
→ new immutable Original
→ new DocumentVersion(PROCESSING)
→ existing Runtime ingestion / validation path
→ validation success only: switch active_document_version_id
```

第一個 bounded contract 只允許目前 active Tenant 內的原建立者更新自己建立、`source_id IS NULL`
且目前仍有 READ ACL 的 active Document。因目前尚無 Document WRITE ACL，其他具 READ 權限的成員
也不能更新。不存在、跨 Tenant、inactive、Connector-owned 或無權目標一律回相同
`404 document_not_found`；同 Tenant 的非建立者或 ACL 已撤銷時另留 bounded
`permission.denied`，但不揭露 title、filename、內容或 Runtime ID。

同一 Document 同時間只允許一個 `PROCESSING` candidate；第二次更新回
`409 document_version_update_in_progress`，且不得先寫 Original 或建立 Product row。新版本的
Runtime Binding 解析、檔案驗證、Original、DocumentVersion、UploadedFile、`document.uploaded`
與 ingestion job 沿用既有 transaction boundary。enqueue 或 commit 失敗只補償刪除本次新
Original，不得刪除或改寫舊版本。

新版本完成 authorized retrieval probe 與 citation mapping probe 前，既有
`active_document_version_id`、舊 Runtime Mapping 與 Citation 都維持可用；新版本失敗時亦不得
破壞 Last Known Good。只有既有 RuntimeIngestionService 完成完整 `READY` gate 後才原子切換
active pointer。這個 API 本身回 `201 PROCESSING`，不代表 Hero Demo 已驗收。

## 6. 現場 Demo Script

在既有固定 Hero Demo Script 中增加一段 **Live Customer Document**：

```text
1. 客戶選一份自己的 PDF / DOCX / XLSX / PPTX
2. 從 AI Box Web 上傳
3. 保持預設 PRIVATE_TO_CREATOR，或現場選擇 Demo ACL
4. 等待狀態變成 READY
5. 客戶自己提出一個只有該文件才能回答的問題
6. 可先在 Web 詢問
7. 再從已綁定 LINE 帳號提出相同或相關問題
8. AI Box 回答並 Citation 到剛上傳的文件
```

如果客戶上傳的是敏感文件，Demo 不要求為了展示而把內容分享給其他帳號；可以直接利用 Private ACL 證明只有上傳者本人可以問到。

## 7. Demo 安全與資料處理

現場使用客戶真實文件前，要讓客戶知道該文件會依目前 Deployment / Model Policy 被處理。

若 Demo 使用外部 BYOK Model Provider，授權 Context 可能送往企業核准的外部模型 Provider；不得把 Cloud Private / On-site 說成文件一定完全不離開環境。

Demo 不要求長期保存潛在客戶文件。應提供簡單的 Demo Cleanup / Delete 能力，讓展示結束後可以移除該文件及 Active Retrieval Index，並留下必要的操作 Audit Metadata。

第一個 Cleanup Contract 只允許 active creator 刪除自己建立、且由 AI Box Original FileStore
持有的 Manual Upload Document：

```text
DELETE /api/v1/knowledge-bases/{knowledge_base_id}/documents/{document_id}
→ Product ACTIVE → DELETING + clear active pointer + durable job
→ idempotent Runtime delete + Original delete
→ Product DELETED
```

`DELETING` 一開始就退出一般 PermissionScope；Dify / Storage cleanup failure 不得讓它重新可
Retrieval。一般 Tenant Admin 刪除他人文件、Connector confirmed delete、Retention Purge / Legal
Hold 與 Final Tenant Purge 是不同權限與 Audit Contract，不在本切片混用。未到期
`retention_until` 必須先拒絕 cleanup。

## 8. Acceptance Criteria

Hero Demo 除既有 `docs/FIRST_HERO_DEMO.md` Acceptance Criteria 外，還必須通過：

- Web 可上傳 PDF / DOCX / XLSX / PPTX Demo 文件。
- Upload 後有明確 Processing / Ready / Failed 狀態。
- Upload response 提供的 Document / Version ID 可透過 ACL-scoped Product status API 輪詢；
  無權與不存在使用相同公開 404，正式拒絕留 `permission.denied`。
- 只有完成 Parse / Index Validation 的文件才能標記 `READY`。
- 上傳文件未指定 ACL 時預設 `PRIVATE_TO_CREATOR`。
- 文件 `READY` 後無需人工重新啟動服務或工程師介入即可開始問答。
- Web 可以從剛上傳文件得到正確答案與 Citation。
- 真人驗收問題必須是口語、自然且非提示式；不得預先指定檔名、文件標題、來源路徑、fixture 代號、Document ID、Runtime ID 或預期答案。來源應由系統找出，再以 Citation 核對；指定文件的題目僅作定位診斷，不代替客戶自然問答驗收。
- 問題至少保留一個與問題情境相關的領域線索，例如「保固」「故障回應」「專案風險」或「回復演練」，但不照抄文件標題或答案。
- 完全無上下文的猜謎式問法可另作 recall 探索；若回 `NO_SOURCE` 且零 Citation，應保留為真實品質發現，不得改寫成成功驗收。
- 已安全綁定且具權限的 LINE 使用者可以詢問同一份新文件。
- 無權使用者仍無法 Retrieval 該文件內容。
- 解析失敗時有清楚 Failure State，不把失敗文件當作可查詢 Knowledge。
- Demo 結束後可以受控移除現場上傳文件及 Active Retrieval Data。

## 9. 正式決策

1. 現場客戶文件上傳是第一個 Hero Demo 的必要能力。
2. 第一版 Upload 入口使用 Web；LINE 保持主要問答 Channel。
3. Upload 完成後必須能在同一 Demo Session 內從 Web / LINE 立即問答。
4. 新上傳文件沿用正式 ACL，未指定時預設 `PRIVATE_TO_CREATOR`。
5. `READY` 必須表示文件實際可 Retrieval，不以檔案成功寫入 Storage 代替可用性驗證。
6. 第一版必須支援 Demo Cleanup / Delete，避免潛在客戶文件無限期殘留。

## 10. 可重跑四格式 Runner

`scripts/product-manual-upload-smoke.py` 的顯式 Demo target 模式是本階段的可重跑
implementation slice。Operator 必須指定 exact Tenant／Deployment；runner 會先驗證部署歸屬、模式、環境與
tenant-scoped active Dify Answer Runtime Binding，再解析唯一已驗證 survivor。無 Product Source 的環境使用
canonical `AI Box DEMO-UPLOAD Smoke Fixture v1`；具備符合封閉指紋條件的 NAS／SMB 環境必須保留唯一
`PRODUCT_SOURCE_SURVIVOR_NAS_SMB_V1`，不得改名或修改其 Source graph。一般執行不建立 Knowledge Base、Dify
Dataset、Runtime Binding、Credential 或臨時 Answer App／Workflow／token；survivor 不唯一或 ownership 無法證明時
fail closed。

既有舊 runner root 的一次性收斂必須先完成唯讀盤點並建立新的 customer-local recovery point。Ownership 只接受
`LEGACY_FOUR_FORMAT_V1` 與 `LEGACY_PRODUCT_MANUAL_UPLOAD_V1` 兩個 exact profile；每個 candidate 都必須完成
SecretStore-backed Dify dataset probe，且共享 credential 的所有 non-terminal binding 必須完整落在封閉退役群組內。
歷史 Product profile 另綁定 Document creator membership、唯一 creator ACL 與 deterministic DOCX MIME／size／hash；
不得以 Tenant 內同名 synthetic identity 作 destructive ownership 證據。active 文件先走既有
`ManualUploadCleanupService`／PgQueuer；發出 cleanup 前必須重新鎖定並 exact compare Document、Version、Original、
Mapping、ACL、creator、binding 與 credential fingerprint，其他 state drift 不得發 job。到 `DELETED` 後再重新
probe、lock 與比對完整指紋。Source-free 環境只保留最新且通過 closed ownership predicate 的 canonical survivor；
具備符合封閉指紋條件的 NAS／SMB 環境只保留唯一、完整 fingerprint 不變的 Product source survivor，且只允許退役精確八個無 Source strict
legacy root。任何待退役 root 出現 `KnowledgeSource` 或 `Document.source_id` 都 fail closed。其他可證明的
root／binding／credential 群組只標記 retired，不 hard delete 歷史資料或 Dify derived dataset。收斂後與每次 smoke
後都必須維持 exactly one active survivor／binding／credential。一般 Web 使用者與 Connector 文件不屬於 runner cleanup
範圍。

若上述精確八個 strict legacy Dataset 在同一 dedicated Dify workspace 的 exact GET 全部回 `NOT_FOUND`，
只能依 `EXACT_NOT_FOUND_ORPHAN` 封閉 profile 收旂：明確綁定盤點中 survivor fingerprint，要求
9 active／1 product survivor／1 Tenant Source／0 canonical／8 strict legacy／0 unowned，且不得有
`LEGACY_PRODUCT_MANUAL_UPLOAD_V1` 或任何 document cleanup target。任一 Dataset 仍存在或回傳非 `NOT_FOUND`
錯誤都必須零 mutation 停止。此路徑不對 Dify 做任何 write，不做 Document cleanup，只退役 Product DB
中精確綁定的八個孤兒 root／binding 與無 live reference credential。

Runner 只使用自行產生且 `source_id IS NULL` 的 synthetic PDF／DOCX／XLSX／PPTX，逐一走既有 Product Upload、
PgQueuer、Docling、Dify 1.17、READY、Conversation Query、Citation 與 Audit 邊界；PDF 另驗證一次
增量版本切換。結束時四份 Document 都必須完成正式 cleanup，並再次查詢證明已刪除 evidence
不再進入 active retrieval。成功輸出的 canonical receipt 不保存 Tenant、Deployment、User、
Document、Runtime ID、問題、答案、Citation text、content hash、Original path 或 credential。

```text
FOUR_FORMAT_REAL_RUNNER = IMPLEMENTATION_SLICE
DEMO_UPLOAD_CANONICAL_FIXTURE = IMPLEMENTED_FOR_REVIEW
DEMO_UPLOAD_SURVIVOR_SELECTION = IMPLEMENTED_FOR_REVIEW
DEMO_UPLOAD_PRODUCT_SOURCE_SURVIVOR = IMPLEMENTED_FOR_REVIEW
DEMO_UPLOAD_LEGACY_RUNTIME_ORPHAN_CLASSIFICATION = IMPLEMENTED_FOR_REVIEW
DEMO_UPLOAD_ORPHAN_DIFY_MUTATION = FORBIDDEN
DEMO_UPLOAD_ORPHAN_DOCUMENT_CLEANUP = FORBIDDEN
DEMO_UPLOAD_ACTIVE_ROOT_POSTCONDITION = EXACTLY_1
DEMO_UPLOAD_CONSECUTIVE_LIVE_RUNS = NOT_YET_EXECUTED
WEB_DEMO_CONSOLE = IMPLEMENTED_FOR_REVIEW
CURRENT_KNOWLEDGE_BASE_SELECTION = EXACTLY_ONE_ACTIVE_TENANT_SCOPED_FAIL_CLOSED
WEB_DEMO_CONSOLE_UNIT_BUILD = PASS_LOCAL
WEB_DEMO_CONSOLE_E2E = PASS_LOCAL_3_TESTS
WEB_DEMO_CONSOLE_ACCEPTANCE = NOT_YET_ACCEPTED
REAL_COMPLETE_ACCEPTANCE_RUN = REQUIRED
SCRIPT_REFERENCE_DURATION_MINUTES = 10..15
ACCEPTANCE_DURATION_HARD_LIMIT = NONE
ACTUAL_DURATION_AND_INTERVENTIONS_RECORD = REQUIRED
HERO_DEMO_READY = NOT_YET_ACCEPTED
```

Web Console 直接組合既有 Product API，不建立知識庫 CRUD、ACL Editor、Event Admin API 或平行
ingestion 狀態。登入後以 `GET /api/v1/knowledge-bases/current` 取得目前 authenticated Tenant 唯一的
`ACTIVE` Knowledge Base；零筆或多筆都回 `503 knowledge_base_unavailable`，且 request 不接受
`tenant_id`、Runtime 或 Dify selector。初始上傳與新版上傳只顯示 Product status API 回傳的
`PROCESSING / READY / FAILED`；前端輪詢 timeout 只顯示仍在處理，不得自行改成 `FAILED`。

問答送出後，畫面以 AI Box 持久化 conversation history 為顯示權威，Citation 只顯示 Product
`display_snapshot` 與 PDF page、PPTX slide、XLSX sheet / row / column range、DOCX heading / block
locator；不得顯示 Dify Dataset／Document／Segment ID 或 provider payload。新版只有在 Product API 回報
`READY` 且 `is_active=true` 後才取代畫面上的 Active Version；失敗 candidate 仍保留 Last Known Good。
刪除進入 `DELETING` 後停止新文件操作，狀態 API 回公開 404 才顯示 `REMOVED`；歷史 Citation Snapshot
仍可保留。

這個 runner、Web Console 的自動測試、獨立審查 或 CI 全綠只證明 implementation contract；只有
reviewed exact-SHA build 在已授權真實環境完成全項可重跑操作並保存實際耗時、人工介入與驗收紀錄後，才能另外
評估 `DEMO-UPLOAD`／Hero Demo Acceptance。
