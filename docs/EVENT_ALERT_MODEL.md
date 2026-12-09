# Event / Alert / Notification / Case Model

本文件定義 AI Box 跨模組共用的 Event / Alert / Notification / Case 長期語意。**本文件中的完整 Lifecycle、Notification Hub、Case、Risk Finding、Escalation 等能力不代表 Enterprise Knowledge v1 必須一次全部實作。**

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Release Gate 與 `docs/ROADMAP.md` 為準。

Hero Demo / Enterprise Knowledge v1 只需完成對應 Release Gate 明確要求的最小 Event / Alert / Admin Visibility / Notification Capability；完整 Case、Risk Review、On-call Escalation 與 Vendor Operations Integration 依 Roadmap 後續產品化。

## 1. 四層正式語意

```text
Event
→ Alert（符合 deterministic rule 時）
→ Notification（需要實際通知時）
→ Case（需要人員持續追蹤時）
```

- `Event`：已發生的原始事實。
- `Alert`：需要關注、ACK、聚合或 Recovery Tracking 的狀態。
- `Notification`：向指定 Recipient / Channel 發送的一次實際訊息投遞。
- `Case`：需要人員持續負責、調查、處理與結案的工作物件。

因此：

- Event 不一定產生 Alert。
- Alert 不一定產生 Notification。
- Alert 不一定建立 Case。
- 一個 Alert 可以產生多筆 Notification Delivery。
- 一個 Case 可以關聯多個 Alert。

AI Risk Review 可以形成 `Risk Finding`，但正式 Alert 仍須經 deterministic Alert Rule；AI 不直接決定 Notification / Case。

## 2. Canonical Event Envelope

長期 Canonical Event 至少可表示：

```text
event_id
event_type
schema_version
occurred_at
tenant_id
customer_id            optional
deployment_id          optional
instance_id            optional
actor_type
actor_id               optional
source
severity
trace_id               optional
correlation_id         optional
resource_type          optional
resource_id            optional
sensitivity
payload
```

Event / Alert Severity：

```text
INFO
LOW
MEDIUM
HIGH
CRITICAL
```

Case Priority 使用自己的 `P1 / P2 / P3`，不得和 Severity 混用。

Event Payload 依 Domain 使用版本化 Schema；不因 Audit / Event 方便就複製不必要的敏感原文。

### 2.1 Event Type 命名規則

正式 `event_type` 使用**小寫點分隔**的穩定名稱：

```text
<domain>.<verb>
<domain>.<object>_<verb>   # 需要額外物件語意時
```

常用動詞統一：

```text
started
succeeded
failed
blocked
denied
created
updated
deleted
changed
restored
revoked
expired
```

同一 Domain 的終端成功事件統一使用 `.succeeded`，不再混用 `.completed / .success / .passed` 表示相同語意；若某事件本身是「測試結果」，例如 Restore Test，可保留更具體的 `.passed / .failed`，但需在該 Domain 明確定義。

事件名稱一旦成為正式 Contract，後續重新命名需透過 Schema / Event Version 與相容性處理，不可只改字串讓既有 Alert Rule、Reporting 或 Audit 查詢失效。

## Security Event View access audit v1

`security.event_viewed`（schema_version=1）表示目前 Tenant 的 `TENANT_ADMIN` 成功讀取
Security Event View。Actor 必須是該次已驗證的 Product User；保存目前 tenant_id、actor_type=USER、
actor_id、occurred_at、source=gateway、resource_type=security_event_view、severity=INFO、
sensitivity=STANDARD。Payload 只含 `result=SUCCESS` 與 `returned_count`（0..100），每次成功請求
只寫一筆；先完成 Audit transaction 才傳回資料，不複製被查看事件、問題、文件內容或 Secret。

非管理員在讀取事件前拒絕，沿 `permission.denied`（schema_version=1），同一 Tenant／User，
resource_type=security_event_view，payload只含 result=DENIED、requested_scope=SECURITY_EVENT_READ、
channel=WEB_API。此介面不能修改、刪除、ack、關閉或升降原事件；單純查看不觸發 Alert、
Notification 或 Case，也不新增 repeated-denial 門檻。這是既有敏感Audit查看責任紀錄，
不代表完整Security Alert／Hero Gate已完成。

