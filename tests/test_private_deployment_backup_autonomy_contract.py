from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def read(name: str) -> str:
    return (ROOT / "docs" / name).read_text(encoding="utf-8")


def test_private_backup_destinations_are_customer_controlled() -> None:
    policy = read("BACKUP_RECOVERY_POLICY.md")
    assert "all authoritative, recovery-accelerator and export payload bytes remain in customer-controlled destinations" in policy
    assert "Vendor Management Platform does not receive, store, proxy or escrow" in policy
    assert "whether plaintext or encrypted" in policy


def test_management_platform_cannot_hold_private_customer_payloads() -> None:
    platform = read("PLATFORM_BOUNDARIES.md")
    assert "Management不得集中保存Customer Conversation／Document／Prompt／Evidence明文" in platform
    assert "Original Files、Customer Export Package或Customer Backup Payload（包括加密副本）" in platform
    assert "Customer Backup／Export目標由客戶控制" in platform
    assert "Fleet或Support角色不自動取得Customer Content或Secret權限" in platform


def test_management_outage_does_not_disable_customer_product_or_backup() -> None:
    platform = read("PLATFORM_BOUNDARIES.md")
    assert "Customer Data Plane不得依賴Management線上才能安裝、啟動" in platform
    assert "Backup／Restore／Recovery或Export" in platform
    assert "Management斷線、Maintenance expiry或商務服務暫停不得關閉既有Core功能" in platform
    assert "權限與資料保護仍在本機Customer Data Plane執行" in platform


def test_vendor_recovery_material_is_insufficient_for_customer_content() -> None:
    escrow = read("RECOVERY_ESCROW_POLICY.md")
    assert "Vendor Recovery Escrow without a Customer-controlled backup" in escrow
    assert "must never be sufficient to reconstruct Customer private business content" in escrow
    assert "Plaintext Master / KEK / Recovery Key" in escrow
    assert "Customer backup or export payload bytes" in escrow


def test_perpetual_product_rights_are_separate_from_maintenance() -> None:
    policy = read("LICENSE_ENTITLEMENT_POLICY.md")
    assert "永久Core／已購永久Module的權利與有期限Maintenance分開" in policy
    assert "不得停用既有Core功能、刪除資料、扣押資料或阻止Backup／Restore／Recovery／Export" in policy
    assert "尚未核准的Subscription、Feature expiry或License enforcement不可提前加入執行路徑" in policy
    assert "不是AI Box原始碼的開源License" in policy
