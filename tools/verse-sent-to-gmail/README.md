# Verse 寄件備份 → Gmail（Apps Script）

把**自己的** HCL Verse 寄件備份定時複製到**自己的** Gmail（標籤 `Notes_Import`），包含附件、內嵌圖片與中文／Big5 內文。以 Google Apps Script 執行，不需要常開的電腦。

- **狀態**：試用版。標準模式（DAS）只在一位使用者的帳號上完整驗證過；預設的備案模式以瀏覽器驗證過端點（含附件下載），完整匯入流程仍在實測中。
- **維護者**：（待填）
- **介面**：Apps Script 專案；尚無 MCP，AI 不會因為這份程式就能呼叫它。

## 運作方式

1. 用你的 Verse 帳密以 HTTPS 登入（與 `hcl-verse-client` 相同的 Domino 端點，不需要 IMAP／SMTP）。
2. 讀取寄件備份清單（`($Sent)` 檢視），逐封取得內容，重建成 EML（預設使用不需要 DAS 的備案模式，見下方「讀信模式」）。
3. 用 Gmail API 的 `insert`（類似 IMAP APPEND）匯入你的 Gmail，只掛上 `Notes_Import` 標籤，**不會進收件匣**、不會標成未讀、不會觸發通知；信件日期使用原本的寄出日期。
4. 把已上傳信件的 UNID 記在指令碼屬性，下次略過，不會重複上傳。
5. 每小時由觸發器自動執行一次；每次最多跑約 4.5 分鐘，沒做完的下次接續。

## 讀信模式

預設**一律使用備案模式**，不需要信箱啟用 Domino Data Service（DAS），所有同仁的行為一致，也不需要請管理員改任何設定。

| | 備案模式（預設） | 標準模式（DAS，選用） |
| --- | --- | --- |
| 啟用方式 | 預設（`USE_DAS = false`） | 把 `Code.gs` 開頭的 `USE_DAS` 改成 `true` |
| 讀信方式 | Verse 網頁自己讀信用的端點（`?OpenDocument&Form=l_inlineJSON`），附件用 `$File/…` 下載 | Domino Data Service（`/api/data/documents/…`）；信箱未啟用 DAS（HTTP 403）時自動退回備案模式 |
| 內文 | Domino 轉出的 HTML，沒有純文字版本 | 原始 MIME：保留純文字與 HTML 版本、原始字集（含 Big5） |
| 內嵌圖片 | 內文裡的 `$File` 圖片改成 `cid:` 內嵌（尚未在真實信件驗證） | 依原始結構保留 |
| 收件人 | 優先取 SMTP 位址欄位，否則取 HTML 顯示文字；多半只有名稱 | 取自文件欄位 |
| 附件 | 完整；Gmail 拒收時降級處理 | 完整；Gmail 拒收時降級處理 |
| 標記 | 信件標頭加上 `X-Verse-Mode: inline-json` | — |

兩種模式都對 Verse 唯讀。若想保留原始 MIME 的高保真度，且你的信箱有啟用 DAS，可以改成 `USE_DAS = true`。

## 資料與外部效果（使用前請看）

- **對 Verse 唯讀**：不搬信、不刪信、不寄信。
- **會寫入你的 Gmail**：新增 `Notes_Import` 標籤，並匯入信件副本。Apps Script 會以你的 Google 帳號執行，信件內容會經過 Google 服務。
- **帳密存放位置**：Verse 密碼存在你自己這個 Apps Script 專案的指令碼屬性（明文）。有權限開啟該專案的人都看得到，請勿與他人共用專案。
- **請確認目的地帳號是公司核准的**：若 Gmail 是個人帳號，等於把公司信件送到未經核准的外部服務。使用前請先向 IT 或主管確認。
- 寄件人會轉成你的 email；收件人若只有 Notes 辨識名稱（`CN=…`），會顯示名稱並使用 `@notes.invalid` 佔位位址，原始名稱保留在 `X-Notes-From` 標頭。**這些收件人在 Gmail 不能直接回信。**

## 安裝步驟

