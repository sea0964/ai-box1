# Retention 與歷史資料匯出政策

本文件定義目前 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE` 的資料保存與 Export 原則。SaaS、Billing、Multi-tenant SaaS 為 Future / Reserved。

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md`、目前 Release Gate 與 `docs/ROADMAP.md` 為準。Customer Data Export 已進 `AI Box Enterprise Knowledge` Acceptance priority；Future SaaS-specific Tenant Export / Deletion 仍不是目前 Requirement。

## 1. 共通原則

- 客戶資料需可攜，資料模型與 Stable ID 保留匯出 / 移轉能力。
- Retention 由 Tenant Policy / Contract 控制，不寫死在 Business Logic。
- 正式 Export 必須保留 Stable ID、Version、Timestamp、Schema / Manifest。
- 一般 Export 與 Secret Export 分離。
- Export / Delete / Secret Export 受 RBAC、必要 Re-auth / MFA 與 Audit 控制。
- Future SaaS 若正式啟動，其 Tenant Export / Purge 必須 Tenant-scoped，不能因 Shared Infrastructure 误包含其他 Tenant 資料。

## 2. Retention Baseline

目前建議預設：

```text
Conversation / Message / Citation      365 days
Detailed Trace                         180 days
Tool / Connector Log                   180 days
Model Usage Detail                     180 days
Resolved Knowledge Gap                 365 days after resolution
Report / Security / Permission /
Configuration / Action Audit           3 years
```

這些是產品預設，可由 Tenant Policy / Contract 調整，不是不可修改的法定保存期限。

若客戶法規、隱私或合約要求不同，使用明確 Policy Version 管理。Future SaaS 若正式啟動，可依 Region / Plan / Contract 套用 Policy，但 Pricing Tier 不得悄悄改變法律 /安全要求。

## 3. Enterprise Knowledge v1

Sellable v1 需要保留其正式使用資料的 Retention / Lifecycle / Purge 安全邊界，至少涵蓋：

- Users / Membership / Role / Department
- Knowledge Base / Source / Document / Version / ACL Metadata
- Conversation / Message（產品已啟用的範圍）
- Citation / Answer Status Metadata
- Permission / Security Event
- Backup / Restore / Update / Source Health Metadata
- Tenant Configuration / Policy（不含 Secret 明文）
- LINE Identity Link / bounded link-revoke Audit 與必要 Channel binding metadata（僅於該加購已採購並啟用時，且不含 credential 明文）。

日常 Knowledge Delete 使用 Lifecycle / De-index / Confirmed Source Delete；Physical Purge 依受控 Retention / Purge Policy 執行。

Conversation retention purge 以 parent Conversation 為邊界，可連同 Message / Historical Citation
cascade；Knowledge 日常 lifecycle delete 不得破壞仍在 retention 內的 citation snapshot。正式
Tenant Export 必須用 Tenant-bound relation 同時選取 Conversation、Message 與 Citation，不能只靠
application 後置過濾。

`line_account_link_sessions`是短效security state；含`handoff_digest`的PENDING或terminal row在
`server_now < expires_at + 5 seconds`時都不得清除，因其仍是Product replay tombstone；通過此下限與
bounded operational retention後才可cleanup。只有legacy/null-handoff的`expires_at <= now` PENDING row可依既有
policy直接terminalize/cleanup；長期Link / Revoke / Rebind
證據由Identity Link lifecycle與bounded Event / Audit保存。Customer Export與cross-deployment Migration完整
排除整張ephemeral session及其nonce/handoff digest、redirect commit timestamp；亦不得包含raw nonce、official
link token、raw provider webhook/message envelope、reply token、raw LINE provider envelope、Channel credential plaintext、browser handoff/redirect
ciphertext或cookie。DR Backup可保留row但restore必須依Backup Policy expire + 305秒fence，不可續跑flow。
LINE query在signature與Identity／Tenant／Membership驗證後形成的normalized verified question不是provider envelope；
它依既有Conversation retention保存為`Message(channel=LINE)`，並與其Tenant-bound Conversation、Citation一同進入
Customer Export。reply token與LINE user ID不得藉此進Product conversation state。
純Customer Export不啟用Target，無須handoff fence；但cross-deployment activation若排除session replay
tombstone且Target未證明不同canonical origin/AAD或在lookup前拒絕全部Source-accepted handoff key material，
Source/Target必須先停止Gateway與future issuer，Target由non-rollback authority設
`cutover completion + 305 seconds` fence並等通過後才開流量。來源端須retire或另行fence。任何不確定證據
都走fence，不得以empty Target DB重開仍有效capsule。
此stop-all / deployment-global fence只批准Cloud Private / On-site Dedicated-to-Dedicated activation。
任何涉及SAAS的activation，在SaaS Migration / Delivery Gate批准Tenant/partition-scoped non-rollback fence
與key authority前不得啟用；不得停止整個Shared SaaS Gateway/issuer或宣稱本Dedicated review已批准SaaS。

