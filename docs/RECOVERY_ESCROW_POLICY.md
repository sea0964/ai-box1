# Recovery Escrow Policy

本文件定義 Tenant Secret Recovery Key、Vendor Escrow、Restore 使用與權限分離的正式安全語意，適用目前兩種正式交付模式：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE
ON_SITE
```

SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved；未來啟動不得放寬本 Recovery boundary。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。完整 Escrow Automation 不阻塞 Hero Demo / Enterprise Knowledge v1；已啟用 SecretStore 的 Release 仍必須有可驗證 Recovery Path。

## 1. Recovery Model

每個 Tenant 使用獨立 Recovery Boundary，不存在跨客戶共用、可一次解密全部 Tenant Secret 的 Global Recovery Key。

可支援：

```text
CUSTOMER_AND_VENDOR_ESCROW
CUSTOMER_ONLY
CUSTOMER_KMS
SAAS_MANAGED_KMS
```

具體模式依 Delivery / Contract / Security Profile 選擇。`SAAS_MANAGED_KMS` 代表由 AI Box 管理 KMS / Key Boundary，不代表多 Tenant 共用同一 Plaintext Master Key。

## 2. Key 與 Backup 分離

```text
Customer / Tenant Backup + no Recovery Key
→ 不應直接解密 Tenant Secret

