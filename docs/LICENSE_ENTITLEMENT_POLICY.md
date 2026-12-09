# License / Entitlement Policy

本文件描述Customer Data Plane的權益與資料保護邊界，**不是AI Box原始碼的開源License**。自有程式的開源授權尚未定案，見[PUBLIC_PREPARATION.md](PUBLIC_PREPARATION.md)。本文件不提供已核准的售價、SKU或合約條件。

## 1. 目前範圍

正式部署模式為`CUSTOMER_OWNED_CLOUD_PRIVATE`與`ON_SITE`；SaaS、Billing與Multi-tenant SaaS為Future / Reserved。License／Maintenance／Entitlement與Tenant／Deployment／Instance穩定識別分開，第三方Runtime ID不是License Instance ID。

## 2. Customer Data Autonomy

Management斷線、Maintenance expiry或商務服務暫停，不得停用既有Core功能、刪除資料、扣押資料或阻止Backup／Restore／Recovery／Export。Customer Data Plane必須在沒有Manager連線時維持已授權本機能力與必要資料保護。

永久Core／已購永久Module的權利與有期限Maintenance分開；不以Maintenance到期取代永久使用權終止，也不以管理平台斷線計算永久功能的hard-stop。尚未核准的Subscription、Feature expiry或License enforcement不可提前加入執行路徑。

## 3. 權益與Security Lifecycle

權益變更、Instance transfer／replacement、Security revoke等若進入產品，須有明確Authority、Reason、Audit、穩定Binding與Recovery語意；不能讓Updater／Migration或Provider自行靜默升降權益。高風險操作仍需現在有效的Identity／Permission與必要Re-auth／Approval。

License、Release、Remote Command等purpose必須分離；private key不得進普通Product DB、Git、前端、Log或一般Backup。具體私有Management簽發實作不屬本候選，也不作已可用功能承諾。

## 4. Migration與復原

Cloud Private與On-site間遷移需核對Target Binding與原Product資料，觀察／回復期間保留既有可恢復來源，不默默撤銷其他環境或資料權利。Entitlement change與Migration分開判定。

Backup／Restore／Recovery依[BACKUP_RECOVERY_POLICY.md](BACKUP_RECOVERY_POLICY.md)，資料平面界線依[PLATFORM_BOUNDARIES.md](PLATFORM_BOUNDARIES.md)。一般管理角色不自動取得Secret Export或Customer Content權限。
