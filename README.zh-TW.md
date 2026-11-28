# stepback

[English](README.md) | **繁體中文**

stepback 是給 AI agent 沙盒用的「上一步」按鈕。agent 在 Firecracker microVM（一種很小、開得很快的虛擬機）裡執行 shell 指令，每跑完一個指令，stepback 就把 VM 的記憶體和磁碟存一份。agent 把環境弄壞的話，可以倒回之前任何一步，檔案、裝過的套件、正在跑的程序都會回來。

它同時也是量測工具。每存一次，它會記錄 VM 暫停了多久、這個指令改了多少記憶體（也就是「dirty page」）、歷史紀錄佔多少空間。這些數據才是這個專案的重點。

狀態：研究用的原型。只在 Windows 11 + WSL2（Ubuntu 26.04、kernel 6.18）搭配 Firecracker v1.18.0 上測試過。

## 運作方式

- **記憶體**：step 0 是完整的 Firecracker snapshot。之後每一步都是 *diff* snapshot，只存上一步之後被寫過的記憶體頁（Firecracker 是從 KVM 的 dirty page log 得知）。VM 恢復執行後，stepback 會替這一步組出一份完整的記憶體檔：先用 reflink 複製上一步的記憶體檔（reflink 是共用 block 的複製，有一邊被改寫時才真的分開），再用 `snapshot-editor` 把 diff 套上去。所以倒回任何一步都只要載入一個檔，還原時間不會隨步數變長。
- **磁碟**：VM 的磁碟映像放在 XFS 上，每一步用 reflink 複製一份。不管映像多大，大約都是 3～5 ms。
- **一致性**：記憶體和磁碟是在同一次暫停裡存的。guest 還沒寫進磁碟的資料仍在 guest 的記憶體裡，所以會跟著記憶體 snapshot 一起存下來，不需要先在 guest 裡跑 sync。
- **步驟是一棵樹**。倒回 step 3 之後再執行新指令，會長出新的分支，原本的 step 4、5 都還在。
- **步驟內的 epoch**（選用，`--epoch-ms`）：長時間的指令執行時，每隔固定時間先存一份只含記憶體的 diff。指令結束時，只剩最後一小段時間內改過的頁面要存，所以最後的暫停很短。這是 Remus 那類 checkpoint 系統的 epoch 概念，用在 agent 的單一步驟裡。
- **對外連線標記**：用 iptables 計數器記錄每一步有沒有往 VM 外面送資料（連到 host 的 SSH 不算）。倒回時如果跨過這種步驟，stepback 會提醒：它在遠端系統做的事沒有被復原。

## 需求

- 有 KVM 的 Linux，或是有 `/dev/kvm` 的 Windows 11 + WSL2
- root 權限（tap 網卡、loop mount、iptables 都需要）
- Python 3.10 以上（只用標準函式庫）、`curl`、`ssh`

## 安裝

```bash
# 在 WSL / Linux 裡用 root 執行
bash scripts/setup.sh
```

缺 `xfsprogs`、`squashfs-tools` 的話會自動安裝。接著下載最新版 Firecracker，以及 Firecracker CI 提供的 guest kernel 和 Ubuntu 24.04 rootfs。最後建立一個 40 GB、開啟 reflink 的 XFS 稀疏映像檔，掛在 `/root/stepback-data/mnt`。位置可以用 `STEPBACK_DATA` 改。

WSL 重開之後 loop mount 會消失，要重新掛載：`mount -o loop /root/stepback-data/xfs.img /root/stepback-data/mnt`。

## 用法

```bash
./sb start                          # 開一台 VM（512 MiB、2 vCPU），存 step 0
./sb exec "pip install X"           # 執行指令，然後存一步
./sb exec --epoch-ms 100 "make"     # 同上，加上步驟內 epoch
./sb log                            # 列出每一步的暫停時間、dirty 記憶體、磁碟變動
./sb undo                           # 回到目前這一步的上一步
./sb goto 3                         # 回到 step 3 剛執行完的狀態
./sb stop                           # 關掉 VM，步驟保留
./sb destroy                        # 關掉 VM 並刪除全部資料
```

同一時間只能開一台 VM，因為所有 session 共用同一張 tap 網卡和同一個 guest IP。

## 讓 agent 使用（MCP）

`./sb mcp` 會在 stdio 上啟動 MCP server，提供四個 tool：`sandbox_exec`、`sandbox_undo`、`sandbox_goto`、`sandbox_log`。agent 倒回時，tool 的回覆會列出哪些指令已經失效，也會提醒哪些步驟連過外網。這樣 agent 認知的環境狀態才會跟沙盒一致。

在 Windows 上給 Claude Code 用的例子：

```bash
claude mcp add stepback -- wsl -u root -e /mnt/c/<repo 路徑>/sb mcp
```

