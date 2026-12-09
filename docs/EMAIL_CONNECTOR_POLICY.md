# Email Connector / Outbound Mail Policy

本文件定義 AI Box 對企業郵件讀取、草稿與正式寄送的責任邊界。

**Release Timing：** Hero Demo / Enterprise Knowledge v1 不要求正式 Email Read / Send Connector；Hero Demo 的客戶回覆只需產生 Draft。Email / Teams 等 Channel 依 Roadmap / 付費需求後續進入產品。當 Email Connector 正式啟用時，從第一個版本起遵守本 Policy；本文件不得自行擴張目前 Knowledge Release Gate。

## 1. 正式原則

AI Box 不作為客戶正式 Mail Server，也不以 AI Box 自有 SMTP 身分替客戶寄送一般企業郵件。

正式寄信應透過客戶既有郵件系統與客戶授權的 Mailbox / Sender Identity 執行，例如：

- Google Workspace / Gmail
- Microsoft 365 / Outlook / Exchange Online
- 客戶其他可支援標準 API / OAuth / SMTP Submission 的企業郵件系統

AI Box 負責：

```text
產生內容 / Draft
→ Identity / RBAC / Policy
→ Action / Approval
→ Email Connector
→ Customer Mail Provider
→ Recipient
```

郵件供應商與客戶 Mailbox 才是正式寄送端。

## 2. 支援的 Sender Model

Email Domain 初次正式產品化的資料模型應支援：

- `USER_MAILBOX`：以特定使用者自己的企業信箱寄送
- `SHARED_MAILBOX`：例如 `sales@company.com`、`service@company.com`
- `SERVICE_MAILBOX`：由客戶明確建立供 Workflow / Automation 使用的專用信箱

AI Box 不得讓 LLM 任意指定 `From` Address。

每個可使用的 Sender Identity 必須預先登記並綁定：

- `tenant_id`
- `mail_connector_id`
- `mailbox_id`
- `sender_type`
- `from_address`
- `allowed_user / role / workflow scope`
- `credential_ref`
- `status`

若 Provider 支援 Send As / Send on Behalf / Delegated Permission，必須由客戶郵件管理員在原郵件系統授權，AI Box 不自行模擬或繞過。

## 3. Connector 實作偏好

正式整合優先使用 Provider API / OAuth：

### Google Workspace / Gmail

優先使用 Google OAuth / Gmail API Adapter。

### Microsoft 365 / Outlook

優先使用 Microsoft Entra OAuth / Microsoft Graph Mail Adapter。

### 其他郵件系統

可透過標準 Connector Adapter 支援 OAuth API 或受控 SMTP Submission；是否啟用依客戶郵件系統與安全政策決定。

AI Box 不自建一般 Internet-facing MTA，不負責替客戶經營 MX、SPF、DKIM、DMARC 或 Mail Reputation。

## 4. Secret / Credential

OAuth Refresh Token、Client Secret、App Credential、SMTP Credential 等一律透過 SecretStore 管理。

業務資料表只保存：

```text
credential_ref
```

Dify / n8n 不應保存可直接繞過 AI Box Action Engine 的正式 Mail Credential。

正式寄信建議路徑：

```text
n8n / Dify / User
→ AI Box Email Action API
→ Policy / Approval
→ Email Connector
→ SecretStore
→ Gmail / Microsoft Graph / Customer Mail Provider
```

第三方 Runtime 內建 Gmail / Outlook Node 可用於開發或非正式測試；正式受控寄信不得因此繞過 AI Box Policy / Approval / Audit。

## 5. Email Action Model

`EMAIL_DRAFT`：

- `effect = DRAFT`
- 沒有正式外部 Side Effect
- 可依 Tenant Policy 自動產生

`EMAIL_SEND`：

- `effect = WRITE`
- 屬正式 External Side Effect
- 預設 `approval_mode = USER_CONFIRM`
- Tenant 可對明確 trusted workflow / sender / recipient scope 設定為 `NONE`
- 高敏感內容、大量寄送、特殊外部網域等可提升 Risk / Approval Requirement

正式寄送必須建立 Action Record 並遵守 `docs/ACTION_POLICY_ENGINE.md`。

## 6. Approval Preview

需要確認時，使用者應看到足以判斷影響的寄送預覽，例如：

- From
- To / Cc / Bcc
- Subject
- Body Preview
- Attachment List
- Sender Mailbox
- Workflow / Initiator

Approval 必須綁定寄送 Payload Hash。收件者、主旨、本文或附件在批准後有變更，原 Approval 失效。

## 7. Idempotency / Duplicate Send Protection

正式寄送必須有：

- `action_id`
- `idempotency_key`
- `provider_message_id` / `external_result_id`
- execution status

發生 timeout 或回應不明時不得直接重新寄送；先進入 `UNKNOWN` / reconciliation，盡可能確認 Provider 是否已建立 / 送出該 Message，再決定是否重試。

## 8. User Identity 與 Sender Identity 分離

`user_id` 代表 AI Box 人員身分；`mailbox_id / from_address` 代表郵件寄件身分，兩者不得視為同一物件。

例如同一位業務人員可以被允許：

```text
usr_001
├─ own mailbox: amy@company.com
└─ shared mailbox: sales@company.com
```

是否能用哪個 Mailbox 由 AI Box Policy + 客戶 Mail Provider Permission 共同限制。

## 9. 離職 / 停權

Tenant Membership 被停用後，該 User 不得再透過 AI Box 使用其個人或角色授權的 Mail Sender Identity。

對 Shared / Service Mailbox 的權限依 Role / Workflow Policy 重新計算，不依已離職 User 的舊授權繼續使用。

客戶郵件系統的帳號停權 / Token Revoke 仍由客戶 IdP / Mail Provider 執行；AI Box 應能偵測 Connector Authentication Failure 並產生必要 Event，依 deterministic Rule 形成 Alert。只有 Case Domain 已正式啟用且符合規則時才建立 / 關聯 Case，不能因本文件存在就要求目前版本先完成 Case Management。

## 10. Audit

正式寄信至少記錄：

- action_id
- tenant_id
- user_id / workflow_id
- mail_connector_id
- sender mailbox reference
- recipient summary
- subject / content metadata（依 Logging / Data Protection Policy）
- attachment metadata
- approval record
- provider result / message id
- sent_at
- status / error / reconciliation

Audit 不保存 OAuth Token、Password 或其他 Secret 明文。

## 11. 產品邊界

AI Box 可以提供「AI 協助寫信、摘要信件、建立回覆草稿、自動 Workflow、批准後寄送」等能力。

客戶正式郵件仍由客戶自己的 Gmail / Microsoft 365 / 企業郵件系統寄出，讓寄件身分、企業郵件政策、寄件備份、郵件稽核與網域信譽維持在客戶既有平台。
