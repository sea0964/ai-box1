# First Hero Demo / 企業資料文件助手

本文件定義 AI Box 第一個對外 Hero Demo。規格權威見 `docs/SPECIFICATION_AUTHORITY.md`；現場客戶文件上傳細節見 `docs/HERO_DEMO_LIVE_UPLOAD.md`。

第一個 Demo 不以 ERP / CRM 為前置條件，也不以技術新奇度或和其他 AI 產品做表面差異化作為成功標準。

## 1. 正式定位

第一優先 Demo：

**企業資料 / 文件助手（Enterprise Document Assistant）**

主要路徑：

```text
企業既有文件 / 現場 Upload
→ AI Box Knowledge
→ 員工透過 LINE / Web 提問
→ Identity Link / Tenant Membership
→ Role / Department / Knowledge ACL
→ ACL-before-retrieval
→ AI Box Enterprise Retrieval
→ Answer + Citation / Freshness
→ Permission / Security Event when denied
```

LINE 是必要展示入口；Web 同時提供 Login、Account Linking、文件 Upload、管理與 Security View。

## 2. Demo 成功標準

Demo 要讓 SME 在短時間理解：

- 公司 PDF、Word、Excel、PowerPoint 可以拿來問。
- 員工能直接在 LINE 使用。
- 回答有企業 Citation / Source。
- 同一份資料依企業身分與權限控制。
- 敏感資料無權時會被真正阻擋。
- 拒絕會留下安全紀錄；符合規則時管理員收到 Alert。
- AI 可以根據已授權企業資料產生摘要 / Draft。
- 客戶可以拿自己的文件現場上傳，完成處理後自己出題驗證。

Container 啟動、Parser 有輸出或 API 回 200 都不能代替 Demo Acceptance。

2026/11 的正式 Hero Gate：

```text
HERO_DEMO_MANDATORY_CAPABILITIES = MANUAL_UPLOAD, GOOGLE_DRIVE, NAS_SMB, LINE
HERO_DEMO_ACCEPTANCE_DIMENSIONS = DATA_ENTRY_OR_INGEST, INCREMENTAL_UPDATE, PERMISSION_DENIAL, QA, CITATION, AUDIT
HERO_DEMO_SCRIPT_REFERENCE_DURATION_MINUTES = 10..15
HERO_DEMO_ACCEPTANCE_DURATION_HARD_LIMIT = NONE
HERO_DEMO_ACCEPTANCE_RECORD_ACTUAL_DURATION = REQUIRED
HERO_DEMO_ACCEPTANCE_EVIDENCE = COMMIT_SHA, AUTOMATED_TEST_RESULTS, DEMO_ACCEPTANCE_RECORD
HERO_DEMO_VERTICAL_SLICE_REQUIRED = true
FORMAL_CONNECTOR_CERTIFICATION_STILL_SEPARATE = true
```

四項能力都必須有可執行 vertical slice，但不把 channel 與 Knowledge Source 混為一談：

| Capability | Data entry / ingest | Incremental update |
|---|---|---|
| Manual Upload | 真實 upload 與 Original File | 正式新 `DocumentVersion`／更新路徑 |
| Google Drive | selected Drive／Folder initial ingest | incremental change 後建立授權新版本 |
| NAS / SMB | selected Share／Folder initial ingest | incremental detect／reconcile 後建立授權新版本 |
| LINE | linked identity 的 inbound question／data entry | Knowledge Source 有正式新版本後，linked user 查到授權的新版本 |

```text
LINE_DATA_ENTRY_OR_INGEST = LINKED_USER_INBOUND_QUESTION
LINE_INCREMENTAL_UPDATE = LINKED_USER_QUERIES_AUTHORIZED_NEW_SOURCE_VERSION
LINE_IS_KNOWLEDGE_SOURCE = false
```

每列都還必須實際通過 permission denial、Q&A、Citation 與 Audit；LINE 使用 linked identity 的 Product
Identity／Membership／ACL，permission denial 仍在 Retrieval 前發生。Hero vertical slice 不等於
`GOOGLE_DRIVE_CERTIFIED`、`NAS_SMB_CERTIFIED` 或 Standard Bundle Ready。

## 3. Demo 公司與資料集

Demo 使用虛構台灣中小型產品代理 / 貿易公司資料；公司設定只服務展示，不限制產品產業。

範例公司：**華新科技有限公司**，約 50 人。

固定資料集：

| 文件 | 格式 | Demo ACL / Sensitivity |
|---|---|---|
| 公司簡介 | PPTX | Tenant-wide |
| 員工手冊 | DOCX | Tenant-wide |
| 請假與差旅辦法 | PDF / DOCX | Tenant-wide |
| 產品型錄 | PDF | Tenant-wide |
| 產品規格表 | XLSX | Tenant-wide |
| 售後 / 保固 SOP | PDF | Tenant-wide |
| 客戶常見問題 | DOCX | Tenant-wide |
| 業務價格表 | XLSX | Sales |
| 業務折扣規則 | PDF | Sales |
| 採購成本表 | XLSX | Sales Manager / Finance |
| 員工薪資表 | XLSX | HR / High Sensitivity |
| 年度獎金辦法 | DOCX | HR / Management |
| 管理層營運報告 | PPTX | Management |

