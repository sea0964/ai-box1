# Platform Boundaries / 平台邊界

## 1. Customer Data Plane

目前正式部署模式是 `CUSTOMER_OWNED_CLOUD_PRIVATE` 與 `ON_SITE`。Customer Data Plane持有Tenant／Deployment／Instance穩定識別、Identity／Membership／Role／ACL、Knowledge／Document／Version、Original File、Runtime Mapping、Conversation／Message／Citation與必要Event／Audit／Health。

第三方Runtime只提供可替換執行能力，不能成為產品權限或正式資料的唯一權威。第三方ID只作Mapping；Container／Hostname／Cloud Resource ID不得取代AI Box Stable ID。

## 2. Management與資料隔離

私有Management Platform的實作與營運紀錄不屬本候選。Customer Data Plane不得依賴Management線上才能安裝、啟動、存取既有Core功能、Backup／Restore／Recovery或Export。

Management不得集中保存Customer Conversation／Document／Prompt／Evidence明文、end-user／external-system credential、Original Files、Customer Export Package或Customer Backup Payload（包括加密副本）。Customer Backup／Export目標由客戶控制。一般維運、Fleet或Support角色不自動取得Customer Content或Secret權限。

任何未來受控Remote Maintenance都需明確授權、最小權限與去敏Audit；不能讓管理通道變成資料存取旁路。這些邊界不表示已提供或驗收Management Runtime。

## 3. Product與Runtime

Identity／PermissionScope在Retrieval Candidate與外部Model Call前完成核對。Dify／LLM／Parser／Vector／Queue不能擴大Tenant／ACL範圍。Context只含已授權Evidence，Citation透過Product-level deterministic mapping驗證；Historical Message／Citation Snapshot不得依賴舊Runtime永久存在。

Runtime Log、chunk、embedding、vector和segment是Derived State；可重建能力與Product Authoritative Restore分開驗證。客戶看到capability health，內部服務拓樸是Operator telemetry。

## 4. Secret、Backup與斷線

Secret由SecretStore與`credential_ref`使用；Raw Secret不進Product普通欄位、Git、Prompt、前端、Log、Audit或job payload。Product DB、Identity Security State、Original Files、Secret Recovery／Rebind與Release Metadata的Backup／Restore須可驗證。

Management斷線、Maintenance expiry或商務服務暫停不得關閉既有Core功能、扣押客戶資料、破壞Backup／Recovery或阻止合理Export。權限與資料保護仍在本機Customer Data Plane執行。

## 5. Future / Reserved

SaaS、Billing與Multi-tenant SaaS為Future / Reserved；如果未來重新啟動，需要獨立Scope、Tenant Isolation、第三方Hosting／License、Data Residency、Backup／Restore與Migration Review。現有Dedicated驗收不自動授權Shared SaaS。