1. 開啟 <https://script.google.com>，用要接收信件的 Google 帳號建立新專案。
2. 把 `Code.gs` 的內容貼到專案的程式碼檔。
3. 專案設定 → 勾選「在編輯器中顯示 `appsscript.json` 資訊清單檔案」，把本目錄的 `appsscript.json` 內容貼進去。這會啟用 Gmail 進階服務與所需權限。
4. 專案設定 → 指令碼屬性，新增（永光同仁只需要設 `HCL_USERNAME` 和 `HCL_PASSWORD`，其餘可略）：

   | 屬性 | 必填 | 說明 |
   | --- | --- | --- |
   | `VERSE_BASE` | 否 | Verse 網址，必須是 `https://` 開頭，預設 `https://mail1.ecic.com.tw`；一般同仁不用設 |
   | `HCL_USERNAME` | 是 | 你自己的 Verse 帳號。建議直接填完整 email |
   | `HCL_PASSWORD` | 是 | 你自己的 Verse 密碼，只在這裡輸入 |
   | `MAIL_DOMAIN` | 否 | 帳號不含 `@` 時自動補上的網域，預設 `ecic.com.tw`；一般同仁不用設 |
   | `NOTIFY_TO` | 否 | 失敗通知的收件信箱 |

   關於 `MAIL_DOMAIN`：它用在兩處——登入時，帳號不含 `@` 且原樣登入失敗，會改用「帳號@網域」再試一次；以及組成寄件人位址時（寄件備份裡的寄件人是 Notes 內部格式、沒有 email，程式用你的帳號組成）。預設網域是 `ecic.com.tw`，永光同仁不用設定；`HCL_USERNAME` 填完整 email 時這兩處也都用不到。只有帳號網域不同時，才需要用 `MAIL_DOMAIN` 覆蓋。

5. 依序執行並授權（第一次會跳出授權視窗）：
   - `step1_testLogin`：應顯示「登入 OK」與你的 mailfile 路徑。
   - `step2_listFolder`：應列出寄件備份的封數與前幾封主旨。執行記錄會含信件主旨，貼給別人前請先檢查。
   - `runImport`：手動跑一批，到 Gmail 的 `Notes_Import` 確認信件、附件、中文都正常。
6. 設定 `NOTIFY_TO` 後執行 `testNotify`，確認收得到通知信。
7. 確認沒問題後執行 `installTrigger`，開啟每小時自動執行。要停止就執行 `removeTriggers`。
8. 建議到「觸發條件」頁面，替 `scheduledRun` 打開「失敗通知設定 → 立即通知」，作為備援。

## 失敗通知

`scheduledRun` 在整次執行出錯，或任何一封信上傳失敗時，寄信到 `NOTIFY_TO`（同一種狀況 6 小時內最多一次；恢復正常後清除）。通知內容只有錯誤訊息與失敗信件的 UNID，不含信件內容與密碼。未設定 `NOTIFY_TO` 時只寫執行記錄。

## 已知限制

- **Gmail 會拒收部分壓縮檔**（`Invalid attachment`）。遇到時程式先只略過壓縮檔重試，仍被拒才略過全部附件；內文一律保留。被略過的檔名會寫入執行記錄與信件標頭 `X-Verse-Dropped-Attachments`。**這些附件不會出現在 Gmail。** 程式不會改副檔名等方式繞過 Gmail 的檢查。
- **只處理寄件備份**（`($Sent)` 檢視）。這是 Verse 的寄件備份實際所在；同名的 `(Sent)` 資料夾是空的，請勿改用。
- 信件在上傳前被你移出寄件備份，就不會被上傳。
- 去重記錄只存 UNID，與 Gmail 沒有連動：在 Gmail 刪掉某封信，不會自動補傳。`resetImported` 會清掉全部記錄，之後會**重複匯入**。
- Apps Script 單次執行上限 6 分鐘、單一請求約 50 MB；超大信件可能失敗，會記錄並於下次重試。
- 未驗證的專案授權可能過一段時間失效，執行作業會顯示授權錯誤，手動執行一次 `runImport` 重新授權即可。
- Verse 改版（端點或欄位變動）可能使程式失效。

## 疑難排解

| 現象 | 原因與處理 |
| --- | --- |
| `step1_testLogin` 失敗：沒拿到 cookie | 帳號或密碼錯誤，或密碼已變更。更新指令碼屬性 `HCL_USERNAME`／`HCL_PASSWORD`。 |
| 把 `USE_DAS` 改成 `true` 後顯示「此信箱未啟用 Domino 資料服務（DAS），改用備案讀信模式」 | 正常。該信箱資料庫的「允許 Domino 資料服務」為「永不」，程式已自動退回備案模式，不需處理。 |
| 備案讀信失敗（HTTP 403 或「備案讀信失敗」） | 該帳號沒有讀取該信箱的權限，或 Verse 端點變動。請向 Domino 管理員確認。 |
| 執行作業出現授權錯誤 | 授權過期。手動執行一次 `runImport` 重新授權。 |
| 日期或時間差 8 小時 | 備案模式下，沒有時區標記的日期會當作台北時間；若發現不符請回報。 |
| 收到失敗通知 | 內容含錯誤訊息或失敗信件的 UNID；信件下次執行會自動重試。 |

## 問題回報

請在 repository 開 issue。**不要貼密碼、Cookie、信件內容或含主旨的執行記錄。**
