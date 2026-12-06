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
- **指令通道**：指令透過 vsock（host 和 VM 之間的虛擬 socket）送進 guest。guest 裡有一個小程式（`stepback/guest_agent.py`，由 `scripts/setup.sh` 裝進 rootfs），把每個指令當成一個工作來執行，輸出存在檔案裡。這樣設計是因為 Firecracker 每次拍 snapshot 都會重置所有 vsock 連線：host 只要重新連上、再查一次那個工作就好，指令本身會繼續跑。舊的 session，或沒裝這個小程式的 guest，會改用 SSH。
- **背景整理**：一次 checkpoint 分成短的關鍵部分（暫停、snapshot、複製磁碟、恢復）和比較慢的後續工作（組出這一步的完整記憶體檔、量測、flush）。MCP server 會在 agent 思考下一步時，用背景執行緒做後續工作，下一次 checkpoint 或倒回之前會先等它做完。CLI 則還是當場做完，因為程式一結束就會關掉。
- **步驟內的 epoch**（選用，`--epoch-ms`）：長時間的指令執行時，每隔固定時間先存一份只含記憶體的 diff。指令結束時，只剩最後一小段時間內改過的頁面要存，所以最後的暫停很短。這是 Remus 那類 checkpoint 系統的 epoch 概念，用在 agent 的單一步驟裡。
- **暫停前先 flush**：Firecracker 在 VM 暫停期間一定會對磁碟檔做 fsync。stepback 會在暫停前、guest 還在跑的時候，先對磁碟檔做一次 `fdatasync`，讓暫停期間的 fsync 幾乎沒事可做。設定 `STEPBACK_PRE_FLUSH=0` 可以關掉。
- **page cache 上限**（選用，`--cache-cap N`）：把指令放進 guest 裡的 cgroup 執行，並設定 `memory.high = N MiB`。重度指令的檔案快取會一直重複使用同一批頁面，不會擴散到整個 guest，所以 diff 會比較小（見下面「讓重度步驟變便宜」）。
- **對外連線標記**：用 nftables 計數器（放在自己的獨立表格裡）記錄每一步有沒有往 VM 外面送資料（連到 host 的流量和 vsock 都不算）。倒回時如果跨過這種步驟，stepback 會提醒：它在遠端系統做的事沒有被復原。讀不到計數器時，一律當作這一步有連外。

## 需求

- 有 KVM 的 Linux，或是有 `/dev/kvm` 的 Windows 11 + WSL2
- root 權限（tap 網卡、loop mount、iptables、nftables 都需要）
- host 上要有 Python 3.10 以上（只用標準函式庫），guest 裡要有 Python 3（Ubuntu rootfs 本身就有），另外還要 `curl`、`ssh`、`nft`

## 安裝

```bash
# 在 WSL / Linux 裡用 root 執行
bash scripts/setup.sh
```

缺 `xfsprogs`、`squashfs-tools` 的話會自動安裝。接著下載最新版 Firecracker，以及 Firecracker CI 提供的 guest kernel 和 Ubuntu 24.04 rootfs。最後建立一個 40 GB、開啟 reflink 的 XFS 稀疏映像檔，掛在 `/root/stepback-data/mnt`。位置可以用 `STEPBACK_DATA` 改。

WSL 重開之後 loop mount 會消失，要重新掛載：`mount -o loop /root/stepback-data/xfs.img /root/stepback-data/mnt`。

如果你是在 guest 小程式出現之前裝好的，執行一次 `bash scripts/install-guest-agent.sh`，之後新開的 session 就會用 vsock。

## 用法

