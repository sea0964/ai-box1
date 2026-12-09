# 交付模式

AI Box 目前正式產品交付包含兩種模式：

1. **Customer-owned Cloud Private** (`CUSTOMER_OWNED_CLOUD_PRIVATE`)
2. **On-site AI Box** (`ON_SITE`)

Release Timing 以 `docs/SPECIFICATION_AUTHORITY.md` 與 `docs/ROADMAP.md` 為準。兩種模式共用 Application / Knowledge / Identity / Permission / Audit / Secret / Stable ID Contract；本文描述交付差異。`SAAS`、Billing、Multi-tenant SaaS 為 Future / Reserved。

## 1. Future / Reserved：SaaS

本節只保留未來產品邊界，不構成目前 Requirement、合法 `deployment_mode`、已支援 topology 或可販售聲明。

```text
AI Box managed cloud
→ shared or partitioned AI Box application tier
→ tenant-isolated Product State / Data
→ approved per-tenant AI runtime boundary
```

未來若正式啟動 SaaS，AI Box 將持有與維運 Infrastructure，且 Tenant Isolation 必須涵蓋 Database、Cache / Queue、Object Storage、Search / Retrieval、Secret、Audit、Backup / Restore、Operations 與 Support Data Boundary。

未來 SaaS 不得建立另一套 User / Membership / ACL / Knowledge Model；必須沿用相同 `tenant_id`、Stable ID、RBAC / ACL、Citation、Event / Audit、SecretStore 與 Product State。

### SaaS Delivery Acceptance

若未來重新通過 Specification Review，進入正式 SaaS 販售前至少需要：

- SaaS Tenant Provisioning / Lifecycle / Disable / Offboarding。
- Cross-tenant Isolation Test。
- Tenant-scoped Backup / Restore / Recovery。
- Secret / Key Material Boundary。
- Data Residency / Region Metadata（方案需要時）。
- Capacity / Rate Limit / Noisy-neighbor Protection。
- Shared Operations / Incident Boundary。
- Billing / Subscription / Trial 僅在商業方案需要時加入。
- Third-party Hosting / Multi-tenant / Distribution Review。

目前 Sprint 0 的 `POST /api/v1/bootstrap/tenant` 是 Dedicated Bootstrap，不作 SaaS Provisioning。

### Dify Constraint

Dify 目前不得在未取得符合使用情境的授權下作跨客戶 Shared Multi-tenant Runtime / Workspace。

Future SaaS 若正式啟動，可採：

```text
SaaS Tenant
→ dedicated Dify Runtime / Workspace
```

或取得對應授權，或改用通過 License / Security / Data Boundary Review 的替代 Runtime。

## 2. Customer-owned Cloud Private

```text
Customer-owned VPS / VM / Cloud Account
→ Debian Stable
→ Docker Compose
→ Dedicated AI Box Customer Data Plane
```

客戶原則上持有並直接支付 Infrastructure Account、VPS / VM、Storage、Backup Target、Domain 等資源；AI Box 可依 Maintenance Contract 提供安裝、設定、Backup、Update、Monitoring、Remote Maintenance 與 Support。

Infrastructure 也可由 Vendor 代購後作為該 Customer 的 Dedicated host 交付／管理。代購不把 Customer Data Plane
變成 SaaS，也不把 Backup destination control 或 Customer private data ownership 移交給 Management Platform；
Private Deployment 的本機、NAS、Customer-designated cloud/object storage 或 Customer Admin download 仍由
Customer control。Infrastructure、一次性 Onboarding、一次性 Core / Module Software Right 與月／年 Maintenance
Service Entitlement 分開。

Customer-owned 不等於 Customer-operated。

### Sellable Knowledge v1 所需

至少可安全承載：

- Dedicated AI Box Web / Gateway，以及啟用能力需要的 Background Runtime。
- PostgreSQL / Original File Storage。
- Keycloak + Dedicated Dify。
- Web；LINE 只在客戶另行採購並啟用該加購時納入。
- Enterprise Knowledge。
- Manual Upload，以及該交付已認證並啟用的 Source；Standard Bundle 另要求 NAS / SMB + Google Drive。
- BYOK。
- Backup + Restore Test。
- Safe Update。
- Basic Product Health / Alert。

