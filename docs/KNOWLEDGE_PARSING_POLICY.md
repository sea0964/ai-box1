# Knowledge Parsing / Evidence Normalization Policy

本文件定義 AI Box Enterprise Knowledge 的檔案處理、Evidence Normalization、Citation Locator 與 Product Readiness 規則。Release Gate 以 `docs/SPECIFICATION_AUTHORITY.md` 為準。

## 1. Release Format Scope

Hero Demo / Enterprise Knowledge Core 的必要格式：

```text
PDF
DOCX
XLSX
PPTX
```

TXT、Markdown、CSV、獨立 Image OCR 等可由成熟 parser 順帶支援，但不阻塞目前 Gate。

## 2. 正式目標

AI Box 不 Own Office / PDF parser engine、OCR engine、chunk algorithm、embedding 或 vector index。AI Box Own：

```text
Original / Source Version
Evidence Locator Contract
Document / DocumentVersion
Product Readiness
Runtime Mapping
Citation Integrity
```

核心流程：

```text
Source / Upload
→ File / Source Validation
→ mature Evidence Normalizer
→ EvidenceChunk[]
→ Retrieval Runtime ingest
→ runtime segment ↔ evidence locator mapping
→ retrieval / citation validation
→ Product READY
→ Active Version promotion
```

## 3. EvidenceChunk Contract

中立 contract 保持最小：

```text
EvidenceChunk
- text
- locator
- content_hash
```

不把 Docling / OCR / provider SDK object 存進核心 Product Schema。

### Locator

至少支援：

```text
PDF
→ page
→ optional bbox

PPTX
→ slide

XLSX
→ sheet
→ row_start / row_end
→ column_start / column_end when meaningful

DOCX
→ heading / section
→ optional page / provenance when reliable
```

Citation locator 的目的是讓使用者能回到原始證據位置；不得用模型自行產生的頁碼 / Sheet 名代替 parser provenance。

## 4. Parser / OCR Baseline

第一版優先使用固定版、可替換的 Docling capability，並把 Gateway 與
Evidence Normalizer dependency / process boundary 分開：

```text
Base / Office
→ convert-core + format-office + feat-chunking

PDF
→ Base / Office + format-pdf + models-local

Selective OCR
→ PDF + feat-ocr-rapidocr-onnx
```

固定版 Docling 的 Standard PDF Pipeline 需要 baseline local layout model；這不代表
Gateway 常駐該 model，也不代表所有文件啟用 OCR。Normalizer 應作為獨立、可限流的
capability，Customer Runtime 的 model / tokenizer / OCR artifact 必須預先下載、固定
revision / digest 並可離線驗證，不可在第一個 request 才取得。

`models-local` 是目前 PDF baseline 的相容性依賴；額外 VLM、formula、picture
description 或更重模型仍屬 enhanced profile，只有 Benchmark 證明品質收益大於資源
成本時才 promotion。

Selective OCR 使用明確 OCR 判斷 / profile；不因安裝 RapidOCR 就對所有數位 PDF
強制 full-page OCR。

XLSX 優先直接使用 DoclingDocument 的 Sheet Group / provenance；除非 Benchmark 證明必要，不另外維護 AI Box 自製 openpyxl parser layer。

如果未來需要其他 parser / OCR，只要能輸出相同 EvidenceChunk contract 即可替換。

## 5. Chunking

Chunking 由成熟 parser / chunker capability 負責。AI Box 不自己維護另一套固定字數 / semantic chunk engine。

驗收要求只關心輸出是否能支援產品：

- Table / Excel 不被切成失去 Header / Row 語意的碎片。
- PPTX 能回到 Slide。
- PDF 能回到 Page。
- Chunk size 對 Retrieval / Context 足夠實用。
- 同一來源重建後 Evidence locator 可重新產生。

Chunker / parser profile 必須可由 Runtime Manifest 追蹤，變更後跑代表性 regression。

## 6. Runtime Ingestion

EvidenceChunk 送入 approved Retrieval Runtime。Runtime 可以保存：

```text
segment text
embedding
vector / keyword index
runtime status
```

這些都是 Derived State。

AI Box 只保存薄 mapping：

```text
runtime_mapping_id
runtime_segment_id
locator_json
content_hash
```

不建立平行 `knowledge_chunks / embedding_records / vector_records / knowledge_index_versions` Product SOT。

## 7. Product Status

一般使用者只需要：

```text
UPLOADING
PROCESSING
READY
FAILED
```

`READY` 至少代表：

```text
Original / Source version available
Evidence normalization succeeded
Runtime ingestion succeeded
Runtime mapping complete
Authorized retrieval probe succeeded
Citation mapping probe succeeded
DocumentVersion selected for Product use
```

Parser 成功、Segment API 成功或 Container 正常都不能單獨標記 `READY`。