## Event naming examples

例如：

```text
permission.denied
backup.started
backup.succeeded
backup.failed
update.started
update.succeeded
update.failed
connector.auth_failed
connector.auth_restored
tool.schema_changed
```

## 3. Event

Event 是事實，例如：

```text
permission.denied
backup.succeeded
backup.failed
connector.auth_failed
connector.auth_restored
identity.login_failed
update.succeeded
update.failed
```

Event 本身不代表一定需要人員介入。

### 3.1 Permission Denied

任何正式 RBAC、ACL、Resource Scope、Field Permission 或 Authentication Assurance 拒絕，應建立：

```text
permission.denied
```

至少保留：

```text
tenant_id
actor_id / user_id
source_channel
resource_type / resource_ref
requested_scope
policy / acl decision
sensitivity
trace_id
result = DENIED
```

Query 原文、Document 內容、薪資內容、Secret 或其他高敏感 Payload 不因建立 Event 就預設完整保存；優先保留必要 Metadata、分類與 Evidence Reference。

Enterprise Knowledge public Query的same-Tenant ACL拒絕使用`requested_scope = KNOWLEDGE_QUERY`，
resource只保存KnowledgeBase Stable ID，並以同一Query trace關聯已持久化的`DENIED` Assistant
Message。Payload只保存policy / channel / result與bounded Product ID；不保存question、Conversation /
Message content、Evidence text、Runtime ID、Prompt或raw error。

Knowledge Retrieval 場景必須 ACL-before-retrieval：無權 Document / Chunk 不得先進 Candidate Set、Reranker 或 LLM Context 再拒絕。

Knowledge metadata / upload status 的指定資源讀取若因 ACL 拒絕，仍建立
`permission.denied`，但公開 API 可與 not-found 共用 404 以避免資源存在性洩漏。只有已確認
same-Tenant target 存在的 ACL decision 才記正式 Denied；Event payload 使用 bounded Stable
ID、`requested_scope = KNOWLEDGE_READ_STATUS`、policy / channel / result，不保存 title、filename、
文件內容、raw failure 或 Runtime ID。

Manual Upload creator cleanup 使用：

```text
document.cleanup_requested
document.cleanup_succeeded
document.cleanup_failed
```

creator authorization refusal 仍是 `permission.denied`，requested scope 固定
`KNOWLEDGE_DELETE_OWN`。Cleanup Event 只保存 Tenant / Document Stable ID、actor、bounded reason /
status；不得保存 title、filename、Original path / key、Runtime ID、credential 或 raw error。

LINE Account Linking使用：

```text
identity.linked
identity.link_failed
identity.link_revoked
identity.link_rebound
```

Event只在signature-verified official Account Link /受控Web revoke-rebind path建立；保存Tenant、actor、
Identity Link / Channel Binding Product ID、bounded result / reason code與trace。不得保存raw nonce、
`nonce_digest`、`handoff_digest`、redirect commit timestamp、flow ID、encrypted capsule/ticket、official link
token、LINE user ID、webhook body、reply token、LINE message、Channel Secret / Access Token或raw provider
error。Expired/PENDING session cleanup不因每筆都產生Alert；replay / issuer /
binding mismatch可依deterministic rule升級Security Alert。

Product service正式payload固定為bounded Product IDs/result/reason：`identity.linked`可保存binding ID、
Membership ID與`LINKED`；`identity.link_failed`可保存link session ID、binding ID與固定reason code。
Unknown nonce / destination mismatch不建立Tenant Event，因為不可安全歸屬。exact duplicate不得建立第二筆
Event。payload一律禁止LINE user/provider subject、destination、raw nonce/digest、link token、webhook ID /
body/signature、reply token、credential或raw exception。