Recovery Escrow + no Customer / Tenant Backup
→ 不應取得完整 Tenant Business Data
```

Backup Payload 可包含 ciphertext / wrapped key / key metadata，但不得包含 Plaintext Recovery Key。

## 3. Credential / Security Domain 分離

至少分離：

```text
Recovery Escrow Credential
Fleet Device Credential
Remote Shell Credential
Backup Target Credential
Customer Cloud Credential
SecretStore Runtime Credential
SaaS KMS / Platform Credential
```

Fleet / Support / Remote Shell / Billing 權限不等於 Recovery Escrow 權限。

## 4. Delivery-specific Key Boundary

### Cloud Private / On-site

可使用 Customer-held Key、受限 Host Secret / OS Secret Injection、Customer KMS 或經正式方案批准的 Vendor-assisted Escrow。Master / KEK 不與 PostgreSQL ciphertext 同庫明文保存。

### SaaS

SaaS 可以使用 Managed KMS / Key Vault / HSM 類能力，但至少要求：

- Tenant Key Reference / Key Version 可追蹤。
- Cross-tenant Unwrap 被 IAM / Key Policy / Application Tenant Context 阻止。
- 一個 Tenant Offboarding / Rotation 不要求重加密其他 Tenant Secret。
- KMS / Key Vault 管理權限與一般 App Runtime / Support 權限分離。
- Shared Infrastructure Restore 仍能恢復正確 Tenant Key Mapping。

是否採 per-tenant KEK、hierarchical KEK 或其他成熟 KMS 結構由 SaaS Security Design 決定，但不能降低 Tenant Isolation / Recovery Evidence。

## 5. Vendor Escrow Storage

Vendor Recovery Material 不得以明文欄位保存於 Operations CRM、Fleet DB、Support DB 或一般 Application PostgreSQL。

正式產品化優先使用成熟 KMS / Key Vault 類能力。AI Box 只保存必要 Metadata，例如：

```text
recovery_policy
escrow_status
key_ref
key_version
verified_at
last_rotated_at
```

Cloud Private / On-site 的 Vendor-side allowlist 只包含經對應 Security Profile 批准的 encrypted / wrapped key
material、certificate recovery material、credential recovery material、opaque key / certificate reference / version，
以及不含客戶內容的 Recovery Audit Metadata。以下不得進 Vendor Management Platform、Operations SecretStore 或
Vendor Escrow：

- Plaintext Master / KEK / Recovery Key。
- Customer Product DB、OriginalFileStore、Identity / Keycloak、Dify / Runtime Backup。
- Customer backup or export payload bytes，無論 plaintext 或 encrypted。
- 含 Customer private business content 的 Log、Diagnostic 或 Recovery Artifact。

Vendor Recovery Escrow without a Customer-controlled backup must never be sufficient to reconstruct Customer private business content。
`CUSTOMER_ONLY / CUSTOMER_KMS` 是完整有效的 Private Deployment profile；Vendor Escrow 不是本機啟動、
正常使用、Backup、Restore、Recovery 或 Export 的必要依賴。無法明確分類為 allowlisted Recovery Material 時必須
fail closed，不得用內容分類結果允許上傳整份 Backup Payload。

## 6. Vendor-assisted Recovery

完整 Recovery Flow 至少要求：

```text
Recovery Case / Request
→ HIGH Authentication Assurance
→ MFA / Step-up
→ Reason
→ Tenant / Deployment 確認
→ Approved Action / Permission
→ Controlled Unwrap / Restore
→ Result Verification
→ Audit
```

Vendor Support、Fleet Admin、Tenant Admin 不因角色名稱自動取得 Recovery Escrow Use Permission。

## 7. Restore Test

使用 SecretStore 的正式 Delivery 在對應 Release / Delivery Gate 前必須用 Known Test Secret 驗證：

```text
restored ciphertext
+
restored / rebound key material
→ decrypt succeeds
```

SaaS Restore Test 額外驗證錯誤 `tenant_id / key_ref` 無法解密目標 Tenant Secret；Tenant-scoped Restore 不能取得其他 Tenant Key Material。

## 8. Rotation / Revoke

Recovery / KEK Rotation 必須版本化，至少保留 `key_ref / key_version / rotated_at / actor / reason / result`。

Rotation / Revoke 不得造成無法恢復的 Ciphertext；在舊 Key 退役前需完成必要 Rewrap / Verification。SaaS Rotation Failure 要限制在受影響 Tenant / Partition，不擴大到其他 Tenant。

## 9. Offboarding / Migration

- Cloud Private / On-site 終止維護時依 Contract 完成 Key Handover / Revoke。
- Cloud Private / On-site 永久解除 Management Platform 綁定後，Customer-held / Customer KMS recovery path、本機
  Backup / Restore / Recovery / Export 仍須可用；Vendor Escrow 失聯不使 Private Deployment 失效。
- SaaS Offboarding 依 `docs/OFFBOARDING_POLICY.md` 處理 Tenant Key Retention / Revoke / Purge Evidence。
- SaaS ↔ Dedicated Migration 使用受控 Secret Rebind / Re-encrypt，不輸出普通明文 Secret Package。

## 10. Audit / Evidence

Recovery / Escrow 高風險操作至少記錄 Tenant、Deployment、Request / Case、Actor、Authentication Assurance、Key Reference / Version、Purpose、Result、Time。

Audit 不保存 Plaintext Recovery Key、Unwrapped Master Key 或 Secret Plaintext。

## 11. Dedicated v1 Recovery Probe

Dedicated v1 ordinary backup只含Product DB中的ciphertext、nonce、wrapped DEK與key version。Operator先用
現有`LocalEncryptedSecretStore`建立`RESTORE_TEST_SENTINEL`；隨機expected value只寫入與restic repository
分離的root-owned 0600 recovery probe file。隔離restore後，runner以外部注入的current / previous
MasterKeyProvider material解密restored row並在memory以constant-time comparison驗證；stdout、result、Event與
Log只允許PASS或bounded failure code，不得輸出plaintext。

missing probe、missing key version、wrong Master / KEK、decrypt authentication failure或value mismatch都令
Actual Restore Test失敗。這個probe證明該restore point的rebind能力，不把Vendor Management Platform變成必要
online dependency，也不授權Vendor取得Customer backup payload。

分離recovery keyring採closed canonical JSON：`current_key_version`與`keys`，`keys`必須exact match backup manifest
的`required_key_versions`，每個值是無padding base64url編碼的32-byte key。檔案必須absolute、regular、non-symlink、
root/operator-owned且mode 0400/0600；缺少、額外、重複、非canonical、超量或錯誤版本一律拒絕。Restore runner
不得回退讀取來源`.env.preprod`。
