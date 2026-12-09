# Hardware / On-site Sizing Reference

> **STATUS: SIZING REFERENCE / NOT APPROVED COMMERCIAL SKU**

本文件只保存開發、Demo 與 On-site 容量規劃的參考值。正式商用 Hardware SKU、保固、換機與售價仍須另外明確決策，本文件不作批准。

## 開發 / Demo 參考機

目前可使用的實驗環境參考：

- GMKtec K8 Plus
- Ryzen 7 8845HS
- 64GB DDR5
- 2TB NVMe
- 雙 2.5GbE
- 後續可增加第二顆 NVMe

這只是開發 / Demo 樣機，不代表客戶正式標準機。

## On-site 候選規格

目前 Sizing 候選可從以下級距開始測試：

- Ryzen 7 / Core Ultra 級 CPU
- 64GB RAM 起
- 2TB NVMe 起
- 優先雙 M.2 / 可做較安全的 Storage 配置
- 雙 2.5GbE 在需要 LAN / Management 分流時有利
- UPS 可依現場電力風險評估

標準 On-site 拓撲仍為：

```text
Customer-owned Hardware
→ Proxmox VE
→ Debian VM
→ Docker Compose
→ AI Box Customer Data Plane
```

PVE Host 不直接安裝業務應用。

## 容量規則

CPU / RAM / SSD 規格不能直接推導「可支援多少使用者」。正式 Capacity 需依 `docs/RELIABILITY_CAPACITY.md` 測試：

- Concurrent Interactive Requests
- Parser / Embedding Background Jobs
- Knowledge Size / Storage Growth
- Google Drive / NAS Sync
- Model / Connector External Limits
- Queue / Worker Concurrency

任何人數、文件量、延遲或吞吐保證都必須來自實際 Benchmark / Load Test。

## 正式商品化前待決

- Hardware SKU 與供應商。
- RAM / SSD / 雙 SSD 標準。
- UPS 標配或選配。
- Hardware Warranty / Replacement。
- Spare Unit / Advance Replacement。
- 台灣以外地區交付方式。

在上述決策完成前，本文件不得被視為正式 BOM 或客戶報價規格。