```bash
./sb start                          # 開一台 VM（512 MiB、2 vCPU），存 step 0（加 --channel ssh 可不用 vsock）
./sb exec "pip install X"           # 執行指令，然後存一步
./sb exec --epoch-ms 100 "make"     # 同上，加上步驟內 epoch
./sb exec --cache-cap 128 "apt-get install -y gcc"   # 同上，page cache 上限 128 MiB
./sb peek "cat /etc/hostname"       # 執行指令但不存成一步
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

設定 `STEPBACK_EPOCH_MS` 或 `STEPBACK_CACHE_CAP_MB`，就能讓 MCP 呼叫也使用 epoch 或 page cache 上限。設定 `STEPBACK_ASYNC=0` 的話，MCP server 會等每次 checkpoint 全部做完才回覆。

## 測試與 benchmark

```bash
python3 -m unittest discover -s tests     # 不用開 VM（diskstat 測試需要 XFS mount）
python3 tests/mcp_e2e.py                   # 用真的 VM 測 MCP server
python3 tests/vm_e2e.py                    # vsock 上的 epoch、失敗的指令、背景整理、倒回後的資料完整性
python3 bench/run_bench.py all             # scenarios、memsweep、growth、epochsweep、cachecap、heavysize、channel、restoremode、postrestore
python bench/agent_run.py                  # 讓真的 agent 跑 10 題（在 Windows 端執行，需要 `claude`）
```

`agent_run.py` 預設用 Sonnet，設定 `STEPBACK_AGENT_MODEL=haiku` 可以換模型。如果它因為 Claude 用量上限停下來，可以設定 `STEPBACK_AGENT_OUT=<那一輪的資料夾>`，再把剩下的題目名稱傳進去重跑，結果會併進同一輪。

結果會寫到 `bench/results/<時間>/`。

## 結果

下面的數字來自同一台機器（16 執行緒、15.5 GB RAM、WSL2），是在巢狀虛擬化、XFS 放在 loop 裝置上的情況下量的。請把它們當相對數字看，不是絕對效能。

這一節和「讓重度步驟變便宜」裡的數字，都是用 SSH 通道、後續工作當場做完的情況下量的。改用 vsock 和背景整理之後的變化，請看下面的「等得更少」。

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
- 加上暫停前 flush（現在是預設）之後，同樣 10 題再跑一次，也是 10 題全過，花 0.11 美元，走了 17 步。重度步驟弄髒的記憶體跟上次差不多，但暫停從 504～785 ms 降到 209～402 ms（中位數 652 → 319 ms）。p90 從 672 ms 降到 330 ms，guest 被暫停的時間占比從 1.3% 降到 0.7%（`bench/results/agent-20261129-031505-sonnet/`）。這一輪的連外計數器是壞的（nftables 的 chain 取名叫 `fwd`，剛好是 nft 的保留字），所以每一步的連外流量都顯示為未知。這已經修好了，`tests/mcp_e2e.py` 現在也會檢查。
- **Sonnet 和 Haiku 的比較**：在目前的設定下（vsock、背景整理、暫停前 flush）跑同樣 10 題：

  | 模型 | 通過 | 花費 | 步數（每題） | 倒回 | 暫停 p50 / p90 | guest 被暫停的時間 |
  |---|---|---|---|---|---|---|
  | Sonnet | 10/10 | 0.193 美元 | 17（1.7） | 1 | 20 / 498 ms | 占 0.9% |
  | Haiku | 10/10 | 0.015 美元 | 27（2.7） | 1 | 33 / 748 ms | 占 1.5% |

  Haiku 會把工作拆成比較多、比較小的指令。例如在倒回那題，Sonnet 一步就把套件裝完，Haiku 分成三步，所以 Haiku 的重度步驟比較多，暫停時間也比較多。兩個模型都只在倒回那題自己用了倒回。Sonnet 那輪跑到第 8 題時碰到用量上限，剩下 2 題是等額度重置後補跑的（`bench/results/agent-20261207-024025-sonnet/`、`bench/results/agent-20261207-023336-haiku/`；用 `python bench/agent_compare.py <資料夾> <資料夾>` 可以印出比較）。
- 在要求恢復原狀的那一題，agent 裝了 pip 和兩個套件並量了速度，接著呼叫 `sandbox_goto` 回到安裝之前的狀態，再寫入 `answer.txt`。它也轉告使用者：下載套件這個對外動作本身沒辦法復原。

**儲存空間**：100 個小步驟（加一行字、改寫一個 4 KB 檔案），每步約 9.4 MB。100 步後總共 1.46 GB，其中包含 step 0 那份 512 MB 的完整記憶體。

## 讓重度步驟變便宜

真實 agent 那輪顯示，暫停時間幾乎都集中在少數重度步驟，主要是裝套件。我們用三個重度指令測了三種做法，每次都從同一個存檔狀態、512 MiB 的 guest 開始。三個指令是：`apt-get install gcc`、用 `dd` 寫 300 MB 再 `sync`、用 `tar` 讀遍整個 `/usr`（只讀不寫）。

**丟掉 guest 的快取，或回報空閒頁面，都沒有用。** Firecracker 會把 dirty bitmap 標記的頁面全部寫出去，而 balloon 裝置丟掉頁面時不會清掉這個標記（v1.18.0 的 `src/vmm/src/vstate/memory.rs` 裡的 `dump_dirty` 和 `discard_range`）。guest 已經釋放的頁面還是會被存，只是存成全零。這點是讀原始碼確認的，沒有另外做實驗。

**用 guest 的 cgroup 限制 page cache**（`--cache-cap`）。dirty bitmap 算的是頁面數量，不是寫入次數，所以一直重複使用同一小批頁面的指令，留下的 diff 就小。每步 dirty 記憶體：

| 指令 | 不限 | 256 MiB | 128 MiB | 64 MiB |
|---|---|---|---|---|
| `dd` 300 MB + `sync` | 330 MB | 276 MB | 145 MB | 78 MB |
| `tar` 讀遍 `/usr`（只讀） | 280 MB | 276 MB | 190 MB | 148 MB |
| `apt-get install gcc` | 380 MB | 372 MB | 230 MB | 逾時 |

只是讀檔也會弄髒 guest 記憶體，因為資料要先複製進 guest 的 page cache。上限設成 64 MiB 時，apt 和 dpkg 本身的記憶體也被算進去而不夠用（`memory.high` 會連它們自己的記憶體一起算），一直被限速，直到 900 秒逾時。

**暫停前先 flush。** 只加上限的話，暫停幾乎沒變短：`dd` 加 64 MiB 上限時只弄髒 78 MB，卻還是停了約 300 ms。這段暫停其實是 Firecracker 對磁碟檔做 fsync，把 guest 剛寫的 300 MB 寫出去。改成在暫停前由 host 先 flush 磁碟檔，這些工作就移到暫停之外了。兩次的平均：

| 指令 | 什麼都不做 | 只開 flush | 只加上限 | 上限 + flush |
|---|---|---|---|---|
| `dd` 300 MB + `sync` | 685 ms | 409 ms | 299 ms（64 MiB） | **55 ms**（64 MiB） |
| `apt-get install gcc` | 585 ms | 339 ms | 640 ms（128 MiB） | **261 ms**（128 MiB） |

兩個做法要搭配才有效：上限縮小暫停裡記憶體的部分，flush 拿掉磁碟的部分。flush 本身花了 20～360 ms，但這段時間 guest 照常在跑。暫停前 flush 現在預設開啟。

**上限不適合當真實 agent 的預設值。** 我們用 `--cache-cap 128` 重跑 agent 任務。在 `venv` 那題，Sonnet 選擇安裝 `python3-full`，這會連帶裝一大堆套件。在 128 MiB 上限下，apt 和 dpkg 被限速卡了 20 分鐘以上，而不設上限時同一題只花 38 秒。agent 會裝什麼事先無法得知，所以上限預設關閉。對於已知的工作，例如會串流寫入大檔案的 build，它仍然有用。

**guest 大小決定上限。** 不加上限時，`apt-get install gcc` 在 256 MiB 的 guest 弄髒 207 MB，512 MiB 弄髒 379 MB，1 GiB 弄髒約 500 MB，暫停分別約 0.3 秒、0.5～1.6 秒、2.5～2.7 秒。重度步驟會盡量填滿 page cache，所以最長的暫停會隨 guest 記憶體變大。

這台機器上的暫停時間雜訊很大。同樣的設定，這次停 225 ms，下次可能停 815 ms，因為 WSL 主機的 I/O 會干擾。dirty 記憶體的數字則每次都很接近。

原始資料：`bench/results/20261128-224247`（上限 256～64）、`20261128-231825`（上限 × flush）、`20261128-232419`（guest 大小）。

## 等得更少：vsock 和背景整理

agent 每一步實際要等什麼？要等指令的往返時間，再加上 checkpoint。我們在 512 MiB 的 guest 裡跑了 15 個小步驟（在檔案後面加一行），每步之間停 1 秒當作 agent 在思考，然後倒回 5 次。中位數：

| 設定 | 指令往返 | checkpoint | agent 每步要等 | VM 暫停 | 每步 dirty | 倒回 |
|---|---|---|---|---|---|---|
| SSH、當場做完（之前） | 153 ms | 421 ms | 576 ms | 13.6 ms | 9.2 MB | 454 ms |
| vsock、當場做完 | 10 ms | 389 ms | 399 ms | 11.3 ms | 5.0 MB | 175 ms |
| vsock、背景整理 | 10 ms | 17 ms | **27 ms** | 11.1 ms | 4.9 MB | 209 ms |

- vsock 省掉 SSH 的握手：指令往返從約 150 ms 降到約 10 ms。倒回時也不用再等約 330 ms 讓 SSH 重新連上，snapshot 載入後 60～100 ms guest 小程式就會回應。
- 背景整理把組記憶體檔和 flush 從 agent 的等待時間裡拿掉了。agent 現在只要等暫停本身，加上暫停前的 flush。
- 少了 sshd，一個小步驟弄髒的 guest 記憶體從約 9 MB 降到約 5 MB。

另外用真的 agent 跑了兩題（nginx 和倒回那題），在 vsock＋背景整理下也都通過（`bench/results/agent-20261201-024305-sonnet/`）。每次在 agent 送出下一個指令之前，後續工作都已經做完了，所以下一次 checkpoint 從來不用等它。

原始資料：`bench/results/20261201-024128`。

**更快的倒回。** 以前每次倒回都會把 host 的網路設定（`ip`、`iptables`、`nft`）重跑一遍，大約花 37 ms。現在如果 tap 網卡已經是開的就跳過，改在背景重新檢查。用 vsock 時，倒回一次現在約 140 ms（`bench/results/20261207-023133`）。8 次倒回的中位數拆開來看：關掉舊的 Firecracker 程序 41 ms、複製磁碟 4 ms、啟動 Firecracker 7 ms、載入 snapshot 15 ms、等 guest 小程式回應 50～70 ms。guest 通常第一次連線就會回應，只是那一次本身就要約 45 ms。下一節會查清楚原因。

## 倒回後的 page fault（實驗性的 userfaultfd 還原）

**等的是什麼。** 從載入 snapshot 到 guest 小程式第一次回應之間，Firecracker 程序發生了約 1,200 次 page fault，等待時間是 74～106 ms，平均每次 fault 60～90 µs，比一般的 minor fault 慢了大約五十倍。我們先把記憶體檔從 host 的 page cache 清掉再測，結果一樣，所以不是讀磁碟造成的。為了分辨時間是花在 host 的 page fault，還是花在巢狀虛擬化建立分頁表（EPT），我們改用 Firecracker 的 userfaultfd（「Uffd」）後端來還原，由我們自己的頁面服務程式（`stepback/uffd_handler.py`）在 VM 恢復之前填入 guest 記憶體。先把 512 MB 全部填好的話，guest 恢復後 8 ms 就回應了；用原本的檔案映射則要約 45 ms。所以成本確實是 host 的 page fault。

**照 REAP 的做法記錄工作集。** 全部先填要 200～350 ms，比它省下的 fault 時間還多。所以跟 REAP 一樣，頁面服務程式會記下 guest 從恢復到回應之間碰到了哪些頁面（約 1,850 頁），下次恢復前只先填這些頁，只要約 9 ms。有兩個細節決定了做法值不值得：

- Python 啟動要約 50 ms，不能放在倒回的過程裡。所以頁面服務程式是預先啟動、在旁待命的，等 Firecracker 連上時才告訴它要服務哪一步。
- 填完工作集之後，不能再把其餘記憶體整批填滿。512 MB 全部填成匿名記憶體的話，下次倒回時關掉這台 VM 會多花約 20 ms。在 `uffd-lazy` 模式下，其餘頁面在 VM 存活期間按需填入；每次 fault 會把周圍 256 KB 一起填，因為一次只填一個 4 KB 頁面要繞一趟 Python（約 130 µs），會讓之後讀 64 MB 從 0.25 秒變成 2.2 秒。

倒回時間（8 次中位數），每次還原都有檢查：page cache 裡的資料完整、kernel 沒有 BUG／Oops，而且之後存的新一步也能正確還原：

| 還原方式 | 關舊 VM | 載入（含預填） | guest 回應 | 倒回總計 |
|---|---|---|---|---|
| 檔案映射（預設） | 47 ms | 12 ms | 47 ms | 117 ms |
| uffd，全部先填 | 85 ms | 351 ms | 8 ms | 438 ms |
| uffd，工作集＋背景補齊 | 72 ms | 14 ms | 9 ms | 109 ms |
| uffd，工作集＋按需（`uffd-lazy`） | 51 ms | 14 ms | 11 ms | **91 ms** |

倒回之後馬上對一個只存在 guest page cache 裡的 64 MB 檔案算雜湊，檔案映射要 247 ms，`uffd-lazy` 要 258 ms。

`uffd-lazy` 讓倒回快了約 22%，但預設仍然是檔案映射。lazy 模式多了一個 Python 程序，必須跟 VM 活得一樣久；它一旦掛掉，guest 下次碰到還沒填的頁面就會卡住。要使用的話，設定 `STEPBACK_RESTORE=uffd-lazy`。`tests/vm_e2e.py` 在兩種模式下都會通過。原始資料：`bench/results/20261207-063010`（還原方式）、`bench/results/20261207-063140`（倒回後讀 64 MB）。

以上都是在 WSL2 巢狀虛擬化下量的，在這種環境下，每次第一次接觸頁面的成本特別高。在實體機上，檔案映射的 fault 應該便宜得多，差距可能會變小，但我們沒有量過。

## 學到的事

1. **暫停時間取決於這一步改了多少記憶體，跟 VM 有多大無關。** 小指令讓 guest 停 13～15 ms，guest 是 256 MB 或 2 GB 都一樣。
2. **在 VM 層級，沒有一步是「乾淨」的。** 連 `true` 透過 SSH 執行都會改到約 9 MB 的 guest 記憶體，來自 sshd fork、建程序和 kernel 本身的活動；透過 vsock 則約 5 MB。「沒改東西就不存」在程序層級可行（見下面的 Crab），但對整台 VM 的記憶體不適用。
3. **磁碟變動會晚到。** guest 會把寫入先放在 page cache，所以某一步的磁碟變動常常幾步之後才出現，或要等到 `sync`。這不影響一致性，因為 page cache 在記憶體 snapshot 裡。只是除非 guest 有 flush，不然每步的磁碟數字會失真。
4. **epoch 可以把暫停從指令結束時移開。** 間隔設 100～200 ms 時，重度指令結束後的暫停從約 540 ms 降到約 11 ms，最長的單次暫停也降到約 90～120 ms。代價是暫停總和變多、指令變慢，因為同一頁被重複寫的話會被重複複製。這就是 epoch 長度的經典取捨。
5. **兩個儲存上的坑。** 第一，Firecracker 建 snapshot 時一定會對磁碟檔做 fsync。XFS 放在 loop 裝置上時，這個 fsync 會把整個映像檔的髒頁全部寫出去，所以暫停時間從 9 ms 一路長到 180 ms，直到改成每步之後主動 flush 才解決。第二，XFS 預設會替每個分散的 4 KB 寫入預留 128 KB 的寫時複製空間，讓每步佔掉約 46 MB 而不是 9 MB，直到把 `cowextsize` 設成 4 KB 才正常。
6. **還原時間原本大部分花在重新連線。** 載入 snapshot 只要 11～15 ms。用 SSH 時，剩下約 400 ms 是重開 Firecracker 和等 SSH。改用 vsock、也不再重跑網路設定之後，倒回約 140 ms，大部分花在舊的 Firecracker 程序結束（約 40 ms），以及還原後的 guest 第一次回應（約 50 ms）。
7. **真的 agent 走的步數少、每步很大。** Sonnet 常常一個指令就把安裝、設定、測試全部做完。每個指令只存一次的話，沒辦法倒回到這種大步驟的中間。
8. **重度步驟大多是 guest 的 page cache，再加上磁碟的 fsync。** 事後才丟掉快取沒有用，因為 Firecracker 還是會把所有 dirty 過的頁面存下來。用 guest 的 cgroup 限制 page cache，能讓 dirty 量保持在小範圍；在暫停前先由 host flush，能把磁碟 fsync 移出暫停。兩者一起用，寫入 300 MB 的暫停從 685 ms 降到 55 ms，apt 安裝從 585 ms 降到 261 ms。
9. **遺失一張 diff，會讓某一步在沒有任何警告的情況下壞掉。** 每拍一次 diff snapshot，Firecracker 就會清空 dirty bitmap。有一次測試中，指令在拍了幾張 epoch diff 之後失敗，這些 diff 沒有被套用到任何一步。結果下一步的記憶體變成新舊頁面混在一起，還原後 guest kernel 在 vsock 驅動裡 panic，而 host 這邊完全沒有察覺。現在還沒套用的 diff 會記在 session 狀態裡，下一次 checkpoint 一定要全部套用，即使指令失敗也一樣。`tests/vm_e2e.py` 涵蓋這個情況；我們刻意把舊行為放回去時，這個測試確實失敗了。
10. **倒回後的等待是 page fault，用工作集可以解決大部分。** guest 能回應之前，約 1,200 次第一次接觸的 fault 要花約 45 ms。在恢復前先填好 guest 那時需要的約 1,850 頁（REAP 的想法），可以降到約 10 ms。但細節決定值不值得：頁面服務程式的啟動要放在倒回之外，也不要填那些只會讓下次關 VM 變慢的記憶體。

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
- 同時只能跑一台 VM。
- `STEPBACK_RESTORE=uffd-lazy` 是實驗功能：guest 在整個生命週期內都要依賴一個 Python 頁面服務程式。
- guest 小程式會以 root 執行任何送來的指令，而且沒有驗證。host 上任何能打開該 session `v.sock` 的程式，都能在 guest 裡執行指令。
- Firecracker 的 incremental（diff）snapshot 在上游仍是 developer preview。
- 數字來自 WSL2 巢狀虛擬化和 loop 裝置上的 XFS，沒有在實體 Linux 上驗證過。
- 舊步驟不會被自動清除。
- `--cache-cap` 限制的是指令全部的記憶體，不只檔案快取。設得太低，吃記憶體的指令會慢到幾乎不動（apt 在 64 MiB 下一直沒跑完）。