詳細 parser / embedding / vector internal status 保留在 Job / Runtime / Operator telemetry，不要求每一階段都建立長期 Product 欄位。

## 8. Document Version / Build-Validate-Switch

修改內容建立新的 `document_version`。

```text
V1 active + READY
↓
Create V2
↓
RuntimeMapping M2 = BUILDING
↓
normalize / ingest / validate
↓
M2 = READY
↓
DB transaction: active_document_version_id = V2
↓
old mapping → RETIRED later
```

新 Version 建置失敗時，V1 繼續服務。

不需要另外建立 `active_index_version` Product Domain；Runtime internal index generation 由 runtime mapping / profile 處理。

Runtime generation replacement 後，如既有 External Source 的 active `DocumentVersion`
內容與來源版本未改變，可由受控 reconciliation 對相同原始 bytes 重新執行 Evidence
Normalizer，並建立 current generation 的新 Runtime Mapping。新 EvidenceChunk 必須通過
既有 `text + locator + content_hash` contract、Runtime ingest、authorized retrieval 與
citation mapping probe；不得以舊 Segment ID 或只複製舊 Citation row 假造成功。

此情況不是文件更新：不得建立新 DocumentVersion、改寫 `active_from` 或 Source sync
checkpoint。任何來源 bytes、source version、scope、cursor、ACL 或 current binding 不一致
都停止 promotion，既有 active Product graph 維持不變。

## 9. Runtime Mapping / Retry

Segment create 等第三方操作若沒有可靠 idempotency key，遇到 ambiguous network failure 時不盲目在同一 Runtime Document 重試到狀態不可判斷。

可以：

```text
M1 BUILDING
→ ambiguous failure
→ M1 FAILED
→ create new M2 BUILDING
→ rebuild
```

Retrieval 只允許 Current + READY mapping，因此 abandoned / duplicate runtime object 不會影響安全；之後再 housekeeping cleanup。

## 10. Dify-specific Guardrail

若目前使用 Dify Segment API：

- AI Box EvidenceChunk 直接成為 Runtime Segment。
- AI Box-managed Dify Document 不允許一般操作員在 Dify Console 直接 Reprocess / Update 成為正式版本。
- 正式 Reprocess 必須從 AI Box Original / External Source 建立新的 DocumentVersion / RuntimeMapping。

這是目前 Runtime guardrail，不是永久綁定 Dify 的 Product Contract。

## 11. Parse Quality / Validation

至少檢查：

- 有合理文字 / 結構。
- Required locator 可追溯。
- Excel / Table 保留足以回答代表性問題的結構。
- OCR 需要時成功，失敗不默默進正式 Retrieval。
- 沒有明顯空白、亂碼或 parser exception 被誤標 `READY`。

## 12. Derived Data / Backup

Derived：

```text
normalized transient document
EvidenceChunk text copy in runtime
embedding
vector / keyword index
runtime upload copy
runtime log
```

Authoritative recovery foundation：

```text
AI Box Product State
AI Box-owned Original File or reliable External Source
Runtime / Parser profile
Secret rebind path
```

Embedding / Vector / Runtime DB 不得成為唯一 Backup Source。

## 13. Capacity / Background Work

大型 parse / OCR / source sync 是 Background Workload。Manual Upload 的 Evidence
normalization / Runtime ingest 已是第一個真實 async workload，因此依 Technical BOM 加入
可替換 worker / queue；Queue implementation 仍不由本 Policy 固定。

Interactive Chat 與 Background Processing 需要 Resource / Concurrency Guardrail，但不提前造完整 Scheduler Platform。

## 14. Evaluation

繁體中文企業文件至少用代表性 PDF、DOCX、PPTX、XLSX 進行 regression：

- Text / structure quality。
- Citation locator。
- Table / Excel accuracy。
- OCR quality。
- Retrieval / answer regression。
- Latency / CPU / memory / disk cost。
- Cold start / model preflight / offline artifact availability。
- `SUCCESS / PARTIAL_SUCCESS / FAILED` 行為；`PARTIAL_SUCCESS` 不得進正式 Runtime。

Parser / chunk profile 替換前先跑相同 Evaluation Set。

## 15. 正式摘要

- 必做格式：PDF / DOCX / XLSX / PPTX。
- AI Box Own Evidence Contract，不 Own parser/chunker engine。
- Docling fixed compatibility profile 是目前 baseline candidate：Office 使用
  `convert-core / format-office / feat-chunking`；PDF 增加 `format-pdf /
  models-local`；OCR 需要時增加 `feat-ocr-rapidocr-onnx`。
- EvidenceChunk = text + locator + content_hash。
- Runtime 保存 segment / embedding / index；AI Box 只保存 segment ↔ locator mapping。
- UI `READY` = 實際 secure retrieval + citation validation 通過。
- Version 更新採 Build → Validate → Switch，失敗保留 Last Known Good。
- 不建立第二套 AI Box chunk / embedding / index SOT。