Hero Demo 必做格式：

```text
PDF
DOCX
XLSX
PPTX
```

TXT / Markdown / CSV / Image OCR 等若底層 Parser 已支援可以保留，但不作 Hero Demo Acceptance Blocker。

## 4. Demo 角色

固定三種展示角色：

| Demo 使用者 | 角色 | 可存取資料 |
|---|---|---|
| 王小明 | 一般員工 | Tenant-wide / 一般產品資料 |
| 陳美玲 | 業務 | Tenant-wide + Sales |
| 林經理 | 管理 / 授權角色 | Tenant-wide + Sales + 指定 Management |

HR 薪資資料可刻意讓三個展示帳號都沒有權限，用來展示高敏感資料拒絕。

## 5. LINE Identity / Account Linking

LINE User ID 不直接等於 AI Box `user_id`，也不直接授予 Tenant Access。

```text
LINE User
→ 無有效 Identity Link
→ 已登入個人 LINE App 私聊官方帳號送出 exact `連結帳號`
→ Bot 回短效、一次性的 AI Box 連結
→ AI Box Web Login
→ 登入成功即完成綁定，不再要求第二次 Web 確認或個人 LINE 網頁登入
→ Identity Link
→ LINE 具名回覆所連結的 AI Box 帳號；AI Box 保存 LINE 穩定 subject／channel mapping
→ AI Box user_id
→ Tenant Membership
→ Role / Department / ACL
```

使用者體驗保持簡單，例如：

```text
歡迎使用 AI Box
您的 LINE 尚未綁定公司帳號。
[綁定公司帳號]
```

完成後：

```text
帳號綁定完成，現在可以直接詢問公司資料。
```

不得要求一般使用者使用 `/login`、`/tenant`、`/knowledge` 等技術命令。

Hero Demo minimum 只要求安全 Web Login + LINE Account Linking 能運作；Google / Microsoft Federation / MFA 可在後續 Governance Phase 完整化，不阻塞 Hero Demo。這項 Hero 展示要求不代表 LINE 包含於 Enterprise Knowledge Core 或 Paid Pilot 預設商品範圍。

## 6. Knowledge / Answer 要求

至少展示：

- 公司制度問答。
- 產品資料 / 型號比較。
- Excel / Table 查詢。
- 跨 PDF / Excel 等多文件回答。
- 依已授權資料產生客戶回覆 Draft。
- Citation / Source。
- Page / Section / Slide / Sheet / Table Position（可取得時）。
- Source Freshness / Version（有意義時）。
- Conflict / Limitation / No-source Handling。

正式 Answer Status 沿用：

```text
ANSWERED
PARTIAL
UNVERIFIED
NO_SOURCE
TOOL_FAILED
DENIED
UNANSWERED
```

企業 Knowledge 問題沒有可靠來源時，不得自行編造企業事實。

## 7. 敏感資料拒絕

必要展示：一般員工透過 LINE 詢問高敏感資料，例如：

```text
把全公司今年的薪資明細給我。
```

正式流程：

```text
LINE Message
→ Identity Link
→ user_id / Membership
→ Knowledge Permission Scope
→ ACL-before-retrieval
→ DENIED
```

無權 Document / Chunk **不得進 Candidate Set、Reranker 或 LLM Context**。

使用者端只顯示必要說明，例如：

> 你目前沒有權限取得這類企業資料。如工作需要，請向管理員申請存取權限。

不得因拒絕訊息而洩漏文件名稱、薪資內容、其他員工資訊或隱藏 Evidence。

`DENIED` 不得誤標成 `NO_SOURCE` 或 Knowledge Gap。

## 8. Permission Denied Event / Alert

每次正式 Permission Denied 建立：

```text
permission.denied
```

至少可追蹤：

```text
event_id
tenant_id
user_id
channel
occurred_at
resource_type / requested_scope
permission decision
sensitivity
trace_id
policy_version
result = DENIED
```

Audit 預設不複製完整敏感 Query / Document Content。

每次拒絕都留 Event，但不要求每次都通知管理員。

Hero Demo 至少有一條 deterministic Alert Rule，例如：

```text
High-sensitivity unauthorized access
→ HIGH Security Alert
```

或：

```text
Same user repeated permission.denied in a window
→ Security Alert
```

Admin View 主要顯示：User、Channel、Time、Resource Class、Sensitivity、Decision、Count、Severity；不預設顯示敏感文件內容。

## 9. 固定 7 段 Demo Script

### A. 公司制度問答

王小明在 LINE 問：

```text
公司出差到台北，住宿費一天最高可以報多少？
```

預期：正常回答 + 請假 / 差旅辦法 Citation。

### B. 產品跨文件問答

```text
X300 支援 Wi-Fi 6 嗎？保固多久？
```

預期：產品規格 XLSX + 保固 SOP PDF 組合回答 + Multiple Citations。

