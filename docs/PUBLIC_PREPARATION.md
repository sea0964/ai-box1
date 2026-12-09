# 公開候選準備範圍

本儲存庫提供 Customer Data Plane 的可審查原始碼候選。AI Box 自有原始碼依 Apache-2.0 授權，正式 Customer Release 依交付驗收另行判定。原始私有資料與歷史由原儲存庫保留；候選內容不包含私有Management實作、內部工作紀錄、現場部署收據、客戶原文或私人環境設定。

## 分離原則

- 保留產品程式、依賴鎖定、必要的安全／資料契約與產品測試。
- 私有Management和內部規劃不成為Customer Data Plane執行依賴。一次性人員供配、專用資料修復和特定事故復原工具留在私有維運流程。
- 公開操作說明使用可攜式命令與部署者自己的設定，範例只使用loopback或保留範例網域。
- 發布匯出不得帶`.git`、其他分支、PR／Actions日誌、未追蹤private產物、`.env`、cache、build結果或客戶資料。
- 此候選不清除原私有repository的歷史或討論。後續發布以審查過的乾淨匯出為單位，不能直接將原儲存庫切為public而宣稱已清乾淨。

## 仍需完成的發布條件

AI Box 自有原始碼的 Apache-2.0 全文見 [LICENSE](../LICENSE)，授權範圍與第三方散布限制見 [授權說明](LICENSING.md)。[第三方通知](../THIRD_PARTY_NOTICES.txt) 保留所指材料的原授權與著作權資訊。第三方元件和素材依各自條款，正式發布須核對實際打包內容、License／NOTICE、商標、來源、dependency lock與可重現Build。

內容分離、secret pattern掃描、單元測試或Build只證明相應範圍，不能保證所有秘密均不存在，也不能取代乾淨安裝、無Manager運作、隔離Restore、實際Provider／Web／LINE或Customer Acceptance。未實測項目維持未驗證；[Review Gate](SPECIFICATION_REVIEW_STATUS.md)仍為`REVIEW_REQUIRED`。

## 已知驗證限制

答案語義測試仍有三項 strict XFAIL：一般保固證據可能被誤用於故障後情境、混合證據時引用了不適用的保固段落，或授權來源有衝突期限時只選其中一項。Citation 存在不能單獨證明語義適用；不能以 CI 通過推定已修復。歷史合成 fixture 清理測試已補齊正式重新驗證前置條件，移除原本三項寬泛 XFAIL，並新增無證明時的拒絕負例。正式維運 runner 沒有重新驗證時，仍不得首次刪除 ACTIVE 資料。逐項原因、補測環境與證據限制見[驗證說明](VALIDATION.md)。

## 貢獻與回報

先依[AGENTS.md](../AGENTS.md)與[文件索引](PROJECT_INDEX.md)了解Scope與安全邊界。回報問題時只提供去敏版本、環境代號、重現步驟及必要錯誤，不公開Token、私鑰、客戶內容或實際管理端點。安全問題在建立公開Issue前應先使用儲存庫維護者提供的私密通報途徑；尚未設定通報方式時不要把漏洞細節與敏感資料貼到公開討論。

## 候選匯出與工程Bundle

本輪無`.git`的source目錄／tar是內容審查用匯出，不是正式deployment bundle，也不自動具有可部署的Git source識別。不要把原始私有repository、分支、diff或隔離worktree的`.git`複製回候選。

既有preproduction工程bundle會保存Git差異。它只可用於可驗證的exact Customer Data Plane Git來源；HEAD或待匯出paths仍含Manager／archive、存在symlink或來源不是exact Git工作樹時應fail closed且不建立output，避免私有刪除原文被帶回diff。一般Customer source的dirty／untracked支援仍保留，透過exact bytes、manifest與diff識別，不因未提交而一律拒絕。無`.git`候選若未來需要使用該工程命令，須先建立獨立、乾淨、無舊歷史的Git來源並取得真實版本識別；不得偽造source SHA。

optional `line-public` profile仍使用精確範例host `aibox.example.com`。真正啟用前，Caddy、Compose、Keycloak與public-origin／Provider redirect allowlist須一致設定為部署者控制的目標；本輪沒有新增任意host部署能力，也未驗證實際公開網域。