同一stable IdentityLink的正式lifecycle固定為
`identity.linked → identity.link_revoked → identity.link_rebound → identity.link_revoked ...`。
新`identity.link_rebound`以`prior_authority_event_id`引用exact preceding revoke；新版revoke同樣引用前一筆
linked或rebound authority。既有第一次revoke的`linked_event_id`維持相容，但不得用時間排序猜測authority。
rebound Event只保存`schema_version=1`、binding ID、Membership ID、prior authority Event ID與`REBOUND`；
不得保存LINE subject、nonce／digest、handoff、reply token、webhook body／signature或credential。
`identity.linked`與`identity.link_rebound`固定`schema_version=1`；既有`identity.link_revoked` v1只允許
initial linked→first revoke相容輸入，新實作一律產生`identity.link_revoked` v2，且
`prior_authority_event_id`必須引用exact preceding linked或rebound Event。歷史Event不得重寫。

Webhook transport rejection（missing/invalid signature、oversize、signed malformed payload、inactive/unresolved
binding或destination mismatch）只回bounded request-local HTTP error並可累計不含payload的operator metric；
不得建立Tenant Product Event，以免unverified request造成Event spam或Tenant existence oracle。只有完成
signature verification且能由既有Product session安全歸屬的account-link outcome，才由Product service依上述
contract建立bounded Event。

Handoff capability switch、key-policy/compromise、cache probe與restore fence是deployment/release Audit evidence，
不是Tenant Event。記錄actor/service、fixed reason/result、incident/reference、non-secret generation、release SHA、
node/probe summary與time；不得記raw key、version inventory、exact fence、token/cookie/nonce/digest。

## 4. Hero Demo / Enterprise Knowledge v1 Minimum

目前 Release 必須完成：

```text
permission.denied Event
+
至少一條 deterministic Security Alert Rule
+
Admin Security Event / Alert View
```

Hero Demo 至少可採其中一條：

```text
high-sensitivity unauthorized access
→ HIGH Security Alert
```

或：

```text
same user repeated permission.denied within a window
→ Security Alert
```

一般單次、低風險且符合預期的 Permission Denied 只保留 Event，不強制 Alert / Notification，避免 Alert Fatigue。

Sellable v1 另外需要必要 Application / Source / Model / Backup Health Event / Alert；LINE 只在該加購已採購並啟用時納入，但**不要求完整通用 Alert Platform、Notification Hub、Case Suite、Risk Finding Engine 或 On-call Escalation 才能交付。**

## 5. Alert 長期模型

完整 Domain 正式產品化時，Alert 至少可表示：

```text
alert_id
alert_type
severity
status
dedup_key
first_seen_at
last_seen_at
event_count
tenant_id / deployment_id / instance_id
resource_type / resource_id
summary
recovery_condition
acknowledged_at / acknowledged_by
resolved_at
```

Lifecycle：

```text
OPEN
ACKNOWLEDGED
SUPPRESSED
RESOLVED
```

`ACKNOWLEDGED` 只代表有人看到 / 接手，不代表問題已恢復。

完整 Alert Engine 可支援：

- Deduplication
- Grouping
- Repeat Suppression
- Threshold / Duration
- Cooldown
- Recovery Detection
- Escalation

這些是 Domain 長期規則；目前 Release 只實作實際 Acceptance 需要的最小集合。

## 6. Recovery

恢復本身也可以形成 Event，例如：

```text
connector.auth_restored
instance.online
backup.succeeded
```

完整 Alert Engine 依 `recovery_condition` 把 Alert 轉為 `RESOLVED`。

Security / Permission Alert 的 Recovery 可依 Rule 定義，例如 Cooldown Window 內沒有新事件，或經管理員 Review 後關閉。

## 7. Notification 長期模型

Notification 是一次實際投遞，不是 Alert Lifecycle。

完整 Delivery Status 可使用：

```text
PENDING
SENDING
DELIVERED
FAILED
RETRYING
SUPPRESSED
CANCELLED
```

完整 Notification Metadata 可包含：

```text
notification_id
source_type
source_id
tenant_id / deployment_id / instance_id
channel
recipient_ref
template_id / template_version
created_at
sent_at
delivery_status
provider_message_id
error_code
retry_count
```