n8n、Grafana、Open WebUI 不屬 Enterprise Knowledge v1 必要 Runtime。ERP / CRM、完整 Fleet、完整 Reporting / Case、Provisioning Portal 不作第一個收費產品能力的前置條件。

## 3. On-site AI Box

```text
Customer-owned Hardware
→ Proxmox VE
→ Debian VM
→ Docker Compose
→ Dedicated AI Box Customer Data Plane
```

PVE Host 不直接安裝 AI Box 業務應用。

On-site 適合 NAS / ERP / Database 位於企業 LAN、需要本地資料落點或低延遲內網存取的企業。

### Sellable Knowledge v1 所需

與 Cloud Private 使用相同 Application / Knowledge Contract，至少可承載：

- Dedicated AI Box Web / Gateway，以及啟用能力需要的 Background Runtime。
- PostgreSQL / Original File Storage。
- Keycloak + Dedicated Dify。
- Web；LINE 只在客戶另行採購並啟用該加購時納入。
- Manual Upload，以及該交付已認證並啟用的 Source；Standard Bundle 另要求 NAS / SMB + Google Drive。
- Backup + Restore Test。
- BYOK。
- Safe Update。
- Basic Product Health / Alert。
- Restart / Recovery 的合理基礎。

正式 On-site 商品化硬體、UPS、容量與 Warranty 仍待 Benchmark / Commercial Decision，不從 `docs/HARDWARE.md` 歷史建議推定。

On-site 若啟用外部 BYOK Provider，授權 Context 仍可能送往企業核准的 Provider。完全不外送需要 Local Model / Local Embedding 等能力，這不阻塞目前 Enterprise Knowledge v1。

## 4. 目前共用 Product Contract

兩種目前交付模式共用：

- Stable Tenant / User / Membership / ACL。
- `deployment_mode = CUSTOMER_OWNED_CLOUD_PRIVATE / ON_SITE`。
- FastAPI Gateway / Policy。
- Enterprise Knowledge Domain / Retrieval / Citation。
- Connector Framework。
- SecretStore Interface / MasterKeyProvider Boundary。
- Backup / Restore Contract。
- Update / Version Contract。
- Event / Audit / Alert Contract。
- Portable Schema / Stable IDs。

完整 Reporting、Case、Fleet、Remote Shell、Provisioning、License / Entitlement 依 Roadmap 逐步產品化，不因本文件列出長期共用方向而提前成為 Release Gate。

## 5. 部署目錄

目前已建立：

```text
deploy/cloud-private/
deploy/onprem/
```

Future SaaS 只有在新的 Specification Review 通過後才建立 `deploy/saas/` 或等價 Infrastructure-as-Code 目錄；目前不建立假裝可交付的空殼 SaaS Stack。

兩種目前模式差異透過 Deployment Profile、Network / Storage / Backup Adapter、Isolation Policy 與設定處理，避免 Fork 兩套 Application Code。

## 6. 第三方 Runtime / Branding

Enterprise Knowledge v1 策略：

- Dedicated Deployment 使用每客戶 Dedicated Dify Runtime / Workspace。
- Future SaaS 的 Dify 使用方式必須在該 Track 重新審查。
- Keycloak 作 Authentication Runtime。
- AI Box Queue / Worker 只在真實 async workload 出現後選型，不作 Core 固定依賴。
- n8n 不進 v1 Customer Bundle；後續 Integration / Business Module 需要 Automation Runtime 時再做 Use-case + License Review。
- Grafana / Open WebUI 若使用屬 Optional / Operator / Development 工具。
- Release 保存 Component Version / License / Attribution Metadata。

詳見 `docs/OSS_BRANDING_POLICY.md` 與 `docs/THIRD_PARTY_COMPONENT_REVIEW.md`。

## 7. Migration

近期優先：

```text
Customer-owned Cloud Private ↔ On-site
```

Future / Reserved SaaS Delivery / Migration Track 若經批准再完成：

```text
SaaS ↔ Cloud Private / On-site
```

需要 Tenant-scoped Export / Import、Secret Rebind、Connector Reauthorization、Cutover / Observation / Rollback，不用直接搬運第三方 Runtime ID。
