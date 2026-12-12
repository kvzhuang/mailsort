# mailsort

類似 [SaneBox](https://www.sanebox.com/) 的 Gmail 自動分類，自架在自己的機器上。
透過 IMAP 直接在 Gmail 伺服器上整理信件，手機、電腦、任何郵件 App 看到的都是整理好的結果。

- **只加標籤、移出收件匣，絕不刪信**：所有信都找得回來
- **不用 AI、不讀內文**：只看寄件者、主旨、郵件清單標頭；信件內容不離開你的機器
- **保守**：判斷不了的信留在收件匣；驗證碼、登入通知、資安通知永遠留在收件匣
- **會學習**：把信拖回收件匣、或手動丟進分類標籤，下次同一個寄件者就照做
- **自動標已讀**：分類標籤裡超過設定時數沒讀的信自動標已讀；同一個寄件者累積幾次「沒讀就被標已讀」後，他的新信送達就直接已讀（你讀了就歸零）
- **每日摘要**傳到 Telegram（選用）
- 只用 Python 標準函式庫（3.11+），沒有額外相依

## 分類

| 標籤 | 放什麼 |
|---|---|
| `@Later` | 不急的信：自動通知、`noreply` 寄件者、學到的規則 |
| `@News` | 電子報、促銷信（有 `List-Unsubscribe`／`List-Id` 等標頭） |
| `@BlackHole` | 你丟進來的寄件者，之後的信直接進這裡 |

判斷順序：自己寄的／已加星號 → 設定的「一定留收件匣」 → 驗證碼、資安通知 → 學到的規則 → 你寄過信的對象 → 郵件清單標頭 → 自動通知 → 預設（留收件匣）。

## 安裝

1. **Gmail 應用程式密碼**：先開[兩步驟驗證](https://myaccount.google.com/signinoptions/twosv)，再到[應用程式密碼](https://myaccount.google.com/apppasswords)建立一組。
2. **設定**：
   ```sh
   cp .env.example .env && chmod 600 .env   # 填入帳號與應用程式密碼
   cp config.example.toml config.toml        # 依需求修改
   ```
3. **測試與預覽**（都不會動信）：
   ```sh
   python3 mailsort.py check       # 登入測試
   python3 mailsort.py preview 7   # 收件匣最近 7 天的信會怎麼分
   ```
4. **背景執行**（systemd 使用者服務）：
   ```sh
   cp systemd/mailsort.service ~/.config/systemd/user/
   systemctl --user daemon-reload
   systemctl --user enable --now mailsort
   ```
   預設是 `mode = "dry-run"`（試跑：只記錄、不動信）。確認分類合理後，把 `config.toml` 的 `mode` 改成 `"live"`。

## 指令

```sh
python3 mailsort.py check                 # 登入測試
python3 mailsort.py preview [天數]        # 預覽分類，不動信
python3 mailsort.py once                  # 跑一輪
python3 mailsort.py daemon                # 持續執行（systemd 用）
python3 mailsort.py digest                # 立刻傳一份摘要
python3 mailsort.py rule <寄件者或@網域> <inbox|later|news|blackhole|forget>
python3 mailsort.py rules                 # 列出學到的規則
python3 mailsort.py autoread              # 列出「沒讀就被自動標已讀」的寄件者計數
python3 mailsort.py autoread reset <寄件者>  # 把某個寄件者的計數歸零
```

工具（`tools/`）：

- `import_sanebox.py [天數] [--apply]`：從 SaneBox 的 `@SaneLater` 匯入寄件者規則
- `compare_sanebox.py [天數]`：拿規則跟 SaneBox 的分類比對一致率
- `mark_read.py "<標籤>" ...`：把整個標籤標成已讀

## 檔案

| 檔案 | 進 git？ | 說明 |
|---|---|---|
| `mailsort.py` | ✅ | 主程式 |
| `config.example.toml` | ✅ | 設定範本 |
| `config.toml` | ❌ | 你的設定（可能含個人信箱、網域） |
| `.env` | ❌ | Gmail 應用程式密碼 |
| `mailsort.db` | ❌ | 學到的規則、聯絡人、處理紀錄（個人資料） |

## 測試

```sh
python3 tests/test_mailsort.py
```

用模擬的 Gmail 測試分類、學習、摘要等流程。注意：模擬環境抓不到 Gmail 實際的怪異行為（例如在 INBOX 用 `STORE -X-GM-LABELS (\Inbox)` 會回 OK 卻不生效），改動 IMAP 操作後請用真實信箱驗證。
