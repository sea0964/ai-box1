# 授權狀態與第三方元件

AI Box 自有原始碼的授權仍由權利人決定，目前未套用開源 License。公開可讀與產品驗收分別管理；目前的產品 Gate 見 [Review Status](SPECIFICATION_REVIEW_STATUS.md)。第三方程式、模型、商標與素材保留各自條款。

## 自有原始碼的選擇

目前建議評估 **Apache-2.0**：適合希望外部開發者和企業整合、修改、商用與再散布的原始碼，並有明文專利與商標條款。採用前須確認權利歸屬、既有貢獻的可授權範圍，以及允許第三方商用的意願；再由權利人決定是否加入 `LICENSE` 及相應套件宣告。[Apache 官方條款](https://www.apache.org/licenses/LICENSE-2.0)

| 選項 | 適用取向 | 需要接受的條件 |
| --- | --- | --- |
| Apache-2.0 | 企業整合與廣泛採用 | 允許商用與再散布，保留適用通知；含條款內的專利授權。 |
| MIT | 簡短的寬鬆授權 | 允許商用，保留著作權與授權通知；條款較精簡。[MIT 原文](https://choosealicense.com/licenses/mit/) |
| AGPL-3.0-only | 希望網路服務的修改版回饋原始碼 | 適用修改版的網路互動須依條款提供對應原始碼，仍允許商業使用。[AGPL 原文](https://spdx.org/licenses/AGPL-3.0-only.html) |

上述是選型評估，尚未授予這三種 License 中的任何一種。第三方義務與各項產品交付 Gate 繼續適用。

## 隨原始碼保留的第三方通知

Alembic 1.19.1 的 migration scaffold 使用上游 MIT 模板內容。適用檔案、上游版本及完整著作權／permission／免責原文已列於 [THIRD_PARTY_NOTICES.txt](../THIRD_PARTY_NOTICES.txt)；此通知只涵蓋所指第三方材料，自有原始碼授權仍待權利人決定。

## 此原始碼樹的散布範圍

版本控制內容包含 AI Box 產品原始碼、測試、設定範例、依賴鎖與模型來源／雜湊。安裝程序另外取得 Python/npm 套件、Dify、外部 plugin、容器和模型。這些下載內容不隨此原始碼樹附送；使用者須核對實際取得版本的條款。備份、離線套件、預建 Web 或 OCI image 的再散布另須盤點實際成品。

| 元件或材料 | 目前需要保留的授權邊界 |
| --- | --- |
| Dify 1.17.0 | 固定版本使用附加條件的授權；多租戶環境涉及書面商業授權，使用其前端時須保留標誌與著作權資訊。AI Box 的自有 License 不會解除這些條件。[固定版本原文](https://raw.githubusercontent.com/langgenius/dify/09a855dcef24c0edc7431c46c0cfaa494481daf5/LICENSE) |
| Psycopg / binary / pool | 套件宣告 LGPL-3.0；交付映像或 wheel 時，應保留適用通知並依實際結合方式處理來源與 library 替換義務。[Psycopg 原文](https://github.com/psycopg/psycopg/blob/3.3.4/LICENSE.txt) |
| certifi、原生函式庫 | certifi 為 MPL-2.0；PDFium、NumPy、PyTorch、cryptography 的成品另有隨包原生元件與通知。不能只依 Python 外層套件的一行授權宣告完成 OCI 合規。 |
| Web 依賴 | 依 `web/package-lock.json` 取得；預建 Web 的再散布應包含實際打包依賴的授權／著作權通知。`toggle-selection@1.0.6` 宣告 MIT，採證包未附獨立授權文本，成品散布前須補齊。 |
| 模型與 tokenizer | Docling 程式的授權與模型分開。TableFormer 固定 raw model card 標示 CDLA-Permissive-2.0，顯示介面的 Apache 標示與 raw 證據關係仍需釐清；RapidOCR 精確 ONNX 的轉換／分類器來源與再散布證據尚未完整，不能宣告所有模型均為 Apache/MIT。[TableFormer 固定來源](https://huggingface.co/docling-project/docling-models/raw/fc0f2d45e2218ea24bce5045f58a389aed16dc23/README.md) |
| 外部 plugin、選用本機模型 | 固定 plugin 套件的簽章／hash 與其完整授權閉包分別核對；選用 `bge-m3` 的實際 Ollama 發行內容尚需固定 digest。 |

正式交付映像、模型或離線套件前，須對該成品補齊每平台 SBOM、License／NOTICE、適用來源與再散布證據。授權與商標的正式產品要求沿用 [第三方元件審查](THIRD_PARTY_COMPONENT_REVIEW.md) 與 [OSS Branding Policy](OSS_BRANDING_POLICY.md)。
