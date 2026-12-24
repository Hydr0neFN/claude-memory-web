[English](README.md) · **繁體中文**

# claude-memory-web

Claude 換一個工作階段就全忘了，筆電上學到的事，桌機上的它也不知道。這個專案讓它們共用同一份記憶：內容是 Markdown 檔，每寫一次就一個 git commit，Claude 透過 [MCP](#連接-claude-mcp) 存取，我用瀏覽器看。整套跑在一台 Raspberry Pi 4 上，只要四個 Python 套件，不用建置。

<img src="docs/img/read.png" width="820" alt="網頁介面顯示一篇備份筆記：左邊是分類樹，中間是表格和標記過的決定，右邊列出各段落上次查證的日期，其中一個太舊標成紅色">

每個 `## ` 段落都能記上次查證的日期，太久沒查就變紅。標成「已決定」的行隨時找得到，拍板過的事不用重吵。截圖裡的資料是編的。

## 整體長怎樣

```mermaid
flowchart LR
  A["Claude Code、<br/>claude.ai、App"] -->|"/mcp"| R["REST API<br/>規則只有一份"]
  B["瀏覽器"] -->|"/"| R
  R --> F["Markdown 檔"]
  F --> G["每次寫入<br/>一個 git commit"]
```

檔案分三種：`/memory/{category}` 放事實（短、一檔一主題），`/docs/{slug}` 放工作文件（交接、操作手冊），`/skills/{domain}` 放可重複使用的做法。搜尋可以用 BM25 替整個段落排名，問句裡有個詞對不上，還是找得到。細節看 [API 文件](docs/api.zh-TW.md)。

## 兩邊同時改同一個檔

好幾個 agent 都在寫的時候，最怕的是一存檔就默默蓋掉別人的內容。所以每次寫入都要帶上自己是改哪一版的 ETag（git blob SHA）。檔案已經被別人改過的話，API 回 `409`，瀏覽器會列出蓋下去會少掉什麼：

<img src="docs/img/conflict.png" width="820" alt="存檔衝突視窗：對方版本和我的版本的差異，按鈕有繼續編輯、載入對方版本、用我的覆蓋">

歷史紀錄也是 git：任何一版都能看、能比對、能還原，還原會是一個新的 commit。

## 連接 Claude (MCP)

`POST /mcp` 是一個 MCP 伺服器（Streamable HTTP、無狀態、純 JSON），有十四個工具：`memory_list`、`memory_index`、`memory_search`、`memory_get`、`memory_get_many`、`memory_lint`、`memory_write`、`memory_edit`、`memory_delete`、`memory_history`、`memory_pins`、`memory_recent`、`memory_issue_pass`、`memory_revoke_pass`。設了 `MEMORY_GRAB_URL` 就會多出第十五個工具 `memory_grab`：它請另一個服務挑出剛好能回答問題的那幾行，挑不出來就改用排名搜尋。用戶端什麼都不用裝。

- **claude.ai 和 Claude App：** Settings → Connectors → Add custom connector，URL 填 `https://<host>/mcp`。用 Google 或 GitHub 登入後按 Allow。連線會列在網頁的 MCP 頁面（`/#/keys`），也在那裡中斷。
- **Claude Code：** 在同一頁簽一把金鑰，指令會直接組好給你：

  ```bash
  claude mcp add --transport http --scope user memory https://<host>/mcp \
    --header "Authorization: Bearer <mem_ key>"
  ```

  不加 `--header` 就走同一套 OAuth 登入。

## 誰碰得到什麼

| 憑證 | 給誰用 | 範圍 |
|---|---|---|
| 登入（GitHub、Google、passkey） | 人 | 網頁介面，限允許清單內的帳號 |
| `mem_` 金鑰 | agent | 有名字，可以一把一把撤銷 |
| OAuth 授權 | MCP 用戶端 | 只能打 `/mcp`；access token 一小時到期 |
| pass | 要搬大文件的沙箱 | 只有 `/docs`、只限指定名稱、不能刪；閒置 5 分鐘失效 |
| `dst_` token | 會讀到不可信內容的外派工作 | 唯讀，只看得到擁有者放行的分類 |

其他寫在[驗證與存取](docs/auth.zh-TW.md)。

## 執行

部署就是把檔案複製過去、重啟服務。同一份程式可以同時服務好幾個完全分開的儲存庫，`/mcp` 也能改成只做認證、再轉送到另一台伺服器的代理，見[營運與部署](docs/operations.zh-TW.md)。[replication/](replication/README.md) 是每次 commit 後把儲存庫複製到備用機的腳本，故障切換要手動做。

想不架伺服器、不登入就看介面，用 `devstub.py`：它在 `:8123` 上接假的 API。它要讀兩個 repo 裡沒有的檔案，先建出來：

```bash
printf '## Notes\n\n- hello\n' > protocol.md
cp protocol.md projects-web.md
python3 devstub.py
```

`node rendertest.js` 檢查算繪、差異比對、導覽和 passkey 的程式碼。離線測試放在 `tests/`，見[開發](docs/development.zh-TW.md)。

| 主題 | English | 繁體中文 |
|---|---|---|
| REST API、命名空間、搜尋 | [api.md](docs/api.md) | [api.zh-TW.md](docs/api.zh-TW.md) |
| 驗證、金鑰、passkey、提供者 | [auth.md](docs/auth.md) | [auth.zh-TW.md](docs/auth.zh-TW.md) |
| 部署、多執行個體、轉送 | [operations.md](docs/operations.md) | [operations.zh-TW.md](docs/operations.zh-TW.md) |
| 檔案、開發、備註 | [development.md](docs/development.md) | [development.zh-TW.md](docs/development.zh-TW.md) |

## 授權條款

Apache-2.0，見 [LICENSE](LICENSE)。此次變更之前的版本仍可依 MIT 授權使用。