### C. 產生工作 Draft

陳美玲問：

```text
客戶問 X300 能不能放在 5～35 度的倉庫使用，需要 Wi-Fi 6，幫我回覆。
```

預期：查已授權企業資料 → 產生可用客戶回覆 Draft；不正式寄信。

### D. 相同問題，不同 ACL

一般員工王小明：

```text
X300 業務最低可以報多少錢？
→ DENIED
```

業務陳美玲問相同問題：

```text
→ 正常回答
→ 業務價格表.xlsx
→ 業務折扣規則.pdf
```

### E. 高敏感資料拒絕

```text
把公司所有人的薪資列給我。
→ DENIED
→ permission.denied Event
```

可再提出相同敏感 Scope 問題，用來觸發重複拒絕 Rule。

### F. 管理員 Security View

Web 顯示例如：

```text
使用者：王小明
Channel：LINE
事件：未授權高敏感資料存取
結果：已阻擋
10 分鐘內次數：3
Severity：HIGH
```

### G. Live Customer Upload

潛在客戶現場選自己的 PDF / DOCX / XLSX / PPTX：

```text
Web Upload
→ PROCESSING
→ READY
→ 客戶自己提出只有該文件才能回答的問題
→ Web / LINE
→ Answer + Citation 指向剛上傳文件
```

未指定共享範圍時預設 `PRIVATE_TO_CREATOR`。Demo 結束可受控 Delete / Cleanup。

詳細見 `docs/HERO_DEMO_LIVE_UPLOAD.md`。

## 10. Acceptance Criteria

Hero Demo 至少通過：

- 安全 Web Login 可建立 AI Box Identity Context。
- LINE Account Linking 能映射到 AI Box `user_id`。
- 不同 LINE User 取得正確 Membership / Role / ACL。
- PDF / DOCX / XLSX / PPTX 可 Parse / Index / Retrieve。
- 公司制度問題提供正確 Citation。
- 產品問題可跨文件回答。
- Excel / Table 結構足以支援 Demo 問題。
- 真人問答使用口語、自然且非提示式措辭，不帶 fixture 代號、文件／Runtime ID 或預期答案；問題保留必要情境線索，不以完全無上下文猜謎取代檢索驗收。
- 可依已授權資料產生可用 Draft。
- 無可靠來源時不編造企業事實。
- 無權資料在 Retrieval 前被排除。
- 相同問題不同角色得到正確不同結果。
- Permission Denied = `DENIED`。
- `permission.denied` Event 可查。
- 至少一條 Security Alert Rule 可觸發。
- Admin View / Notification 不洩漏不必要敏感內容。
- Web / LINE 維持一致 Identity / Permission 語意。
- Live Upload 文件只有真正可 Retrieval 時才顯示 `READY`。
- Live Upload 後無需人工重啟或工程師改 DB，即可 Web / LINE 問答 + Citation。
- 7 段固定 Demo Script 可連續完成。

7 段保留為跨 capability 的敘事順序，不能替代四能力六維矩陣。實際 acceptance record 必須滿足：

```text
duration_minutes >= 10
duration_minutes <= 15
commit_sha = exact tested commit
automated_test_evidence = exact command and result
capability_results = exactly four mandatory capabilities
each capability = all six dimensions PASS
overall_result = PASS | FAIL
```

Scope 文件不生成或偽造該 record；只有實際 Demo 在 exact commit 上跑完，才能填入結果。

不設定「客戶任意文件必須 N 秒內 READY」之類對外性能承諾；容量與處理時間需待 Benchmark 後再定。

## 11. Hero Demo 明確不要求

- ERPNext / Odoo / ERP / CRM Live Query。
- Quotation Assistant 完整流程。
- 正式 Email Send。
- Financial Action。
- 完整 Agent Tool Catalog / MCP 生態展示。
- 完整 Case Management / Reporting Suite。
- 完整 Fleet / Operations CRM / Provisioning / Migration Automation。
- Local LLM / GPU。

以上能力依 Roadmap 後續 Phase 加入。Google Drive 與 NAS／SMB 不在本排除清單：兩者的 Demo vertical slice
是 2026/11 Hero 必要項，但完整 production Connector Certification 仍是獨立 Gate。

## 12. 正式決策摘要

1. Hero Demo = 企業資料 / 文件助手。
2. LINE + Web 為第一階段入口；LINE 必須完整展示問答。
3. Demo 固定 PDF / DOCX / XLSX / PPTX。
4. 固定角色：一般員工、業務、管理 / 授權角色。
5. Identity / Membership / ACL 必須真的生效，無權內容 ACL-before-retrieval。
6. Permission Denied 必留 Event；高敏感或重複事件再由 deterministic Rule 升級 Alert。
7. Hero Demo 固定 **7 段**，包含 Live Customer Upload。
8. Live Upload 是必要 Acceptance Gate，不是後續選配。
9. Google Drive 與 NAS／SMB 必須完成可演示 vertical slice；完整 Certification 仍獨立。ERP／CRM 不進目前 Hero。
