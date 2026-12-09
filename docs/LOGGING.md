# Conversation Audit / Knowledge Gap / Issue Classification

本文件定義 AI Box 的對話可追蹤性，以及 `Knowledge Gap`、Technical Issue、Security Event 的分類規則。實際 Release 必做範圍依 `docs/SPECIFICATION_AUTHORITY.md`；本文件不得自行擴張 Hero Demo 或 Enterprise Knowledge v1。

## Conversation Audit

Web、LINE 與後續 Channel 的正式互動應使用穩定 `conversation_id / message_id / trace_id`，並可關聯：

- `tenant_id / user_id / membership / channel`
- Answer Status
- Model / Provider Metadata（可取得時）
- Knowledge Retrieval / Citation
- Tool / Connector Call（若有）
- Permission Decision
- Error / Result Metadata
- Runtime / Policy / Knowledge Version

Secret 不得因 Audit 而進入一般 Log。對話內容本身屬客戶敏感資料，查看他人內容受 RBAC 與 Audit 控制。

LINE Account-Link普通access/application log不得保存raw link token、raw nonce、encrypted handoff/redirect
ticket、`handoff_digest`、`nonce_digest`、cookie、URI fragment、confirm/form body、OIDC callback code/state/query或official
redirect `Location`。可以保存bounded Product trace / route / status / failure category，但不得保存LINE subject、
destination、credential或provider raw error；exception與typed object `repr`同樣適用。Non-secret flow ID也不進
ordinary log，避免跨request correlation被擴散；只在bounded request-local比較。

Handoff enabled / key-policy / restore-fence / cache-probe的operator log只可寫fixed action/result、
non-secret config generation、release SHA與bounded node count；不寫exact fence、key/version inventory、
environment value或任何token/cookie/nonce/digest。完整證據進deployment/release Audit，不靠普通log充當SOT。

## 正式分類

### Knowledge Gap

只用於「缺少或無法可靠取得企業知識」的情況，例如：

- `NO_SOURCE`
- 因 Evidence 不完整形成的 `PARTIAL`
- 因來源不足形成的 `UNVERIFIED`
- 因企業知識不足形成的 `UNANSWERED`
- 重複問題顯示現有 SOP / FAQ / 文件確實缺漏

Knowledge Gap 可以保存問題分類、發生次數、相關 Knowledge、狀態與解決方式，供管理員補文件或修正 Knowledge。

### Technical / Connector Issue

`TOOL_FAILED`、ERP / CRM / API Timeout、Connector Authentication Failure、Parser Runtime Failure、Model Provider Failure 等屬技術或整合問題。

它們可以進 `Issue Queue`、Event / Alert / Case，但**不得統計為 Knowledge Gap**，否則會錯誤地告訴管理員「公司缺文件」。

### Permission / Security Event

`DENIED` 表示權限或安全政策拒絕：

```text
DENIED
→ permission.denied Event / Audit
→ deterministic Alert Rule（需要時）
```

`DENIED` 永遠不屬 Knowledge Gap。

### User Feedback

「沒有解決」或負面回饋先形成 Quality / Feedback Issue。只有確認根因是缺少企業 Knowledge 時，才轉成 Knowledge Gap；若根因是 Parser、Tool、權限、模型或 UI，應分類到相應 Issue。

## Knowledge Gap Lifecycle

建議狀態：

```text
OPEN
REVIEWING
RESOLVED
IGNORED
```

典型流程：

```text
Question
→ NO_SOURCE / knowledge-caused PARTIAL
→ Knowledge Gap
→ 管理員補充 / 修正 Knowledge
→ Regression Test
→ RESOLVED
```

解決後要能關聯新增 / 修改的 Document、Knowledge Source 或 Policy；不能只人工按「Resolved」。

## 管理介面

管理介面應把三類工作分開顯示：

- Knowledge Gaps：缺 SOP / FAQ / 文件。
- Technical Issues：Tool / Connector / Parser / Model 等故障。
- Security Events：Permission Denied、敏感資源存取等。

這三類可共享 Event / Issue 基礎資料模型，但 Dashboard 與統計語意不得混用。

## Retention / Privacy

Conversation、Trace、Gap、Issue 的保存遵守 `docs/RETENTION_EXPORT_POLICY.md`、Conversation Visibility 與 Data Protection Policy。Audit 優先保存必要 Metadata；Query / Payload 原文是否保留由 Tenant Policy 控制，避免安全紀錄變成額外敏感資料副本。