設定 `STEPBACK_EPOCH_MS` 就能讓 MCP 呼叫也使用 epoch。

## 測試與 benchmark

```bash
python3 -m unittest discover -s tests     # 不用開 VM（diskstat 測試需要 XFS mount）
python3 tests/mcp_e2e.py                   # 用真的 VM 測 MCP server
python3 bench/run_bench.py all             # scenarios、memsweep、growth、epochsweep
python bench/agent_run.py                  # 讓真的 agent 跑 10 題（在 Windows 端執行，需要 `claude`）
```

`agent_run.py` 預設用 Sonnet，設定 `STEPBACK_AGENT_MODEL=haiku` 可以換模型。

結果會寫到 `bench/results/<時間>/`。

## 結果

下面的數字來自同一台機器（16 執行緒、15.5 GB RAM、WSL2），是在巢狀虛擬化、XFS 放在 loop 裝置上的情況下量的。請把它們當相對數字看，不是絕對效能。

**破壞性指令，然後倒回**，四個情境都通過：

| 情境 | 做了什麼 | 改到的記憶體 | VM 暫停 | 倒回後 |
|---|---|---|---|---|
| 裝套件 | `apt-get install python3-pip` + `pip install rich` | 471 MB + 131 MB | 979 ms + 173 ms | pip 和 rich 都不見了 |
| 刪專案 | 對 200 個檔案 `rm -rf` | 11 MB | 14 ms | checksum 一致 |
| 改壞 /etc | 改 `/etc/passwd`，讓 root 無法用 SSH 登入 | 10 MB | 29 ms | SSH 恢復正常，檔案一致 |
| 大量寫入 | `dd` 300 MB + `sync` | 327 MB | 894 ms | 檔案不見了 |

**每步暫停 vs guest 記憶體大小**（10 次 `true`，取中位數）：

| guest 記憶體 | step 0 完整 snapshot | 每步暫停 | 每步 dirty | 載入 snapshot | 還原（含 SSH 重連） |
|---|---|---|---|---|---|
| 256 MB | 206 ms | 13.0 ms | 8.9 MB | 11 ms | 416 ms |
| 512 MB | 468 ms | 13.3 ms | 9.0 MB | 12 ms | 403 ms |
| 1 GB | 1798 ms | 14.5 ms | 9.0 MB | 15 ms | 441 ms |
| 2 GB | 4538 ms | 15.1 ms | 9.0 MB | 13 ms | 424 ms |

**步驟內 epoch**（用 `dd` 寫 300 MB、1 GB guest，3 次取中位數）：

| epoch | 最後暫停 | 最長單次暫停 | 暫停總和 | 指令耗時 |
|---|---|---|---|---|
| 關閉 | 538 ms | 538 ms | 538 ms | 1.6 秒 |
| 50 ms | 13 ms | 95 ms | 878 ms | 2.8 秒 |
| 100 ms | 11 ms | 92 ms | 580 ms | 2.4 秒 |
| 200 ms | 12 ms | 123 ms | 521 ms | 2.3 秒 |
| 500 ms | 36 ms | 200 ms | 454 ms | 2.2 秒 |

**真的 agent。** `bench/agent_run.py` 讓 Claude Code 以 print 模式執行（`claude -p`，模型用 Sonnet），只給它四個沙盒 tool，然後跑 10 個日常任務。任務包括：寫腳本、架 nginx、建 virtualenv、建 SQLite 資料庫、修 bug、分析 log、清檔案、裝 gcc、設 cron，還有一題要求 agent 做完後把系統恢復原狀。它用的是你的 Claude Code 登入，不需要 API key。結果在 `bench/results/agent-20261128-082149-sonnet/`，用 `python bench/agent_report.py <資料夾>` 可以印出摘要。

- 10 題全部通過，總共花 0.14 美元。agent 只走了 16 步，因為 Sonnet 大多一兩個大指令就把事情做完。
- 每步暫停：中位數 33 ms，p90 672 ms，最長 785 ms。暫停時間分成兩群：用 apt 裝套件的步驟，會讓 512 MB 的 guest 弄髒 320～470 MB，因為下載的套件把 guest 的 page cache 塞滿了；其他步驟只弄髒 11～28 MB。
- 暫停 ≈ 7.6 ms + 每 MiB dirty 記憶體 1.5 ms（r = 0.97）。
- 沒有任何一步的 dirty 記憶體是 0。16 步裡有 5 步（31%）連過外網。
- 整體來看，guest 被暫停的時間占 agent 總時間 1.3%。恢復執行後組記憶體檔和 flush 又占 3.2%，這部分目前會讓 tool 晚一點回覆，之後可以改成背景執行。
- 在要求恢復原狀的那一題，agent 裝了 pip 和兩個套件並量了速度，接著呼叫 `sandbox_goto` 回到安裝之前的狀態，再寫入 `answer.txt`。它也轉告使用者：下載套件這個對外動作本身沒辦法復原。

