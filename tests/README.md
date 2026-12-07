# 測試

```bash
python tests/run_all.py              # 全部
python tests/run_all.py tags menu    # 只跑檔名含關鍵字的那幾組
python tests/test_tags.py            # 單獨跑一組
```

只需要 `requirements.txt` 裡已有的相依（Pillow、mozjpeg-lossless-optimization），
不需要 pytest。每組測試都是獨立的腳本，通過回傳 0、失敗回傳 1。

## 安全性

每組測試都在 `tempfile.mkdtemp()` 開出來的暫存資料夾裡跑，
`_harness.Sandbox` 會把 `config` 裡所有路徑（來源庫、工作區、失敗區、
各式快取與對照表）改指到那裡，結束時整個刪掉。
**不會讀寫你 config 裡設定的真實收藏庫**，也不會留下任何快取檔。

## 各組涵蓋什麼

| 檔案 | 涵蓋範圍 |
|---|---|
| `test_tags.py` | 標籤解析：雜訊關鍵字與樣式、斜線拆成多標籤、重複去除、手動標籤取代、切割規則 |
| `test_analysis.py` | 快取/待解析計數、解析額度上限、逐檔 log 只印新解析、無標籤包仍被分析、排行榜不被掃描順序截斷、追加解析 |
| `test_menu.py` | 選單列出筆數與各選項名稱、全排名翻頁（上下頁/跳頁/結束）、追加解析輸入驗證、名次直接選取 |
| `test_tagging_flows.py` | 三條歸類流程：`[F]`→`[T]` 關鍵字標籤、`[S]` 切割規則精靈、`[T]` 直接加入標籤（自訂名稱、重新標記是取代、各種不該動手的情況），含「不得更動檔名」與「不觸發重新解析」 |
| `test_convert.py` | PNG 轉檔不得蓋掉同名 JPG、30 組撞名併發、轉檔失敗不留殘骸 |
| `test_failures.py` | 壞檔搬移與說明檔、缺 7-Zip 不誤搬、WebP（含動圖）與非圖片內容位元組不變 |
| `test_jpeg_efficiency.py` | `jpeg_efficiency.py` 研究工具：輸入唯讀、量到的位元組數等於 `resize._encode`、壞檔不拖垮整批且錯誤寫在 CSV 的 error 欄、彙總與「改門檻」的數學、圖表座標含負值、zip/rar/7z/資料夾/單檔取樣（rar 用手工組的 RAR5 + 真的 7-Zip 驗證，沒裝 7-Zip 時自動跳過那一組） |
| `test_jpeg_origin.py` | `jpeg_origin.py` 偵測 PNG 是否從 JPEG 解碼而來：各品質與 4:4:4 要抓到、裁切位移要找回、乾淨／縮放／平滑漸層／純色不能誤判、用偵測品質轉確實比固定品質更接近原圖、輸入唯讀、壞檔不拖垮 |
| `test_archive_check.py` | `archive_check.py` 與選單 [V]：判定與處置和 resize 解壓失敗時一致（unopenable / partial、逐成員明細）、I/O 錯誤與不支援格式不搬、7-Zip 複查（假的 subprocess.run）、搬完才寫 log 且用的是 resize 原本的 `move_to_failed_dir` / `write_failed_report`、搬之前檢查壓縮包與 log 都不撞名（含孤兒 log）、預覽／取消／搬移失敗、併發數取自 `ARCHIVE_CHECK_WORKERS`、命令列與選單接線、進度檔 checkpoint（Ctrl+C 中斷後接續、只讀沒做過的、檔案變動就重檢、不同來源／模式不沿用、預覽結果可直接沿用來搬、壞掉的進度檔忽略、不確定的結果不記、存檔頻率、`--resume` / `--fresh`） |
| `test_jpeg_policy.py` | JPG 重壓設定的不變量：壓完的檔案下一輪不會被再挑中（掃過 13 個目標品質值，含邊界 Q85）、舊版 Q92 產出不被再壓、改目標品質會讓效率不足標記失效 |
| `test_resize_launch.py` | 選單 `[X]` 直接執行 Resize：直接處理 / 查看效率不足標記 / 忽略標記重評、空工作區不空跑、不依賴工作目錄、失敗代碼會顯示；標記清單的輸出格式；真的跑一次 `resize.py --list-flags` |
| `test_lowgain_and_done.py` | 效率不足標記不再來回空轉（含同名碰撞）、完成目錄三條路徑與 mtime 保留 |
| `test_surrogate.py` | 檔名含落單 surrogate 時，所有快取檔仍能寫入、讀回並對得上原檔 |

## 寫新測試

用 `_harness` 裡的東西：`Sandbox`（暫存環境）、`make_zip` / `make_png_zip`（造測試包）、
`capture`（收 stdout）、`feed_input`（餵互動式輸入）、`Checker`（收集檢查結果）。
照著現有的檔案寫一個 `main()` 回傳 `checker.finish()` 即可，`run_all.py` 會自動撿到。
