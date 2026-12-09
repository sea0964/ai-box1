# 測試環境與跳過案例

CI 的主要入口為 [validation.yml](../.github/workflows/validation.yml)，另有 [完整應用堆疊](../.github/workflows/full-stack-smoke.yml)。測試成功只涵蓋所執行的環境與案例，正式產品驗收依現行 Release Gate 判定。

## 為何預設後端有 205 個 SKIP

`a0c0271` 的後端 CI 回報 4576 PASS、205 SKIP、6 XFAIL。逐筆對帳後，205 是 **200 個個別案例與 5 個模組收集事件**；5 個模組內含 26 個案例，所以共涉及 **226 個案例**。

| 原因 | SKIP 報告 | 具體案例 |
| --- | ---: | ---: |
| Docling 專用套件、模型與 opt-in 由 normalizer job 提供 | 1 模組 | 7 |
| Backup run 缺專用 capability 資料庫 | 30 | 30 |
| 一次性 Reminder 缺專用資料庫 | 1 模組 | 10 |
| 週期 Reminder 缺專用資料庫 | 27 | 27 |
| LINE recipient authority 缺專用資料庫與固定 loopback 埠 | 42 | 42 |
| Reminder push run／worker／queue 缺另一組專用資料庫 | 94 | 94 |
| Scheduler probe 缺專用 queue 資料庫 | 1 | 1 |
| Security event view 缺專用空資料庫 | 1 模組 | 3 |
| Customer export reauthentication 缺 opt-in 與專用資料庫 | 1 模組 | 2 |
| Manual upload delete reauthentication 缺 opt-in 與專用資料庫 | 1 模組 | 4 |
| NAS／LINE migration 缺兩個分支起點的專用資料庫與合成資料 | 2 | 2 |
| NAS 真實 dump／restore 缺明確指定的可丟棄 PostgreSQL 容器 | 2 | 2 |
| Docker logging 缺 opt-in | 1 | 1 |
| 真實 Restic metadata reader 缺 opt-in 與固定版本工具映像 | 1 | 1 |
| 合計 | **205** | **226** |

這些資料庫 fixture 有不同的 schema、migration 起點與清空資料行為，不能把所有 opt-in 指向同一個資料庫。原有 guard 保留。Docling 的 7 個案例由同一提交的 normalizer job 執行；新增的 `specialized-backend` job 覆蓋其餘 **219 個案例**，另執行 15 個相關控制案例，合計 **234 個不重複案例**。這個 job 的任何 SKIP、XFAIL、錯誤、案例數不符或非零 pytest exit 都會使驗證失敗；它不會把預設後端的 SKIP 改記為 PASS。

## 專用補測的執行邊界

[run-specialized-validation.py](../scripts/run-specialized-validation.py) 使用固定版本 PostgreSQL 16.10、獨立 role／database 與各組 child process 環境。涉及相同 Reminder fixture 的測試依序執行。NAS dump／restore 使用另一個本輪建立的臨時 PostgreSQL 容器；Docker logging 與 Restic 僅操作合成測試內容。Restic fixture 以建立這些檔案的使用者 UID/GID 執行，保留目錄 0700、憑證檔 0600、cap-drop ALL、唯讀 rootfs 與唯讀 reader mounts，不藉放寬權限取得存取。

工具僅接受 `DEPLOYMENT_ENVIRONMENT=TEST`、明示 integration opt-in、沒有 `.env` 的 checkout，以及經核對的本機 Docker daemon。建表前核對容器完整 ID、映像、label、loopback 埠、cluster ID、實際 PostgreSQL data directory、canonical path 與 tmpfs；拒絕額外 volume、移動 PGDATA、既有測試 database／role 或資料。它不會刪除既有資料庫來使前置條件成立。安全可重現的設定與命令見 workflow 的 `specialized-backend` job；不要把它指向既有開發或正式資料庫。

預設後端與專用 job 都保留逐案例 JUnit，專用 job 另附 JSON 摘要，artifact 保留 7 天。公開 artifact 僅包含測試名稱、結果、耗時與合成 suite 摘要；不包含原始 traceback、pytest properties、stdout／stderr、環境設定或憑證檔。失敗時仍嘗試保存已產生的結果。早期安裝或安全前置檢查失敗可能沒有案例報告，須同時核對 job 與 step 的真實結束狀態。

## 六個原 XFAIL 的處理

三個歷史合成 fixture 清理測試原本在 ACTIVE 狀態缺少正式重新驗證，未到下游斷言就被拒絕。測試現在以隔離合成身分、臨時簽章金鑰及真正 JWT 驗證／產品服務完成授權，先轉為 DELETING，再驗證既有清理流程。這三個 XFAIL 已移除，並增加 ACTIVE 無證明時拒絕且保留資料的負例。這不賦予維運 runner 無人首次刪除 ACTIVE 資料的權限；沒有重新驗證時仍應拒絕。測試中的初次派送使用捕捉用替身，不能據此宣稱已驗證實際 queue 交付。

其餘三個是仍可重現的答案語義缺口：一般保固被套用於故障後情境、混合證據時引用了不適用的保固段落，以及衝突期限只回答其中一項。目前契約使用同一模型回報 evidence 判斷，沒有獨立的權威語義／適用性欄位；Citation 存在不能單獨證明答案語義正確。任意關鍵字判斷、拒絕所有混合證據或再呼叫一個 Judge 都不能在現行契約下充當修復。

這三項保留精確的 **strict XFAIL**，只接受已知錯文、狀態與當次 fixture 的完整引用身分（label、document、version、source、locator）。設定失敗、錯置引用或技術故障必須是一般 FAIL／ERROR；意外修復造成的 XPASS 也會使 CI 失敗。另有正常改寫與混合證據正例，防止以全面拒絕回答掩蓋問題。語義缺口與正式產品驗收持續列在 [公開候選限制](PUBLIC_PREPARATION.md)。