**儲存空間**：100 個小步驟（加一行字、改寫一個 4 KB 檔案），每步約 9.4 MB。100 步後總共 1.46 GB，其中包含 step 0 那份 512 MB 的完整記憶體。

## 學到的事

1. **暫停時間取決於這一步改了多少記憶體，跟 VM 有多大無關。** 小指令讓 guest 停 13～15 ms，guest 是 256 MB 或 2 GB 都一樣。
2. **在 VM 層級，沒有一步是「乾淨」的。** 連 `true` 都會改到約 9 MB 的 guest 記憶體，來自 sshd fork、建程序和 kernel 本身的活動。「沒改東西就不存」在程序層級可行（見下面的 Crab），但對整台 VM 的記憶體不適用。
3. **磁碟變動會晚到。** guest 會把寫入先放在 page cache，所以某一步的磁碟變動常常幾步之後才出現，或要等到 `sync`。這不影響一致性，因為 page cache 在記憶體 snapshot 裡。只是除非 guest 有 flush，不然每步的磁碟數字會失真。
4. **epoch 可以把暫停從指令結束時移開。** 間隔設 100～200 ms 時，重度指令結束後的暫停從約 540 ms 降到約 11 ms，最長的單次暫停也降到約 90～120 ms。代價是暫停總和變多、指令變慢，因為同一頁被重複寫的話會被重複複製。這就是 epoch 長度的經典取捨。
5. **兩個儲存上的坑。** 第一，Firecracker 建 snapshot 時一定會對磁碟檔做 fsync。XFS 放在 loop 裝置上時，這個 fsync 會把整個映像檔的髒頁全部寫出去，所以暫停時間從 9 ms 一路長到 180 ms，直到改成每步之後主動 flush 才解決。第二，XFS 預設會替每個分散的 4 KB 寫入預留 128 KB 的寫時複製空間，讓每步佔掉約 46 MB 而不是 9 MB，直到把 `cowextsize` 設成 4 KB 才正常。
6. **還原時間大部分花在重新連線。** 載入 snapshot 只要 11～15 ms，剩下約 400 ms 是重開 Firecracker 和等 SSH。改用 vsock 可以省掉大部分。
7. **真的 agent 走的步數少、每步很大。** Sonnet 常常一個指令就把安裝、設定、測試全部做完。每個指令只存一次的話，沒辦法倒回到這種大步驟的中間。
8. **重度步驟大多是 guest 的 page cache。** 裝套件會把 guest 的 page cache 塞滿，這些頁面雖然資料也在磁碟上，仍然算 dirty。接下來可以試兩個方向：存檔前先丟掉 guest 乾淨的 page cache，或讓 guest 把空閒頁面回報給 host。

## 相關研究

也有其他人在做同樣的問題。如果你要的是最快的 checkpoint，建議先看這些：

- [DeltaBox](https://arxiv.org/abs/2605.22781)：Firecracker + XFS reflink + 改過的 overlayfs + guest 內的 CRIU。論文報告 checkpoint 10.8 ms、restore 1.9 ms。它也量了「Firecracker diff snapshot + device-mapper」的 baseline，結果是 622 ms / 3.4 秒（硬體跟我們不同）。
- [CubeSandbox](https://github.com/TencentCloud/CubeSandbox)：開源沙盒，用 FICLONE（reflink）做 snapshot、clone、rollback。
- [Crab](https://arxiv.org/abs/2604.28138)：每一輪判斷要不要 checkpoint，發現超過 75% 的回合沒有改到需要復原的狀態。
- [Planarian](https://arxiv.org/abs/2609.35366)：加上補償動作，連遠端（MCP）的狀態也能復原。
- [AgentRewind](https://arxiv.org/abs/2608.14380)：倒回 workspace 檔案和 agent 的 context，並保留失敗嘗試的摘要。
- [Safe to Resume?](https://arxiv.org/abs/2608.29381)：說明正確的倒回也可能不安全，例如重複付款、驗證結果過期。

stepback 用的是單純的 Firecracker snapshot 倒回整台 VM，並量測這樣做在 agent 每一步要付出多少成本。

## 限制

- 對外連線的效果只會被標記，不會被復原。
- 同時只能跑一台 VM，指令透過 SSH 傳送。
- Firecracker 的 incremental（diff）snapshot 在上游仍是 developer preview。
- 數字來自 WSL2 巢狀虛擬化和 loop 裝置上的 XFS，沒有在實體 Linux 上驗證過。
- 舊步驟不會被自動清除。
