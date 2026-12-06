# HCL Verse 郵件用戶端

這是一套可安裝的 Python 命令列工具與程式庫，透過 HTTPS 存取 HCL Verse／Domino 郵件。此專案與原本的自動化程式庫分開，可獨立檢視、版本管理及發佈。

## 目前狀態

這是從既有、曾經實際使用的程式整理出的第一個可分享版本。`0.1.0` 目前定位為試用版；正式提供同仁使用前，建議先以多位同仁的帳號及各預計支援的平台完成驗證。

## 系統需求

- Python 3.10 或更新版本
- 可連線至公司 Domino／Verse 伺服器的網路
- 具有所需 Domino HTTP 端點存取權限的個人 Verse 帳號

## 從專案目錄安裝

在專案目錄中建立並啟用虛擬環境，再安裝套件。

### Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install .
$env:HCL_USERNAME = "your-id@ecic.com.tw"
$env:HCL_PASSWORD = Read-Host "Verse 密碼"
verse-mail --help
```

### macOS／Linux

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install .
export HCL_USERNAME='your-id@ecic.com.tw'
read -rsp 'Verse 密碼：' HCL_PASSWORD; export HCL_PASSWORD; echo
verse-mail --help
```

請使用自己的帳號。程式從 `HCL_USERNAME`（或 `HCL_USER`）及
`HCL_PASSWORD`（或 `HCL_PASS`）環境變數讀取帳密；請勿將帳密寫入程式碼或提交到版本庫。程式不會預設使用任何同仁的帳號或 mailfile；登入後會探索目前使用者的 mailfile，若探索失敗便停止。

## 唯讀操作

預設只提供唯讀命令：

```sh
verse-mail test
```

診斷命令會登入、列出資料夾和近期收件匣郵件、讀取一封信，並列出今天的行事曆。它會在終端輸出一小段信件本文預覽和行事曆項目名稱；請在適當的環境執行。

也可以從 Python 程式呼叫：

```python
from hcl_verse_client import VerseClient

client = VerseClient()
client.login()
inbox = client.list_view("inbox", count=20)
if inbox["entries"]:
    message = client.get_document(inbox["entries"][0]["unid"])
    print(message["subject"])
```

## 寫入操作

搬移及寄送郵件在命令列和程式介面中都預設停用。只有確定要執行寫入操作時，才在子命令前加上 `--enable-write`：

```sh
verse-mail --enable-write move <UNID> <來源資料夾> <目的資料夾>
verse-mail --enable-write send --to person@example.com --subject "主旨" --html "<p>本文</p>"
```

使用 Python 呼叫時，也必須在建立用戶端時明確啟用寫入：

```python
client = VerseClient(enable_write=True)
```

寄信命令會實際寄出郵件；執行前請確認收件者和內容。搬信會變更郵件所在的資料夾。

## 設定與安全說明

- 預設伺服器為 `https://mail1.ecic.com.tw`；命令列命令可用 `--base` 指定其他伺服器網址。
- 為配合現有部署設定，程式目前不驗證 TLS 憑證。請只在核准的公司網路環境使用，勿透過不受信任的網路傳送帳密。
- 每位使用者都應使用自己的帳號登入。請勿共用密碼、Cookie 或登入工作階段。
- 程式透過 HTTPS 端點存取郵件，不需要 IMAP／SMTP。

## 專案結構

```text
pyproject.toml
src/hcl_verse_client/   # 套件程式碼與命令列介面
```