Security Notification 遵守資料最小化。通常只需要 User、Time、Channel、Resource Class、Sensitivity、Decision、Count、Severity；不附上受保護文件全文、Secret 或完整敏感 Query。

Hero Demo / Sellable v1 只需要 Release Gate 指定的最小管理員可見性 / 通知能力，不要求先完成 Email + LINE + Teams + Slack + Telegram 多通道 Notification Hub。

## 8. Alert Rule 與 Notification Rule 分離

長期正式模型：

```text
Alert Rule
→ 決定什麼狀況成為 Alert

Notification Rule
→ 決定通知誰、用什麼 Channel、何時重複 / 升級
```

兩者不得硬綁。

這讓同一種 Alert 可以依 Tenant / Deployment / Support Policy 使用不同通知方式，而不改變 Alert 本身。

## 9. Risk Finding

`Risk Finding` 是 Reporting / Audit 對 Event / Metric / Audit Record 做 Rule + AI Review 後形成的分析結果。

它必須帶 Evidence Reference，例如：

```text
event_id
metric reference
audit record
alert_id
```

Risk Finding 可以作 Alert Rule 輸入，但不能自行繞過 Rule 直接建立正式 Notification / Case。

Risk Finding Engine 屬後續 Governance / Reporting 能力，不阻塞 Enterprise Knowledge v1。

## 10. Case

Case 表示需要持續人工追蹤的工作。

Case 可由 Alert、Support Request、Security Review 或人工建立；不是所有 Alert 都建立 Case。

Case 使用自己的 Priority：

```text
P1
P2
P3
```

完整Case Suite屬後續Domain，需另外審查；它不阻塞Hero Demo / Enterprise Knowledge v1。

## 11. Customer Data Plane / Vendor Control Plane Boundary

Customer Data Plane 可保存完整 Event / Alert / Audit Context。

未來 Vendor Control Plane 預設只同步必要 Operational Metadata，例如：

```text
alert_id
alert_type
severity
status
first_seen_at
last_seen_at
tenant_id / deployment_id / instance_id
resource_ref
summary_class / error_class
```

不得因 Fleet / Operations CRM 需要告警，就把 Conversation、Knowledge、ERP Payload、Email Body、Secret 或高敏感 Event Payload 全量同步到中央。

完整 Vendor Alert / Case / On-call Platform 依 Roadmap 後續產品化。

## 12. Data Model Direction

長期可逐步建立：

```text
events
risk_findings
alerts
alert_events
alert_acknowledgements
alert_status_history
notification_channels
notification_rules
notification_templates
notification_deliveries
cases
case_links
```

這是 Domain Model，不代表目前 Sprint 要一次建立全部 Table。

目前實際 Schema 只建立 Release Gate 與 `docs/DEVELOPMENT_SPRINT_PLAN.md` 需要的部分。

## 13. 正式摘要

1. Event、Alert、Notification、Case 使用不同正式語意。
2. Event 不一定 Alert；Alert 不一定 Notification / Case。
3. 正式 Event Type 採小寫點分隔；同義成功事件統一使用 `.succeeded`，避免多套 Event Contract。
4. AI Risk Finding 必須有 Evidence，且不能繞過 deterministic Alert Rule。
5. Permission Denied 一律建立必要 Event；高敏感或重複事件才依 Rule 形成 Alert。
6. Alert / Notification 不保存不必要敏感內容。
7. Hero Demo / Sellable v1 只完成 Release Gate 所需最小 Event / Alert / Admin Visibility。
8. 完整 Risk Finding、Notification Hub、Case、On-call、Vendor Alert Platform 後續依 Roadmap 產品化。
9. Domain 文件中的完整 Lifecycle / Table / Channel 清單不得自行擴張目前 Release Gate。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 evidence

V2 Event 只保存 bounded outcome 與不可逆 reference，可記錄 intent version、reason code、Audit reference與不含秘密的 attempt correlation。不得保存 raw LINE subject、Provider token、nonce、handoff bearer、redirect ticket或原始 Provider payload；重複 webhook不得增加 terminal Event。
