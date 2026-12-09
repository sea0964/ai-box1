from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "docs" / "VPS_DEPLOYMENT_RUNBOOK.md"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_runbook_preserves_cold_copy_and_recovery_safety() -> None:
    guide = read(RUNBOOK)
    for required in (
        "不得自動合併Volume", "凍結來源寫入", "保存原件",
        "checksum/custody核對", "Product API／worker停止",
        "失敗保留來源與失敗副本", "不自動重播初始化、bootstrap或rebuild",
        "Credential presence不是Runtime Root或資料版本的權威證據",
    ):
        assert required in guide


def test_runbook_does_not_promote_preparation_to_customer_acceptance() -> None:
    guide = read(RUNBOOK)
    assert "尚未完成正式客戶安裝、無 Manager 運作或實際還原驗收" in guide
    assert "先完成Recovery Point與隔離Restore Test" in guide
    assert "Container Running／HTTP200不能作完整通過證明" in guide
    assert "不自動傳送測試訊息或重跑已完成副作用" in guide


def test_runbook_requires_secret_safe_oauth_and_exact_callback() -> None:
    guide = read(RUNBOOK)
    for required in (
        "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "chmod 600",
        "/api/v1/integrations/google-drive/oauth/callback", "allowlist",
    ):
        assert required in guide


def test_public_guide_keeps_customer_data_and_secrets_out_of_management() -> None:
    guide = read(RUNBOOK)
    assert "由客戶控制的目標保護" in guide
    assert "不送往私有Management作Customer Backup Payload" in guide
    assert "秘密與客戶原文不進一般receipt" in guide


def test_runbook_reader_mount_contract_is_reflected_in_source_and_compose() -> None:
    runbook = read(RUNBOOK)
    script = read(ROOT / 'scripts' / 'cloud-private-backup.sh')
    compose = read(ROOT / 'deploy' / 'cloud-private' / 'compose.preprod.yaml')
    repository_source = '${AI_BOX_BACKUP_TARGET_ROOT:-/var/empty/aibox-backup-target}/restic'
    assert '/repository:ro' in runbook
    assert '-v "${target}/restic:/repository:ro"' in script
    assert f'{repository_source}:/repository:ro' in compose
    writer_service = compose.split('  restic:\n', 1)[1].split('  restic-restore:\n', 1)[0]
    assert f'{repository_source}:/repository' in writer_service
    assert f'{repository_source}:/repository:ro' not in writer_service