完整 Customer Export / Import Workflow、Export Package UI、Secret Export、排程匯出與跨部署 Migration Tooling，只有 Release Gate 明確列入時才成為 Enterprise Knowledge v1 Acceptance 項目。

## 4. 一般 Export

正式產品化時可使用：

- JSON / NDJSON：機器可讀、重新匯入。
- CSV：表格資料與一般分析。
- ZIP：完整 Export Package。
- PDF：人類閱讀的 Report / Evidence（適用時）。

完整 Export Package 應包含 `manifest.json`，至少描述：

```text
export_version
schema_version
tenant_id
created_at
data_categories
object_counts
source_release
checksums（適用時）
```

Future SaaS Tenant Export 必須在產生 Package 前做 Tenant-bound Query / Object Selection，並以 Cross-tenant Negative Test 證明 Package 不含其他 Tenant 的 Document、Conversation、Audit、Connector Metadata 或 Secret Reference。

## 5. Secret Export

一般 Export 不得包含 Secret 明文。

Secret Export 使用獨立高安全流程：

- 明確 Permission。
- Re-auth / MFA。
- 強風險提示。
- 獨立 Security Audit Event。
- 加密封裝。
- 解密金鑰不得與檔案放在同一路徑 / 通知。
- Provider 不允許明文匯出時，輸出 Credential Metadata 並要求重新設定。

Future SaaS Shared Secret Backend 只可輸出目標 Tenant 的 Credential Material / Metadata，不得允許跨 Tenant Bulk Secret Export。

## 6. Delete / Anonymize / Mask

Retention Expiry、客戶要求或合法 Policy 可觸發 Delete / Anonymize / Mask。

刪除 Audit 只保存必要 Metadata，不藉 Audit 重新保留已刪除的敏感明文。

一般 Admin Delete、Retention Purge、Legal Hold / Exception 與 Tenant Final Offboarding 是不同操作，必須有可區分的 Reason / Event。

Hero Demo 的 creator cleanup 只處理 creator 自己的 AI Box-owned Manual Upload，使用
`ACTIVE → DELETING → DELETED` tombstone / de-index flow；它不是一般 Admin Delete 或 Final
Purge。任何 `UploadedFile.retention_until` 尚未到期時，cleanup 在 lifecycle / queue 變更前
fail closed，不由 creator API 繞過 Retention。

## 7. Backup

主資料 Retention 與 Backup Retention 是不同 Policy。

Production 資料已刪除後，歷史 Backup 可依既定 Backup Retention 自然到期；UI / Contract 應清楚說明，不假裝每次刪除都能逐份改寫既有 Backup Snapshot。

Future SaaS 若正式啟動，必須記錄 Tenant Purge 與 Backup Retention 的關係，並保證 Restore / DR 不會把已完成 Final Purge 的 Tenant 靜默恢復成 Active。若歷史 Backup 在 Retention Window 仍含該資料，恢復後必須能重新套用 Purge / Tombstone / Deletion Ledger。

## 8. Data Portability / Migration

目前優先實作：

```text
CUSTOMER_OWNED_CLOUD_PRIVATE ↔ ON_SITE
```

Future SaaS ↔ Dedicated 的 Export / Import、Secret Rebind、Connector Reauthorization 與 Cutover 只有在新 Review 通過後才設計；目前兩種模式共用 Stable ID / Manifest / Version Contract。

## 9. Future / Reserved SaaS Delivery Gate

本節不構成目前 Requirement。Future SaaS 若重新通過 Review，在宣稱 Ready 前至少具備：

```text
Tenant-scoped retention policy
Tenant disable / access termination
Tenant export
Tenant final purge / deletion workflow
Deletion evidence / audit
Shared storage / DB / search / cache cleanup
Backup-retention handling
restore-after-purge protection
offboarding state
```

Billing-linked Retention Tier、自动排程 UI 或高级 Compliance Package 可後續依商務需求增加；Tenant 安全删除与可携出能力不能因 Billing 尚未完成而省略。

## 10. Current executable export slice

目前 `CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE` 已定義並實作一般 Customer Data Export v1；正式 closed contract、explicit exclusions、manifest/digest、匿名 deployment-local spool、Tenant Admin guard 與 Audit 見 `docs/CUSTOMER_DATA_EXPORT_USAGE_EVIDENCE_V1.md`。這不是 Import、Migration、Secret Export 或 Backup / Restore 完成聲明。

<!-- LINE_JIT_V2_IMPLEMENTATION_REFERENCE -->
## LINE JIT V2 bounded retention

V2 terminal tombstone 不得早於 7893 秒 recovery bound 清除；UNKNOWN、已被 completion session引用或仍在 recovery fence內的 intent亦不得由一般 cleanup移除。這是短期安全狀態保存，不是 Conversation或客戶資料 retention擴張。
