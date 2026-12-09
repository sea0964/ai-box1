# Configuration Change Audit / 設定變更管理

本文件定義 AI Box 對重要設定、Policy、Permission 與營運參數的版本化與變更稽核語意。

完整 Configuration Change UI / Restore Portal 屬後續 Governance Domain；**不阻塞 Hero Demo / Enterprise Knowledge v1**。目前 Release 只對已實作且會影響 Permission、安全、Knowledge、Backup、Update 等正式狀態的變更留下必要 Audit / Version Metadata。

## 1. 目標

重要變更應能回答：

```text
誰改的
何時修改
改了哪個 Resource
修改前 / 後
結果
Reason（適用時）
使用的 Policy / Version
```

不得只保存「目前設定」。

## 2. 需要 Audit 的設定

當對應能力已進入產品時，至少考慮：

- RBAC / Role / Permission
- Knowledge ACL
- Model / Provider
- Knowledge Source / Connector
- Approval / Action Policy
- Backup / Update Policy
- Identity / SSO Policy
- Retention / Reporting / Risk Rule
- Remote Maintenance / Telemetry

Release 尚未實作的 Domain 不需要為了本文件提前建立完整 Change Management UI / Table。

## 3. Change Record

建議共通 Metadata：

```text
change_id
tenant_id
resource_type
resource_id
operator_id
source
changed_at
before
after
reason
result
risk_level
policy_version
trace_id
```

`deployment_id / instance_id / related_case_id / related_shell_session_id` 等只在相關 Domain 啟用時加入。

`before / after` 不得因 Audit 而保存 Secret 明文；Secret 只保存名稱、Version、Status、Fingerprint 等必要 Metadata。

## 4. Versioning

重要設定使用 Stable ID + Version，讓歷史回答、Action、Audit 或 Evaluation 能回查當時的設定。

例如：

```text
v10 Approval = USER_CONFIRM
v11 Approval = ROLE_APPROVAL
v12 Approval = NONE
```

Restore Previous Version 不能覆蓋歷史；若恢復 v10 內容，應建立新的 v13。

## 5. Restore Boundary

Configuration Restore、Data Restore、撤銷已發生的 Business Side Effect 是不同操作。

例如已送出的 Email、已建立 ERP Transaction、已付款、已刪除資料不能只靠設定 Rollback 撤銷。

## 6. Risk

設定變更由 deterministic Policy / Risk Rule 判斷。

高影響例子：

- 擴大 Knowledge ACL
- 降低 Approval 要求
- 開啟敏感資料存取
- 關閉 Backup
- 修改高權限 Identity / Permission
- 啟用正式外部 Side Effect

可依 Policy 要求 Re-auth、MFA、Reason、`ROLE_APPROVAL`；`MANAGER_APPROVAL` 仍為後續能力。

正式enum使用`TWO_PERSON`；它只允許已由對應Domain／operation manifest獨立批准的封閉操作，不能因enum存在而替未實作能力新增授權。

AI 可解釋風險，但不能降低 Risk / Permission / Approval Requirement。

## 7. Fleet / Remote Maintenance

未來 Fleet / Remote Maintenance 產品化後，其設定變更同樣必須進 Configuration Audit；Vendor Staff 身分不得成為 Audit 旁路。

完整 Remote Shell / Case Integration 不屬 Sellable v1 前置條件。

## 8. Enterprise Knowledge v1

目前至少要確保以下已實作變更可追查：

- Membership / Role / Knowledge ACL
- Knowledge Source / Scope / Authorization Metadata
- Model Endpoint Configuration Metadata
- Backup / Update 重要設定
- Security / Alert Rule 重要設定（若可調整）

不要求先建立完整通用 Diff Viewer、Restore Portal、Report Schedule Versioning、Fleet Change Timeline 等後續 UI。

## 9. 正式原則

- 重要正式設定使用 Stable ID / Version / Audit。
- Audit 不保存明文 Secret。
- Restore 建立新 Version，不刪除歷史。
- 高風險變更使用 deterministic Policy。
- `TWO_PERSON`只在對應Domain Review與明確操作邊界批准後啟用，不由公開候選準備或一般設定UI取得執行權。
- 完整 Change Management Platform 依 Roadmap 後續產品化。
