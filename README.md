# DeviceOn MCP Server（PoC）

讓 AI Agent 透過 MCP 呼叫 DeviceOn Portal REST API：偵測裝置的週期性 CPU 異常、找出造成異常的 process，並在使用者同意後結束它；也能設定門檻告警（例如記憶體超過 85%）。

```
AI Agent (OpenClaw)  ──MCP──▶  DeviceOn MCP Server  ──REST /rmm/v1──▶  DeviceOn Portal  ──MQ──▶  Edge Agent
```

不需要修改 DeviceOn 後端，只使用既有的 API。

## 工具

| Toolset | 工具 | 類型 | 呼叫的 DeviceOn API |
|---|---|---|---|
| common | `list_devices`（`offline_only` 找已關機的裝置，附 `wakeOnLan` 模式與 `lastConnectedAt` 最後上線時間；`recent_first` 依最後上線時間新到舊排序） | 讀 | `GET /v1/devicegroups/devices` |
| diagnose | `analyze_metric_periodicity` | 讀 | `GET /v1/devices/{did}`、`GET /v1/data/devices/{did}/histdata` |
| diagnose | `get_current_metrics`（CPU、記憶體、溫度、各磁碟區空間與磁碟健康度、各網卡使用率） | 讀 | `GET /v1/data/devices/{did}/latestdata?source=autoreport`（`ProcessMonitor`、`HDDMonitor`、`NetMonitor`）+ `NetMonitor` 的即時資料（網卡名稱、速率） |
| diagnose | `measure_network_throughput` | 讀 | `PUT /v1/devicectrl/intermittent_report`（`NetMonitor`）+ `latestdata`（取樣 10–120 秒） |
| diagnose | `capture_top_processes`（`metric`: `cpu` / `memory`） | 讀 | `PUT /v1/devicectrl/intermittent_report` + `GET /v1/data/devices/{did}/latestdata`（取樣多次） |
| diagnose | `find_unresponsive_windows` | 讀 | 遠端執行固定的唯讀檢查（使用者 session，見[遠端執行](#遠端執行是怎麼做的)） |
| diagnose | `find_process_autostart` | 讀 | 遠端終端機執行固定的唯讀查詢：排程工作、服務、Run 機碼、啟動資料夾、執行中的 instance 與父 process |
| control | `request_kill_process` | 讀（只發 token） | `intermittent_report` + `latestdata`（取一份最新的 process 清單）→ 確認後 `PUT /v1/processes`（`action: kill`） |
| control | `get_device_capabilities` | 讀 | `GET /v1/devices/{did}`、`/v1/power/devices/{did}`、`/v1/protection/…`、`/v1/recovery/…`、`/v1/devlog` |
| control | `take_screenshot` | 讀（回傳圖片） | `GET /v1/screenshot/devices/{did}?resType=base64` |
| control | `request_power_action` | 讀（只發 token） | `GET /v1/power/devices/{did}` → 確認後 `PUT /v1/power/device`；`start` 會先檢查 WOL 模式與代理裝置是否在線 |
| control | `find_wol_relay_candidates` | 讀 | `GET /v1/devicegroups/devices?connected=true`，再用終端機問候選裝置自己的子網路（`Get-NetIPAddress`） |
| control | `request_configure_wol` | 讀（只發 token） | 確認後 `PATCH /v1/devices/wol`（需要 `EditDevice` 權限） |
| control | `wait_for_device_online` | 讀 | 輪詢 `GET /v1/devices/{did}` 直到上線 |
| control | `request_disable_autostart` | 讀（只發 token） | 終端機讀目前狀態 → 確認後 `Disable-ScheduledTask` 或 `Set-Service -StartupType Disabled` |
| control | `request_set_data` | 讀（只發 token） | `latestdata`（讀目前值與 asm）→ 確認後 `PUT /v1/devicectrl/data` |
| control | `request_kvm_session` | 讀（只發 token） | 確認後 `POST /v1/kvm`，回傳連線資訊給**人**（只能用 Portal 的瀏覽器 noVNC 開，不支援 UltraVNC） |
| control | `request_protection_action` | 讀（只發 token） | `GET /v1/protection/devices/{did}` → 確認後 `PUT /v1/protection/device` |
| control | `request_recovery_action` | 讀（只發 token） | `GET /v1/recovery/devices/{did}` → 確認後 `PUT /v1/recovery/device` |
| logs | `fetch_device_log` | 讀 | 預設：遠端終端機執行固定的 `Get-WinEvent` 查詢；`source=devlog`：`/v1/devlog/requests` |
| logs | `list_device_events`（DeviceOn 的事件記錄：告警觸發／解除、上下線、電源、遠端操作；可依等級、分類、文字篩選） | 讀 | `GET /v1/events/devices` |
| logs | `analyze_last_shutdown` | 讀 | 終端機執行固定的唯讀查詢（關機相關 System 事件、Application 警告／錯誤、目前記憶體前幾名）+ `histdata`（離線前的記憶體／CPU） |
| rules | `list_alert_rules` | 讀 | `GET /v1/rule-engines?agentId=` |
| rules | `request_set_alert_rule`（`sensor`: `cpu` / `memory` / `temperature` / `<plugin>:<sensorId>`；`above`／`below`） | 讀（只發 token） | `latestdata?sensorId=`（目前值）+ 讀現有規則 → 確認後 `POST /v1/rule-engines` |
| rules | `request_delete_alert_rule` | 讀（只發 token） | 確認後 `DELETE /v1/rule-engines/{id}?agentId=`（只移除這台） |
| remote | `request_run_command` | 讀（只發 token） | 確認後經遠端終端機（Windows：SYSTEM；Linux：用戶提供的 OS 帳號）或 Launch Remote Process（使用者） |
| ota | `list_ota_candidates`（`kind`: `agent` / `app` / `image` / `any`；哪些裝置有更新可裝） | 讀 | `GET /v1/devicegroups/devices`（`upgrade`、`upgradeapp`、`upgradeimg`）＋ `GET /otadevicemanager/group/{gid}/devices`（`newPackageCnt`）＋ `GET /packagecontrol/device/packages/install`（各套件版本） |
| ota | `list_installable_devices`（指定套件，伺服器會提供給哪些裝置） | 讀 | `GET /otadevicemanager/group/{gid}/devices/caninstall` |
| ota | `get_ota_status`（進行中的更新與進度、排程、鎖定、歷史） | 讀 | `/upgradecontrol/bydevice/install/status`、`/schedulecontrol/somedevice/schedule`、`/upgradecontrol/bydevice/summary`（失敗時改讀 OTA 事件） |
| ota | `wait_for_ota_completion`（追蹤一個 OTA 工作直到結束，回報結果） | 讀 | 輪詢 `/upgradecontrol/bydevice/install/status` 與 `/upgradecontrol/bydevice/summary`，映像檔更新期間裝置離線也會繼續等 |
| ota | `get_ota_batch_result`（一次 OTA 工作中各裝置的成功／失敗與原因統計） | 讀 | `GET /upgradecontrol/summary/detail` |
| ota | `check_ota_readiness`（OTA 前的環境檢測，`ready`／`warn`／`blocked`） | 讀 | 上面的 OTA API + 保護狀態、`HDDMonitor`、`ProcessMonitor`、DeviceOn 事件 |
| ota | `diagnose_ota_failure`（最近一次失敗的原因、證據、處理步驟） | 讀 | `bydevice/summary` → OTA 事件 → `bydevice/lastfailed/upgradestatus`，再依類別補讀磁碟、保護、斷線事件 |
| ota | `list_installable_apps`（裝置尚未安裝、平台支援的 app，即 Portal 的「可安裝應用程式」） | 讀 | `/packagecontrol/package/installable/brick?agentId=` |
| ota | `list_installed_apps`（DeviceOn 裝在裝置上的軟體，即 Portal 的「已安裝」：版本、可否更新、可否解除安裝） | 讀 | `/packagecontrol/device/packages/install?agentId=` |
| ota | `list_os_image_packages`（OTA 儲存庫裡已上傳的 OS 映像檔套件，即 Portal 的「OS Upgrade Packages」：版本、平台、升級路徑、儲存區、上傳日期） | 讀 | `GET /packagecontrol/image/packages`（不帶 `stgId` = 所有儲存區） |
| ota_control | `request_ota_install`（單台裝置安裝 agent／app／映像檔更新，也用於失敗後重試） | 讀（只發 token） | 先跑 `check_ota_readiness`，`blocked` 就拒絕 → 確認後 `POST /upgradecontrol/upgrader` |
| ota_control | `request_app_install`（單台裝置安裝尚未安裝的新 app，如 Portal 應用商店；一律人工確認） | 讀（只發 token） | 先跑 `check_ota_readiness`，`blocked` 就拒絕 → 確認後 `POST /upgradecontrol/devgroup/upgrader`（`groupType` + `version`） |
| ota_control | `request_app_uninstall`（單台裝置解除安裝 DeviceOn 裝的 app；不含 agent；一律人工確認） | 讀（只發 token） | 只接受 `removable` 的已安裝軟體 → 確認後 `DELETE /upgradecontrol/upgrader` |
| ota_publish | `search_app_source`（在 winget 套件庫找 app：id、名稱、最新版） | 讀（外網） | `cdn.winget.microsoft.com/cache/source2.msix`（索引，快取一天） |
| ota_publish | `get_app_source`（上架需要的資料：版本、發行者、授權、描述、tags、更新日誌、icon、安裝檔、建議的 app id 與作業系統） | 讀（外網） | winget `versionData.mszyml` + 合併 manifest；`GET /packagecontrol/package/typeValid`、`GET /otadevicemanager/tagDevice` |
| ota_publish | `list_publish_options`（Portal「新增應用程式」的選項：儲存庫、作業系統、分類、提供者、技術支援） | 讀 | `GET /storagemanager/storages`、`/otadevicemanager/tagDevice`、`/packagecontrol/cluster/package/category`、`/cluster/package/company`、`/contact` |
| ota_publish | `request_publish_app`（下載安裝檔、驗 SHA-256 與簽章、產生安裝／解除安裝腳本、組套件；一律人工確認） | 讀（只發 token；會下載安裝檔） | 確認後 `POST /packagecontrol/package` → 輪詢 `byname/package/uploadstatus` → `POST /packagecontrol/package/detail` |
| ota_publish | `request_update_app_icon`（替已上架的 app 換 icon：winget manifest／安裝檔／官網，或指定圖片網址） | 讀（只發 token） | `GET /packagecontrol/package/app` + `package/latest/storageinfo` → 確認後 `PATCH /packagecontrol/package/detail`（其他欄位原值送回） |
| ota_publish | `request_publish_version`（已上架的 app 上架新版本，如 Portal「新增版本」；一律人工確認） | 讀（只發 token；會下載安裝檔） | 確認後 `POST /packagecontrol/package` → 輪詢 uploadstatus → `PATCH /packagecontrol/package/detail`（只送 `version`、`lastupdate`） |
| ota_publish | `list_app_versions`（app 的版本、平台、套件檔名，如 Portal「版本歷史」） | 讀 | `package/latest/storageinfo`、`stg/{stgId}/version`、`GET /packagecontrol/bytype/package?type=` |
| ota_publish | `request_delete_app`（刪除整個 app 或某個版本；一律人工確認） | 讀（只發 token） | 確認後 `DELETE /packagecontrol/bytype/package` 或 `/cluster/package` → 輪詢 deletestatus → 再查版本確認 |
| ota_publish（＋ota_control） | `list_trial_devices`（可當測試機的裝置：在線、作業系統相符、還沒裝這個 app） | 讀 | `otadevicemanager/group/{gid}/devices/caninstall`（`groupType` + `version`）+ 各裝置的 `packagecontrol/device/packages/install` |
| ota_publish（＋ota_control） | `request_trial_install`（在一台測試機上安裝 → 檢查 → 解除安裝 → 檢查；一律人工確認） | 讀（只發 token） | 先跑 `check_ota_readiness` → 確認後 `POST /upgradecontrol/devgroup/upgrader` → 等結果 → `DELETE /upgradecontrol/upgrader` → 等結果 |
| security | `scan_app_vulnerabilities`（App Store 的 app 與版本、各裝置裝了哪些 app 與版本 → 對照表 winget id → CPE → NVD CVE 與 CISA KEV；回傳 app、目前版本、CVE、CVSS、是否在 KEV、修補版本、受影響的裝置） | 讀（外網） | `GET /packagecontrol/package/app/brick?kind=APP`、`package/latest/storageinfo` + `stg/{stgId}/version`、`GET /v1/devicegroups/devices` + 各裝置的 `packagecontrol/device/packages/install`；外網：`services.nvd.nist.gov/rest/json/cves/2.0`、CISA KEV JSON（都快取 24 小時） |
| （自動） | `confirm_action` | **寫（破壞性）** | 執行任何 `request_*` 準備好的動作（包括 kill） |

- `diagnose` 是**純唯讀**；所有會改變裝置的動作（包括 kill）都在 `control`／`remote`，一律經過 `confirm_action`。只開 `common,diagnose` 的部署不能 kill。
- `confirm_action` 只在開啟了 `control` 或 `remote` 這類會改變裝置狀態的 toolset 時才會出現。
- **延後載入**：Claude Code 和 OpenClaw 預設只先給模型 tool 名稱，用到時才載入完整定義，所以 tool 變多也不會每輪吃掉大量 token。`list_devices`、`get_device_capabilities`、`confirm_action` 是幾乎每個任務都會用到的入口，標了 `_meta["anthropic/alwaysLoad"]`，在 Claude Code 會預先載入、省一次搜尋。toolset 的用途是**讓管理者決定這個環境能做什麼**，不是為了省 token。新增 tool 時，名稱維持 `request_`／`get_`／`list_` 等固定開頭，說明第一句用英文寫清楚用途關鍵字（OpenClaw 的搜尋是英文關鍵字比對）。
- **刻意不做群組操作**（`/power/group`、`/protection/group`、告警規則的 `PUT`／`PATCH /rule-engines` 等）：一次確認不應該影響一整群機器。
- **KVM 只能用瀏覽器開**：`request_kvm_session` 回傳的 port 80 是給 Portal 瀏覽器版 noVNC 用的 web port，不是原生 VNC（RFB）port，**UltraVNC 等原生 VNC viewer 不支援**。使用者要到 DeviceOn Portal 該裝置的 KVM 頁面開啟。
- **KVM 檔案傳輸沒有實作**：DeviceOn 用瀏覽器端的 WebRTC 傳檔，MCP server 無法扮演瀏覽器。需要時可用 `request_run_command` 讓裝置自己下載。

### process 清單是怎麼拿到的

這段已在實機（Windows agent）上驗證過，修改相關程式前請先讀：

| 資料 | agent 指令 | 寫入的資料表 | 讀取的 API |
|---|---|---|---|
| 定期回報：**只有** `System Monitor Info`（CPU、記憶體），沒有 process 清單 | autoreport | `plugin_latest_raw_data` | `GET /v1/processes/devices/{did}`、`latestdata?source=autoreport` |
| intermittent report：**完整** ProcessMonitor 資料 | 533 開始 → agent 回 534 | `plugin_live_data` | `latestdata`（不帶 `sensorId`） |

- 所以抓 process 的工具會先呼叫 `intermittent_report`（`interval` 和 `timeout` 單位是秒，必須是整數），要求 agent 在一段時間內每隔幾秒上傳完整資料，再從 `latestdata` 讀取。Portal 網頁的即時頁面也是這樣做的。
- **不使用 `GET /v1/processes/devices/{did}`**：它只讀定期回報那張表（通常沒有 process 清單），而且在 Portal 端會依裝置回報 interval 快取。
- `plugin_live_data` 會一直保留**最後一次** intermittent 的資料，可能是好幾小時前有人開網頁時留下的。工具只採用伺服器時間戳**比觸發前更新**、而且**含有 process 清單**的快照，其餘一律略過。kill 前的確認和 kill 後的驗證也遵守同樣的規則，拿不到新資料時寧可不 kill（`aborted_no_fresh_data`）。

### 磁碟空間是怎麼拿到的

已在實機驗證（2026-11-25，Windows 10／11 與 Ubuntu 22.04 agent）。來源是 `HDDMonitor` plugin 的定期回報（`latestdata?source=autoreport`），每 60 秒左右更新一次，也有歷史資料。

| 資料 | sensorId | 單位 |
|---|---|---|
| 每個磁碟區的總空間／剩餘空間 | `/DiskInfo/Disk C:/Total Disk Space`、`/DiskInfo/Disk C:/Free Disk Space` | MB |
| 每顆實體磁碟的健康度（剩餘壽命）、溫度 | `/hddInfoList/Disk0/health`、`/hddInfoList/Disk0/hddTemp` | %、°C（0 代表磁碟沒有回報） |

- `get_current_metrics` 回傳 `disks.volumes`（`total_mb`、`free_mb`、`used_pct`、`free_sensor`）和 `disks.drives`（`health_pct`、`temp_c`）。磁碟區使用率 ≥ 90%，或剩餘空間不到 5 GB（磁碟區 ≥ 20 GB 時），或健康度 ≤ 30% 時，會在 `notes` 提醒，並附上設定告警的寫法。
- 剩餘空間的歷史可以用 `analyze_metric_periodicity(sensor='<free_sensor>')` 讀取；不過磁碟空間通常只會一直減少，不是週期性的變化。
- 裝置離線時，裝置資訊裡沒有 plugin 清單，但仍然會讀取最後一次回報的值。
- **磁碟讀寫 IO 不在這裡**：`HDDMonitor` 的即時資料（不帶 `source`）有 `readSpeed`／`writeSpeed`／`activeTime`，但在測試的 SQFlash 磁碟上一直是 0，而且不在定期回報裡。要看 IO 需要另外做工具，透過遠端終端機取樣。

### 網路使用量是怎麼拿到的

已在實機驗證（2026-11-25，DESKTOP-MT3CC6E、wun-NB141205、nvorinnxafer750a1）。來源是 `NetMonitor` plugin，和 process 清單一樣分成兩層：

| 資料 | 內容 | 更新 |
|---|---|---|
| 定期回報（`source=autoreport`） | **只有** `netUsage`：每張網卡的使用率，佔連線速率的 % | 約 60 秒一次，有歷史資料 |
| 完整資料（`plugin_live_data`） | `adapterName`、`adapterDescription`、`netStatus`、`Link SpeedMbps`、`sendThroughput`／`recvThroughput`（佔連線速率的 %，兩者相加等於 `netUsage`）、`send/recvDataInterval`（bytes/s） | 只有觸發 intermittent report 才會更新，平常可能是幾小時前的資料 |

- `get_current_metrics` 的 `network.adapters`：使用率取自定期回報（最新），網卡名稱和連線速率取自完整資料（附 `adapter_info_age_sec`）。每張網卡附 `usage_sensor`，可以直接給 `analyze_metric_periodicity` 看歷史；使用率 ≥ 80% 時 `notes` 會提醒。
- `measure_network_throughput`：觸發 `NetMonitor` 的 intermittent report（每 2 秒上傳一次），取樣 `duration_sec` 秒，回傳每張網卡上傳／下載的平均與尖峰 Mbps，以及 `peak_usage_pct`。量的是**目前的流量**，不是網速測試，工具本身不會產生流量。
- **Mbps 用「使用率 % × 連線速率」計算**：Windows 的 `recvDataInterval` 一直是 0，即使下載使用率大於 0（實測 13%），所以不能用。連線速率未知時才改用 bytes 計數（`rate_basis: byte_counters`）。
- `Link SpeedMbps = 4294` 是 2³² bps 溢位，出現在 Hyper-V 等虛擬網卡上，當成速率未知。
- 只列出已連線的網卡。閒置（< 0.001%）的虛擬網卡（`br-*`、`docker*`、`veth*`、`vEthernet`、說明含 Virtual／Hyper-V／Wi-Fi Direct 的）會隱藏，隱藏的數量放在 `hidden_adapters`。Ubuntu 那台有 19 張網卡，只會顯示 `enP9p3s0`。
- Ubuntu 的定期回報裡網卡會重複出現，依名稱去除重複。網卡的 group 名稱是跳脫過的（`Index2@2DEthernet 2`），sensorId 要照原樣用；中文名稱（`乙太網路`）會正常傳回。
- agent 端的數值約 6 秒（Linux 更久）才更新一次，20 秒的量測大約只有 2–4 筆不同的數值，結果會附 `distinct_readings`。
- 沒有延遲、掉包，也沒有各 process 的網路用量；DeviceOn 沒有回報這些資料。

### 安全設計

- **兩段式 kill**：`confirm_action` 只接受 `request_kill_process` 發出的 token，不接受 pid。Agent 無法跳過「詢問使用者」這一步。token 只能用一次，預設 5 分鐘後失效，只存在記憶體中。
- **PID 重用保護**：確認 kill 前會重新讀取 process 清單；如果 pid 已經屬於其他程式名稱，就中止並回報 `aborted_pid_reused`。
- **保護清單**：系統關鍵 process 和 DeviceOn agent 本身（`cagent`、`systemd`、`lsass.exe` 等，見 [config.py](src/deviceon_mcp/config.py)）一律拒絕。可以用 `DEVICEON_PROTECTED_PROCESSES` 擴充。
- **稽核記錄**：每次 kill 的申請、執行、中止都會寫進 `deviceon_mcp.audit` logger（輸出到 stderr）。DeviceOn 端也會留下 `SetKillPrc` 操作事件。
- **所有會改變裝置的動作都是兩段式**：`request_*` 只做檢查，回傳摘要、警示和 token（工具標成 readOnly），`confirm_action` 才真的執行。檢查內容依工具而定：開關機比對裝置支援的動作和在線狀態；寫入資料拒絕唯讀或不存在的感測器並列出「目前值 → 新值」；保護／還原檢查軟體是否已安裝、啟用，遠端還原前確認遠端備份存在。
- **LLM 自己寫的腳本（`remote` toolset）**：要同時設定 `DEVICEON_TOOLSETS` 含 `remote` **和** `DEVICEON_ALLOW_REMOTE_COMMAND=true` 才會開啟。摘要會附上完整腳本；拒絕 `-EncodedCommand`（看不出內容）；對刪除、格式化、關機、停服務、kill、改登錄檔、改帳號、下載、動態執行、改安全設定、提到受保護的 process 等寫法加上警示。腳本上限 2500 字元。
- **YOLO 模式（`DEVICEON_AUTO_CONFIRM`，預設關閉）**：列出的動作（逗號分隔，或 `all`）在 `request_*` 就直接執行並回傳結果（`auto_confirmed: true`），不發 token、不用 `confirm_action`，適合反覆調整腳本的開發／測試情境。動作名稱：`run_command`、`kill_process`、`power`、`set_data`、`kvm`、`protection`、`recovery`、`wol_config`、`disable_autostart`、`set_alert_rule`、`delete_alert_rule`、`ota_install`（映像檔除外）。`app_install`、`app_uninstall` 註冊了但永遠不會自動執行。
  - 仍然有效的檢查：保護清單、PID 重用、拒絕 `-EncodedCommand`、腳本長度、在線狀態等 request 階段的檢查都照做；稽核記錄會多一行 `action auto-confirmed (YOLO)`。
  - **命中風險樣式的腳本仍然要確認**：`run_command` 在 YOLO 下只自動執行沒有風險警示的腳本（例如查詢類）；有刪除、停服務、kill 等警示的會照常回傳 token 和 `auto_confirm_skipped`。
  - 寫錯名稱或該動作所屬的 toolset 沒開，server 會拒絕啟動。開啟後對應的 `request_*` 工具會改標成 destructive，server instructions 也會告訴 Agent 不用先詢問。
  - 在 Claude Code，`request_*` 已在 `allow`，所以 YOLO 的動作完全不會跳出視窗；`confirm_action` 保留在 `ask`，只有被判定為風險的請求才會用到。建議只在個人環境用 `"DEVICEON_AUTO_CONFIRM": "run_command"`，不要寫進共用的 `.mcp.json`，也不要和 HTTP 模式一起用。
- **防 prompt injection**：process 名稱、視窗標題、log、截圖、指令輸出都來自裝置，回傳時都標註為不可信資料；server 的 instructions 也要求 Agent 不要照著裝置資料裡的文字行動。
- **權限**：使用 DeviceOn 帳號呼叫 API，沿用 DeviceOn 原本的角色和裝置群組權限。建議建立專用的服務帳號，只授予 `GetData`、`GetSensor`（`intermittent_report` 需要）、`GetProcess`、`EditProcess` 權限，以及目標裝置群組。要用 `request_configure_wol` 時另外需要 `EditDevice`；`rules` toolset 需要 `GetThreshold`、`AddThreshold`、`DeleteThreshold`；`list_device_events` 需要 `GetEvent`。`ota` toolset 需要 `GetDevice`、`GetEvent`、`GetData`，`list_ota_candidates` 的 Portal 數字另外要 `EditProcess`；`ota_control` 用的帳號要能看到要安裝的套件；OTA 的 REST API 大多沒有權限檢查，只看帳號能看到哪些套件和裝置（見下一節）。

### OTA 是怎麼運作的

已讀過後端原始碼（`com.rest.ota`、OTALib `UpgradeControllerExt`、`DeviceUpgradeEventHandler`、`InformationsFromDB`，2026-12），**還沒有在實機上驗證**。`ota` toolset 全部唯讀。要從 MCP 開始安裝，另外開 `ota_control`（見下方「從 MCP 安裝」）；排程、中止、移除和群組安裝都沒有開放，要到 Portal 操作。

- OTA 的 API 路徑沒有 `/v1`（例如 `/rmm/upgradecontrol/...`），清單回應包成 `{"total", "e": [...]}`。狀態類 API 查不到資料時，伺服器會每 100 ms 重查一次，直到 `Timeout` header 指定的時間（預設 1000 ms），所以工具一律送 `Timeout: 0`。
- **可以更新的裝置**：裝置清單 API 的每台裝置都有 `upgrade`（OTA 儲存庫有更新的 agent）、`upgradeapp`、`upgradeimg`（agent 已驗證可安裝的映像檔套件，含 `current_version` → `target_version`）。注意 `current_version` 是第一個可安裝套件的 `imgBaseVer`，不是裝置實際的映像檔版本，所以工具把它改名為 `package_base_version`。Linux 裝置的實際版本由 `get_ota_status`、`wait_for_ota_completion` 和 `request_ota_install` 透過遠端終端機讀 `/etc/OEMInfo.ini` 取得（`OS_Distro` + `Officialbuild_Image_Version`，例如 `UBUNTU24.04-JP7.2 V0.2.0`）。`GET /v1/devices/{did}` 沒有 `upgradeimg`，也沒有群組資訊，所以單台裝置的這些資料改從清單 API 依 agentId 篩選取得。
- **`upgradeapp` 不可靠，以 Portal 紅色數字為準**：`upgradeapp` 由 Worker 的儲存庫掃描（`StorageScanner.checkDeviceHasNewApp`）定期更新，期間可能是舊值。Portal「App 應用管理 › 我的設備」的紅色數字則是 `GET /otadevicemanager/group/{gid}/devices` 的 `newPackageCnt`，每次請求時依目前帳號即時計算：已安裝的軟體中，儲存庫有新版本的數量，**包含 agent**。實機上曾發生 Portal 顯示 1、`upgradeapp` 卻是 false 的情況。所以 `list_ota_candidates` 也會讀這支 API，回傳 `updatable_packages`。
  - **每個套件的明細**來自 `GET /packagecontrol/device/packages/install?agentId=`，也就是紅色數字背後的清單。每個套件有目前版本、最新版本，以及最新版套件的全名 `pkgName`（可以直接當 `pkg_name` 傳給 `check_ota_readiness`）。
  - 有明細時，以明細為準：agent 套件算成 agent 更新，其他套件算成 app 更新。`check_ota_readiness` 和 `list_ota_candidates` 共用這套判斷，結果會一致。
  - `list_ota_candidates` 只幫前 10 台裝置取明細，在線的優先；其餘裝置要用 `check_ota_readiness(did)` 看。
  - 只有數量、沒有明細時，數量大於 0 且沒有 agent 更新，就算成 app 更新；有 agent 更新時，數量要大於 1 才算。
  - 群組裝置那支 API 需要 `EditProcess` 權限。兩支都讀不到時，會退回只看旗標，並在 notes 註明。
- **伺服器自己只擋四種情況**：離線、保護開啟（`enable`）、裝置鎖定（`lock` 不是 `"None"`）、裝置不存在。agent 開始執行時，會再檢查 OS／架構／tag；映像檔還會檢查硬體、基底版本和 A/B 分割。`check_ota_readiness` 補上沒人檢查的部分：
  - 剩餘空間：Windows 看 C:，其他系統看 4 GB 以上的磁碟區。少於 1 GB 為 block，少於 5 GB 為 warn。
  - 磁碟健康度：30% 以下時，映像檔為 block，其他套件為 warn。
  - CPU ≥ 90% 或記憶體 ≥ 95%：warn。
  - 24 小時內斷線 3 次以上：warn。
  - 正在執行的 OTA：block。
  - 7 天內有 OTA 失敗：warn。
  - agent 版本低於 1.4.23：warn。
  - 指定 `pkg_name` 時，檢查伺服器是否會把這個套件提供給這台裝置。
- **殘留的 OTA 鎖**：部署開始時，裝置會被鎖成 `OTA: Device is upgrading package...`，要等 agent 回報部署結果才會解除。agent 沒有回報的話，鎖會一直留著，之後的 OTA 都會被拒絕（`DEVICE_LOCKED`）。鎖還在但沒有任何 OTA 在跑時，工具會標成殘留的鎖。
- **失敗原因以 OTA 事件為準**：`DeviceUpgradeEventHandler` 寫入的事件訊息（分類 OTA，subtype `UPGRADE_DOWNLOAD`／`UPGRADE_DEPLOY`／`UPGRADE_UNINSTALL`）格式如下：
  ```
  <pkgName> #TK#deploy finished#TK##TK#. Result:#TK# (<agent 錯誤號碼>)#TK#<錯誤訊息>#TK##TK#.#TK#
  ```
  後面可能接著換行和安裝程式的輸出。工具從錯誤訊息反查錯誤碼，再依類別給出處理步驟：network、disk_space、package、compatibility、install、rollback、precondition、busy、aborted、timeout、agent。工作摘要（`bydevice/summary`）的 `errorMsg` 也是這些事件，用 CRLF 串接。
- **後端已知 bug：狀態 API 的錯誤碼解碼錯誤**：`device_upgrade_status.error_code` 存的是錯誤碼的**數值**，但 `InformationsFromDB.fromDeviceUpgradeStatus` 用 `EErrorCode.values()[code]`，也就是用**順序位置**轉回名稱。
  - 因為 40–42 被註解掉，從 43 開始名稱就錯了。例如 `CONNECTION_FAILED`（48）會顯示成 `OUTOF_DISK_LIMITATION`。
  - agent 端的錯誤碼（SUEC 2001 起、映像檔 3000 起、CURL 200001 起）超出陣列範圍，`lastfailed/upgradestatus` 直接回 500。
  - 工具的處理方式：回報的名稱在 Java 列舉中的順序位置，正好就是存進資料庫的數值，用它還原真正的錯誤碼（`fix_status_error`）。遇到 500 時改讀事件，並說明原因。
  - 後端修正方式：改成 `EErrorCode.valueOf(int)`，共 7 處。
- **從 MCP 安裝（`ota_control`）**：開了 `ota_control` 會自動一起開 `ota`。流程是 `check_ota_readiness(did)` → `request_ota_install(did, pkg_name)` → 使用者同意 → `confirm_action` → `wait_for_ota_completion` 自動追到結束並回報結果（不用使用者再問進度）。
  - **追蹤進度**：`wait_for_ota_completion` 每 15 秒查一次，過程中回報進度（下載／安裝百分比），工作結束就回傳成功或失敗；失敗會建議 `diagnose_ota_failure`。映像檔更新時裝置重啟離線，它會繼續等到裝置回來。預設最多等 30 分鐘（上限 60 分鐘），逾時就回傳目前進度，可再呼叫一次接著等。安裝在呼叫前 10 分鐘內已經結束的（app 更新可能 20 秒就裝完）也算。
  - 送出的請求和 Portal 設備頁完全相同：`POST /upgradecontrol/upgrader`，內容是 `{agentIds: [一台], pkgName, stgId, pkgOwnerId}`。伺服器只回答是否受理（`errorCode` 為 `SUCCESS`），下載和部署接著在 agent 上非同步進行。
  - **只接受這台裝置確實需要的更新**，打錯字或別的平台的套件都送不出去：
    - 映像檔：只能是 `upgradeimg` 裡 agent 已驗證可安裝的套件。
    - app／agent：只能是已安裝軟體的新版（`packagecontrol/device/packages/install`），或 `GET /v1/devices/upgrade-info/{agentId}` 給的 agent 套件，也就是 Portal「升級 Agent」按鈕用的那個，`pkgOwnerId` 為 0。
    - 尚未安裝過的新 app 不能從這裡裝。
  - **環境檢測是 `blocked` 時直接拒絕，不發 token**。`warn` 的項目會列在 warnings 讓使用者決定。
  - **按下確認時會再檢查一次**：裝置是否在線、有沒有被鎖、是否已有 OTA 在跑。條件變了就不送出。
  - **映像檔安裝一律要人工確認**：就算 `DEVICEON_AUTO_CONFIRM` 包含 `ota_install` 也一樣。環境檢測有 warn 時也要確認。
  - **安裝新 app**：`list_installable_apps(did)` → `request_app_install(did, app[, version])` → 使用者同意 → `confirm_action` → `wait_for_ota_completion(did, pkg_name=<app>)`。做法和 Portal 應用商店相同：
    - 只接受清單裡、這台還沒裝的 app（用 app id 或完整標題）。已安裝的會被擋下，並提示改用 `request_ota_install` 更新。
    - 版本預設取最新，可指定；儲存庫取 `package/latest/storageinfo` 的第一個，和 Portal 預選相同。
    - Solution 套件走另一支 API，不支援，請用 Portal。
    - **一律人工確認**：`DEVICEON_AUTO_CONFIRM` 包含 `app_install` 也不會自動執行。版本沒有簽章或不是最新版會列在警告。
  - **解除安裝**：`list_installed_apps(did)` → `request_app_uninstall(did, app)` → 使用者同意 → `confirm_action` → `wait_for_ota_completion`。做法和 Portal「已安裝」分頁的解除安裝按鈕相同：
    - 只接受 DeviceOn 裝的、且 `removable` 為 true 的軟體（Portal 也是這樣才讓按鈕可按）。不是透過 DeviceOn 裝的程式不在清單裡。
    - **DeviceOn agent 一律拒絕**，移除後裝置會失聯。
    - 裝置離線、被鎖或已有 OTA 在跑時直接拒絕。
    - **一律人工確認**：`DEVICEON_AUTO_CONFIRM` 包含 `app_uninstall` 也不會自動執行。
  - **失敗後重試**：用同一個 `pkg_name` 再呼叫一次 `request_ota_install` 即可，因為舊版還在，套件仍會被列為可更新。`diagnose_ota_failure` 在 `ota_control` 開啟時會直接建議這麼做。
- **「Deploying」（`WAIT_RESULT`）通常只是結果還沒寫進去**：工作摘要的結果是從 OTA 事件推導的（`InformationsFromDB.setOTADeviceInfoFromEvent`），找不到這個 session 的事件就顯示 `#TK#DEPLOYING#TK#`（超過 24 小時改成 `RECORD IS NOT EXIST`）。Worker 會**同步**解除裝置的鎖、更新已安裝清單，但結果事件是經訊息佇列**非同步**寫進事件資料庫（`EventManager.insertEvent` → `sendRequest`），所以裝置一解鎖就查，常會看到「Deploying」，稍後就變成結果（實例：session 1950 的解除安裝，事件時間是開始後 3.2 秒，但 23 秒時查仍是 Deploying，之後變 SUCCESS）。工具的處理方式：
  - **用工作的開始時間判斷，不看訊息文字**：REST 回應裡的 `#TK#…#TK#` 會被 `ResponseMsgFilter` 翻譯（API 實際回 `Deploying`，依語系也可能是中文），早期用大小寫敏感的 `"DEPLOYING"` 比對，永遠比對不到，結果每個還在等結果的工作都被當成「結果遺失」，`wait_for_ota_completion` 會立刻結束（實例：Sublime Text 4 的試裝，工具 1 秒就判定安裝失敗，裝置其實還在下載，進度 55%）。現在 24 小時內一律算「還在等」，而且只有 success／failed／already_installed／not_started 才算最終結果。
  - OTA 歷史裡這種工作會附上 `note` 說明，不當成失敗。
  - `wait_for_ota_completion` 在工作結束後最多再等 120 秒結果；逾時時如果工作已經不在執行，回傳 `result_pending`（而不是誤導的「Still running」）。
  - 試裝：安裝結果還沒寫入，但已安裝清單有這個版本，視為安裝成功；**解除安裝結果還沒寫入則回報 `uninstall_result_pending`**，不用已安裝清單判斷，因為解除安裝失敗時 DeviceOn 也會把 app 從清單移除（session 1938）。
  - 超過 24 小時仍沒有結果的工作，才是 agent 的回報真的遺失了，要看 agent 的 log。
- 錯誤碼表 [codes_data.py](src/deviceon_mcp/tools/ota/codes_data.py) 由 `EErrorCode.java` 產生，Java 端新增錯誤碼時要重新產生：`python scripts/gen_ota_codes.py ../OTALib/Modules/Include/src/com/advantech/ota/inc/EErrorCode.java`。
- 下載前預檢查的結果（commit 4e81a202c，`DeployPreCheck_`）只存在 Worker 的記憶體裡，REST 讀不到。

### App 上架（`ota_publish`）是怎麼運作的

讓使用者只說一個 app 名稱，就由 AI Agent 找到安裝檔、做成 DeviceOn 套件並上架到應用商店。做法照 Portal「App 應用管理 › 資源庫 › 新增應用程式」精靈（`AddNewApp.vue`）：那個精靈其實是在瀏覽器裡組 zip，再呼叫兩支現成 API，所以**後端不用改**。已讀過後端原始碼（`RPackageController`、OTALib `PackageParser`、`PackageInfoUtil`、`PackageManagementRunnable`，2026-12），**還沒有在實機上驗證**。

流程：`search_app_source("notepad++")` → `get_app_source(winget_id)` → `list_publish_options` → AI 依 `DEVICEON_PUBLISH_LANGUAGE`（預設 `zh-TW`）寫描述與更新日誌、挑 1–3 個分類 → `request_publish_app` → 使用者看過摘要、腳本和警告後同意 → `confirm_action`。

- **資料源是 winget 套件庫，透過微軟 CDN，不走 GitHub**（raw.githubusercontent.com 在公司網路常被限流）：
  - 索引：`source2.msix` 裡的 `Public/index.db`（SQLite，約 10 MB），`packages` 表有 id、名稱、最新版和 hash。快取一天。
  - 版本清單：`cache/packages/<id>/<hash 前 8 碼>/versionData.mszyml`，是 Windows Compression API 的 MSZIP 格式（`CK` + raw deflate），用 zlib 解。
  - manifest：`cache/<rP>`，合併後的 YAML，含安裝檔 URL 與 SHA-256、安裝檔類型、靜默參數、ProductCode、發行者、描述、Tags、License、ReleaseNotes、Icons。
  - **全程有雜湊鏈**：index 的 hash = versionData 的 SHA-256 → versionData 的 `s256H` = manifest 的 SHA-256 → manifest 的 `InstallerSha256` = 安裝檔、`IconSha256` = icon。任何一層對不上就拒絕。
- **選哪個安裝檔**：指定架構（預設 x64）中可以靜默安裝的，machine scope 優先，類型依序 wix／msi → nullsoft → inno → burn → exe（exe 要 manifest 有靜默參數）。msix／appx／zip／portable 還不支援。
- **簽章**：MCP server 在 Windows 上時，用 `Get-AuthenticodeSignature` 檢查安裝檔，不是 `Valid` 就列在警告。
- **產生的腳本**（摘要裡附完整內容，給使用者確認）：
  - **每個腳本都是單一檔案，不依賴套件裡的其他檔案**。原因：解除安裝時伺服器**不會重新下載套件**（commit `48cd043cf`，2020：`UpgradeCtrlCore.UninstallPackage` 直接走 `RemovePackage`，送給 agent 的指令沒有下載網址），agent 只能用裝置上留著的東西，到那時套件資料夾已經清空了。第一版的 `uninstall.bat` 會去呼叫同資料夾的 `app.ps1`，實機上 PuTTY 解除安裝因此失敗（code 1）。
  - 做法是 bat 和 PowerShell 寫在同一個檔案：bat 開頭幾行用 PowerShell 讀取這個 bat 檔（`%~f0`）裡 `##PS-BEGIN##` 標記之後的程式碼來執行（cmd 在讀到標記前就 `exit /b` 離開了）；PowerShell 的 `exit N` 會變成 bat 的 exit code。
  - `install.bat`：依類型靜默安裝（msi 用 `msiexec /i … /qn /norestart`，nullsoft `/S`，inno `/VERYSILENT …`，burn `/quiet`；manifest 有自己的 `Silent`／`Custom` 參數就用它的），3010／1641（需重開機）與 manifest 的 `InstallerSuccessCodes` 視為成功。安裝前先記錄「程式和功能」的登錄機碼清單，裝完找出**這個 app 的那一筆**，把機碼路徑寫進 `%ProgramData%\DeviceOn\apps\<groupType>.arp`（在套件資料夾外，解除安裝時還在）；找不到或無法確定是哪一筆就 exit 2。找的順序：ProductCode（ARP 機碼名稱）→ 安裝後新增的機碼（顯示名稱相同的，或唯一一筆可見的）→ 之前記錄的機碼仍存在（重裝）→ 顯示名稱完全相同且只有一筆。
  - `uninstall.bat`：只移除記錄檔裡的那一筆。沒有記錄檔（舊版 deviceon-mcp 做的套件）才用 ProductCode、再用顯示名稱找，**符合的超過一筆就 exit 5，不猜**。MSI 用 `msiexec /x`，其他用 `QuietUninstallString` 或 `UninstallString` 加上靜默參數；然後等到**那一個**登錄機碼消失（NSIS 的解除安裝程式會複製自己到暫存目錄後立刻返回），不重新搜尋。沒安裝也回 0。
  - **顯示名稱一律完全比對，不用前綴**：比對前去掉大小寫、括號內容、版本號（含 Inno 預設的「version x.y」）、x64／64-bit 等字樣，所以「Git」不會比對到「GitHub Desktop」或「Git LFS version 3.4.0」。同名多筆時才用發行者（Publisher）挑。行為測試在 `tests/test_publish_scripts_ps.py`（Windows 上用 HKCU 的暫存機碼實際執行 PowerShell）。之前用前綴比對做的套件（例如 Git）要重新上架才會換成新腳本。
  - 32 位元 agent 也會用 64 位元 PowerShell（`Sysnative`），才看得到正確的登錄檔視圖。檔案存成 UTF-8（不加 BOM，BOM 會讓 `@echo off` 失效），PowerShell 部分用 UTF-8 讀取，非英文的顯示名稱也沒問題。
  - 結果檢查腳本（`ResultCheckScript`）沒有使用：agent 怎麼判讀它還沒確認過，所以把檢查放進 `install.bat` 的 exit code。
- **套件格式**（伺服器 `PackageParser.doXmlParse` 會檢查）：
  - zip 裡是 `<app id>/安裝檔與腳本` 和 `Deploy.xml`（`DeployFileName`、`RemoveFileName`、`RebootFlag`）。
  - **zip comment**（不是檔案）放 `PackageDescription` XML：`PackageType` 為 `<app id>(<tag>)`、Version、Tags、Platform（作業系統名稱）、Description（更新日誌）、`FeatureTags=removeFile`。
  - 檔名必須等於 `<PackageType>-v<Version>-<整個 zip 的 md5 小寫>.zip`，Tags 要排序，版本要 3–4 段數字（`26.06` 會補成 `26.06.0`，`1.2.3-beta` 會被拒絕，可用 `deviceon_version` 覆寫）。
  - app id 和 Portal 一樣取 app 名稱裡的英文字母和數字（`Notepad++` → `Notepad`）。`typeValid` **只檢查是否被其他帳號用掉**（`findPackageBelongToOtherOwnerCount`），自己帳號的 app 已存在時它仍回 true，所以另外用 `package/latest/storageinfo` 確認這個 app 還沒有套件；已存在就拒絕，並提示改用 `request_publish_version`。
- **icon**（目標是程式本身的圖示，不是安裝程式的）：winget manifest 的 Icons（驗 `IconSha256`）→ **Chocolatey 套件的 `IconUrl`**（社群整理的 app 圖示；只用標題跟 winget `PackageName` 相同、而且兩邊都有網址時 `ProjectUrl` 跟 `PackageUrl`／`PublisherUrl` 同網域的套件，避免把 Notepad2 當成 Notepad++）→ **官網**的大圖示（128 px 以上：`<link rel="apple-touch-icon"/"icon">`、`/favicon.ico`）→ **安裝檔裡的圖示**（MSI 的 `Icon` 表、exe 的 `RT_GROUP_ICON`）→ 以上都太小時取最大的 → 字母佔位圖。安裝檔排在後面，因為 exe 安裝檔帶的通常是安裝工具的圖示（Inno Setup 的箭頭加托盤、NSIS 的箱子），有些 MSI 存的也是安裝程式圖示（PuTTY）。不支援 SVG。一律轉成 PNG；小於 128 px 的用最近鄰整數倍放大。摘要會寫出來源和尺寸，以及本機的 `icon_path` 方便先看。
  - 實例：Sublime Text 4（Inno Setup exe）原本取到安裝程式的「向下箭頭」圖示、PuTTY 取到安裝程式的箱子圖示；現在 Sublime Text、PuTTY、WinRAR、Everything 都取自 Chocolatey（128–256 px 的程式圖示），Notepad++ 取自 winget manifest。
  - **已上架 app 換 icon**：`request_update_app_icon(app, winget_id | image_url)` → 確認 → `confirm_action`，送 `PATCH /packagecontrol/package/detail` 且表單**只有 icon**。這支 PATCH 是部分更新：`setPackageDetailByForm` 會把沒帶的欄位設成 null，但最後的 `PackageDetailBean.updatePackageDetail(…, skipNull=true)` 不寫入 null 欄位，所以標題、描述、截圖等都不會變（Portal 的「新增版本」也只送 `version` 和 `lastupdate`）。
- **預設值**：儲存庫取第一個非 master 的（master 會被伺服器拒絕）；作業系統取符合「Windows + 架構」的那一個（有多個就要指定 `os_tag`）；提供者用名稱比對 winget 的 Publisher，沒有就在送出應用程式資訊時一併建立（`comName`）；技術支援取第一筆；**`share` 預設 false（不公開）**。
- **上傳是非同步的**：`POST /packagecontrol/package` 只代表伺服器收下了，接著解析 zip、上傳到儲存庫、寫 DB。工具會輪詢 `byname/package/uploadstatus`，看到 `UPLOAD_END` 且 `SUCCESS` 才送 `POST /packagecontrol/package/detail`（標題、描述、分類、關鍵字、提供者、技術支援、icon）。解析失敗（例如 `PACKAGE_INVALID`）就停下，不建立應用程式資訊。
- **一律人工確認**：`DEVICEON_AUTO_CONFIRM=all` 也不會自動上架。按下確認時會再檢查 zip 的 md5 有沒有變，以及 app id 是不是剛好被別人用掉。
- 上架後可以接著 `list_installable_apps(did)` → `request_app_install(did, app=<app id>)` 找一台測試機試裝。
- **作業系統**：見下方「多作業系統與 Linux」。Android 等其他系統不支援。
- **需要外網**：MCP server 那台主機要能連 `cdn.winget.microsoft.com` 和廠商的下載網址；安裝檔快取在 `DEVICEON_PUBLISH_CACHE_DIR`（預設 `%LOCALAPPDATA%\deviceon-mcp`），同一個 SHA-256 不會重複下載。
- **授權**：摘要會列出 manifest 的 License；看起來是專有／免費軟體／試用版等不一定能再散佈的授權時，會加上警告。

#### 多作業系統與 Linux（第二期）

- **`targets`**（`request_publish_app`／`request_publish_version`）：一個目標打一個套件，有多個就跟 Portal 一樣包成 `<app id>-group-v<版本>-<md5>.zip` 一次上傳（`AddNewApp.vue` 的 `zipFiles`；伺服器的 `PackageGroupFileUnzip` 只取最上層的各 OS zip 逐一解析，上傳狀態用 group 檔名回報，全部完成才是 `UPLOAD_END`）。
  - `windows-x64`／`windows-x86`／`windows-arm64`：該架構的 Windows tag，安裝檔照舊取自 winget。
  - `linux-x64`／`linux-arm64`：**所有** Debian/Ubuntu 該架構的 tag（DeviceOn 的 tag 按發行版本切，實際伺服器的 `linux-x64` 有 8 個：ubuntu16.04～26.04、`jelinaos,x64`、`8720,risc,rom,ubuntu,x64`…），每個 tag 一個套件，裝置才收得到。
  - 也可以直接寫 tag 或標題（`ubuntu22.04,x64`、`CentOS 7 (x86_64)`），`list_publish_options` 會列出。
  - **架構以標題括號為準**：實際伺服器的 Windows x64 tag 是 `win,x64,x86`（標題 Windows (x64)），x86 是 `win,x86`；只看 tag 的字，x86 會同時對到兩個。
  - 預設：新增 app 是 `windows-<architecture>`；新增版本沿用 app 目前的平台。
- **Linux（`linux_source`）**，腳本是 POSIX `sh`、LF 換行、在 zip 裡標成可執行（0755），由 agent 以 root 執行（尚未在實機驗證 agent 怎麼呼叫 .sh）：
  - `{"method": "apt", "package": "putty"[, "apt_version": "0.81-1"]}`：套件裡沒有檔案，裝置用自己的 apt 套件庫安裝（需要裝置能連到套件庫；不指定 `apt_version` 就是套件庫當時的版本）。
  - `{"method": "deb", "url": ... , "sha256": ...}`：官方 .deb 放進套件，`apt-get install ./x.deb` 自動補相依套件（舊版 apt 改用 `dpkg -i` + `apt-get -f install`）。`url`／`sha256` 可以依架構給 `{"x64": ..., "arm64": ...}`。工具會讀 .deb 的 control 檔取得 dpkg 套件名稱，並檢查 .deb 的架構跟目標相符（`control.tar.zst` 讀不了時要給 `package`）。沒給 `sha256` 也能做，但摘要會標「NOT VERIFIED」並警告。
  - `{"method": "tar", "url": ..., "sha256": ..., "bin": "dir/program"}`：解壓到 `/opt/deviceon-apps/<app id>`，可選擇把一個程式連結到 `/usr/local/bin`。可用在任何 Linux（包括 CentOS、Yocto）；apt 和 deb 只能用在 Debian/Ubuntu 的目標。
  - `install.sh` 裝完確認（`dpkg-query` 狀態是 `install ok installed`，或目錄有內容），沒有就 exit 2；`uninstall.sh` 只靠 dpkg 套件名稱或安裝目錄，**不依賴套件裡的其他檔案**（解除安裝時 agent 只剩這個腳本），移除後還在就 exit 4；沒安裝也回 0。apt/dpkg 最多等 10 分鐘的 dpkg 鎖（unattended-upgrades）。
  - **只有 Linux 的 app**：不給 `winget_id`，改給 `version`、`company`、`homepage`（提供者連結和找 icon 用）。
- 用 deb／tar 加上 `linux-x64` 時，同一個檔案會在每個 Ubuntu tag 的套件裡各放一份，group 包會變大；檔案大時建議只選需要的 tag。

#### 新增版本與刪除（第二期）

- **新增版本**：`request_publish_version(app, winget_id[, version])` → 確認 → `confirm_action`。做法照 Portal「新增版本」（`AddNewVersion.vue`）：
  - 用同一個 app id 組新版本的套件（安裝檔下載、雜湊、簽章、腳本都跟新增 app 相同），上傳完成後送 `PATCH /packagecontrol/package/detail`，表單只有 `version` 和 `lastupdate`，標題、描述、icon 等不變。
  - 作業系統預設沿用 app 目前的平台（依名稱比對，跟 Portal 的預選相同），有多個時要指定 `os_tag`。
  - **版本已存在、或不比目前最新版新就拒絕**：裝置只會把更高的版本當成更新。要重做同一個版本，先刪掉那個版本。
  - 上架後，已安裝這個 app 的裝置就會看到更新（`list_ota_candidates`／`check_ota_readiness` → `request_ota_install`）。
- **版本清單**：`list_app_versions(app)`，讀 `GET /packagecontrol/bytype/package?type=`（Portal 的「版本歷史」），列出版本、平台和套件檔名。
- **刪除**：`request_delete_app(app[, version])` → 確認 → `confirm_action`。
  - 不給版本：`DELETE /packagecontrol/bytype/package?groupType=`（Portal 刪除 app），刪掉這個帳號在該儲存庫的所有版本。給版本：`DELETE /packagecontrol/cluster/package?names=`（Portal 刪除版本歷史）。
  - 刪除由 Worker 非同步處理，工具輪詢 `bytype/package/deletestatus` 或 `cluster/package/deletestatus` 直到 `DELETE_END`。
  - **刪完再查一次版本清單**：by-type 的刪除狀態在「這個帳號沒有任何套件」時也會回 `DELETE_END` + `SUCCESS`（例如 app 屬於別的帳號、根本沒刪到），所以只看狀態會誤判成功。
  - 警告會列出用到這個 app 的 OTA 排程數（`/schedulecontrol/schedule/cnt`，跟 Portal 一樣）、刪的是不是最新版或唯一的版本。已經裝在裝置上的不受影響，要移除請用 `request_app_uninstall`。
  - 應用程式資訊（package_detail）不會跟著刪除，之後用同一個 app id 重新上架時會沿用並更新。
  - 一律人工確認。

#### 上架後自動試裝（第二期）

上架或上架新版本之後，先在一台測試機上試裝，確認安裝和解除安裝都正常，**而且測試機會回到試裝前的狀態**，再推給其他裝置。要同時開 `ota_publish` 和 `ota_control` 才有這兩個工具（試裝會在裝置上安裝軟體）。

流程：`list_trial_devices(app)` → Agent 列出可用的裝置，**請使用者選一台當測試機，並告知試裝完會乾淨地解除安裝** → `request_trial_install(app, did)` → 使用者同意 → `confirm_action`。

- **可當測試機的裝置**：伺服器會提供這個版本的在線裝置（`caninstall`：作業系統／agent tag 相符、還沒裝這個版本），**再排除已經裝了這個 app 任何版本的裝置**，因為試裝最後會解除安裝，會把它原本的那份也移除。被排除的會列在 `not_suitable` 並說明原因。
- **送出前的檢查**：裝置在線、沒有這個 app、伺服器確實會提供給它、這個版本有解除安裝步驟（`FeatureTags` 有 removeFile／removeScript，否則無法清理）、`check_ota_readiness` 不是 `blocked`（`warn` 會列在警告）。
- **`confirm_action` 依序執行**（全部在 `DEVICEON_TRIAL_TIMEOUT_SEC`，預設 600 秒內完成，配合 11 分鐘的 MCP 工具 timeout）：
  1. 安裝（跟 `request_app_install` 相同的請求）並等結果。套件的 `install.bat` 裝完會確認「程式和功能」裡真的有，沒有就讓安裝失敗。
  2. 確認 DeviceOn 的已安裝清單有這個版本。
  3. 解除安裝（跟 `request_app_uninstall` 相同的請求）並等結果。`uninstall.bat` 會等到「程式和功能」裡的項目消失，否則失敗。
  4. 確認 DeviceOn 的已安裝清單沒有它了。
- **等待解除安裝結果時只看解除安裝開始之後的工作**（`wait_for_ota_completion` 新增 `since_ms`）；否則同一個套件名稱的安裝成功紀錄會被誤當成解除安裝的結果。
- **結果**：`passed`、`install_failed`、`uninstall_failed`、`install_not_started`、`install_timeout`、`uninstall_timeout`……，以及 `device_clean`（true／false／null = 不確定），和下一步怎麼做。
  - 安裝失敗但 DeviceOn 仍列出這個 app（裝了一半）時，**也會解除安裝**，盡量讓測試機回到原狀。
  - 解除安裝失敗時，會提醒到裝置上確認：DeviceOn 曾在解除安裝失敗時照樣把 app 從已安裝清單移除。
  - 逾時會說明哪個步驟還在跑，以及怎麼接著等、怎麼手動清理。
- 一律人工確認，`DEVICEON_AUTO_CONFIRM=all` 也一樣。

### 弱點掃描（`security`）是怎麼運作的

唯讀 toolset，只有一個工具 `scan_app_vulnerabilities`。**CVE 比對由工具做，結果是確定的**；模型只負責解讀結果、排優先順序、規劃修補流程（例如 `request_publish_version` 上架修補版 → `request_ota_install` 更新裝置），不負責判斷某個版本有沒有漏洞。

1. **App Store 的 app 與版本**：`GET /packagecontrol/package/app/brick?kind=APP`（Portal 應用商店頁，分頁），每個 app 再用 `package/latest/storageinfo` + `stg/{stgId}/version` 取版本。
2. **裝置上的版本**：逐頁 `GET /v1/devicegroups/devices`，每台（同時最多 8 台）讀 `packagecontrol/device/packages/install`；`pkgType` 是 `<groupType>(<tag>)`，`pkgVersion` 是已安裝版本。DeviceOn agent 不列入。預設最多 500 台（`max_devices`），可用 `device_filter` 只看部分裝置。
3. **app → CPE**：App Store 沒有記錄 app 是從哪個 winget 套件上架的，所以用 app 的標題（其次 app id）比對對照表裡的名稱，對到 winget id，再對到 NVD 的 CPE `vendor:product`（[`tools/security/cpe_map.py`](src/deviceon_mcp/tools/security/cpe_map.py)，內建 36 個常見 app，2026-12 逐一用 NVD 驗證過都查得到 CVE）。比對是確定的：名稱正規化（小寫、`+` 變 `plus`、只留英數）後完全相同才算，所以 Windows「Notepad」不會被當成 Notepad++。**對不到的 app 列在 `unmapped_apps`，不檢查、也不猜。** 擴充方式：
   - 工具參數 `app_map`：`{"ContosoEditor": "cpe:2.3:a:contoso:editor"}` 或 `{"My7z": "7zip.7zip"}`（winget id 要在對照表裡）。
   - 環境變數 `DEVICEON_CPE_MAP` 指向 JSON 檔：`[{"winget_id": "Contoso.Editor", "cpe": "contoso:editor", "names": ["Contoso Editor"]}]`，或簡寫 `{"Contoso.Editor": "contoso:editor"}`（簡寫沒有 names，只能給 `app_map` 用）。檔案裡的項目優先於內建的。
4. **NVD CVE API 2.0**：每個產品查一次 `?virtualMatchString=cpe:2.3:a:<vendor>:<product>`（每頁 2000 筆，自動翻頁），拿到該產品所有 CVE，再**在本地**依 `cpeMatch` 的 `versionStartIncluding`／`versionStartExcluding`／`versionEndIncluding`／`versionEndExcluding` 或確切版本比對每個版本。同一份清單可以比對所有版本，所以快取很有效。版本比較只看數字、缺的部分補 0（`24.08` = `24.8.0`，DeviceOn 會把版本補成 3 段）。已撤銷（Rejected）的 CVE 排除。
   - **修補版本 `fixed_in`** = 命中的範圍的 `versionEndExcluding`；NVD 沒給（只有 `versionEndIncluding`、只列確切版本、沒有上限）就是 `null`。每個版本另外給 `upgrade_to_at_least`（修掉列出的所有 CVE 的最低版本）、`fix_known_for_all`、`latest_store_version_fixes_all`（App Store 最新版是否已經修好）。
   - **CVSS**：優先用 v3.1，其次 v4.0、v3.0、v2；同一版優先用 NVD 自己（`Primary`）的分數。
   - **嚴重度 `severity`**：NVD 的 `baseSeverity`（CRITICAL／HIGH／MEDIUM／LOW）；NVD 沒給時依分數換算（≥9 CRITICAL、≥7 HIGH、≥4 MEDIUM、>0 LOW）。每個版本與 app 另有 `max_severity`、`severity_counts`，summary 有 `cves_by_severity`（不重複的 CVE 數）。
5. **CISA KEV**：下載 `known_exploited_vulnerabilities.json`，每個 CVE 標 `in_kev`，在 KEV 的附 `date_added`、`due_date`、是否用於勒索軟體。KEV 下載失敗時 `in_kev` 是 `null`，掃描照樣完成。
6. **排序與輸出**：有漏洞的 app 在前，KEV 數多、CVSS 高的優先；每個版本的 CVE 也是 KEV 優先、再依 CVSS。`max_cves`（預設 20）只限制列出的筆數，`cve_count` 等計數永遠是完整的；`min_cvss` 可以隱藏低分 CVE（KEV 的一律顯示）。

**快取與速率限制**：NVD 與 KEV 的結果都以 JSON 存在 `<DEVICEON_PUBLISH_CACHE_DIR>/security/`，24 小時內直接用（`refresh=true` 強制重抓）。NVD 沒有 API key 時每 30 秒只能 5 次、有 key 時 50 次，server 內建滑動視窗限制，碰到 403／429／5xx 會等 6、12、18 秒重試 3 次，再失敗就把該 app 標成 `status: error`，其他 app 照常。第一次掃很多 app 又沒有 key 會比較慢（例如 20 個產品約 2 分鐘；Chrome 這種 CVE 很多的產品要翻 4 頁）。申請 key：<https://nvd.nist.gov/developers/request-an-api-key>，設成環境變數 `NVD_API_KEY`。

**已知限制**：
- 比對忽略 CPE 設定裡的「running on」平台條件（例如「7-Zip 在 Windows 上」），只看該產品的版本範圍，所以可能稍微偏多、不會漏。
- 結果只會和 NVD 的資料一樣準：有些 CVE 在 NVD 只列確切版本（例如 CVE-2025-11001 只列 7-Zip 24.09），沒列到的版本就不會命中；NVD 尚未分析（`Awaiting Analysis`）的新 CVE 通常還沒有 CPE 設定，也不會出現。
- 版本字串裡的字母會被忽略（`1.2.3b` 當成 `1.2.3`）；沒有數字的版本無法比對，會附 `note`。
- 只看得到 DeviceOn 安裝或追蹤的軟體（Portal「已安裝」），不是 Windows 裡的所有程式。

### 告警規則（Rule Engine）是怎麼運作的

已讀過後端原始碼（`RuleEngineMgmt`、`RuleEngineBean`）與 Portal 規則編輯頁的前端，並在測試伺服器上讀過現有規則（2026-11-25）。

- 一條規則只看**一個感測器**，由 agent 的 `RuleEngine` plugin 評估；觸發後變成 DeviceOn 事件，再依 Portal 的通知設定（e-mail 等）送出。裝置沒有 `RuleEngine` plugin 時工具會拒絕。
- 規則 JSON 和 Portal 編輯頁產生的完全相同：`type` 1＝高於 `max`、2＝低於 `min`、3＝兩者其一（沒用到的那一邊是 `""`）；`lastingTimeS`＝持續多久才告警（10–3600 秒）；`intervalTimeS`＝重複通知的間隔（60–3600 秒）；`enable` 是字串 `"true"`／`"false"`。
- **只用 `POST`（以裝置為範圍）**：同一台裝置同一個感測器只保留最新的一條，所以「修改」就是再 POST 一條新的，會取代舊的。**不用 `PUT`**：它改的是共用的規則，所有套用這條規則的裝置都會一起變。`DELETE` 一律帶 `agentId`，只移除這台。
- **後端已知行為**：POST 之後的清理 SQL（`sqlPurifyRuleEngineDevice`）沒有限定 agent，被取代的舊規則會從**所有**裝置上移除，不只這台。如果舊規則曾用 Portal 的「套用到裝置／群組」分享給其他裝置，那些裝置也會失去它。`request_set_alert_rule` 在取代既有規則時會加上這個警示。
- 停用告警：`request_set_alert_rule(enabled=false)`，規則保留但不觸發。在 Portal 設定的自動動作（`action`，例如觸發時寫某個感測器）會沿用，不會被這個工具清掉。
- 目前值已經超過門檻時會警示「設定後 lasting 秒內就會告警」；設定完全相同時回傳 `unchanged`，不發 token。
- 只支援數值感測器（`v`）。開關類（`bv`，例如 GPIO）的規則可以列出，但不能用這個工具建立。
- **磁碟空間告警**：`sensor` 用 `get_current_metrics` 回傳的 `free_sensor`，例如 `HDDMonitor:/DiskInfo/Disk C:/Free Disk Space` 搭配 `below=5120`（單位 MB，`unit` 預設為 `MB`）。Linux 的磁碟區名稱是跳脫過的（`Disk @2Fdev@2Fnvme0n1p1`），sensorId 要照原樣用。
  - 已實機驗證（2026-11-25，DESKTOP-MT3CC6E，C: 剩 4777 MB）：建立 `< 5120 MB for 10 s` 的規則約 11 秒後，agent 送出事件 `THRESHOLD_CHECK_ERROR`（Error、`Threshold Category`），訊息就是規則的 `message`，`extMsg` 帶 `{"min":"5120","v":"4777","status":"oor"}`。刪除規則時會再送一筆 `THRESHOLD_CHECK_INFO`「… normal」（`status: remove`）。
- **確認告警有沒有觸發**：`list_device_events(category='threshold')`。`details.threshold` 會列出 sensor、當時的值、門檻和狀態（`out_of_range`＝超出門檻、`back_to_normal`、`rule_removed`）。
- **事件 API 的行為**（`EventMgmt.getDeviceEvents`，2026-11-25 實測）：
  - `beginTs` 和 `endTs` 都是必填，格式為 UTC 的 `yyyy-MM-dd HH:mm:ss.SSS`，少一個就回 400。
  - `severity` 只能完全比對（`ERROR`／`WARNING`／`INFORMATION`），所以 `level='warning'` 會依每個等級各查一次再合併。
  - `category` 用 `CategoryType` 的 label（例如 `THRESHOLD`、`DEVICE`、`POWER`）；`contains` 會先跳脫成一般文字，再對 `message` 做不分大小寫的比對。
  - 沒有附加資料的事件，`extMsg` 是字串 `"none"`。
- **感測器是否存在的判斷**：`latestdata?sensorId=` 遇到不存在的 sensor 不會回空陣列，而是把整個 plugin 的資料當成 `itemList[0]` 回傳（2026-11-25 實測）。所以只有 `sensorId` 和查詢的路徑相同的項目才算找到，打錯路徑會被拒絕。

### 遠端執行是怎麼做的

已在實機（Windows 10 agent，2026-11）驗證。DeviceOn 有兩個能在裝置上執行東西的管道，各有限制，所以依「要用誰的身分執行」選擇：

| `run_as` | 管道 | 身分 | 輸出怎麼回來 | 速度 |
|---|---|---|---|---|
| `system`（預設） | 遠端終端機 websocket `wss://<host>/terminal/<basic>/<agentId>/<uuid>`（**沒有 `/rmm`**，網址取自 Portal 的 `WebShell.js`） | `NT AUTHORITY\SYSTEM`，session 0 | 直接回傳 | 約 1 秒 |
| `user` | ① 終端機把腳本寫到 `C:\ProgramData\DeviceOnMCP\<id>.ps1` ② `POST /v1/processes`（Launch Remote Process）用 `-File` 執行 ③ 腳本把輸出寫進 Application 事件記錄（`WScript.Shell.LogEvent`，來源 WSH，帶 `<id>`）④ 終端機讀回事件並刪除腳本 | 登入的使用者，session 1 | 經事件記錄 | 約 3 秒 |

- **為什麼需要 `user`**：`Process.Responding` 只看得到同一個桌面的視窗。實測同一個卡死的 `hang_app.exe`，SYSTEM 看到的是 `Responding=True`（誤判），使用者 session 看到的是 `False`。
- **實測到的限制**：
  - Launch Remote Process 的 `arg` 超過約 260 字元會失敗，Portal 只回 `{"result": false}`，不說原因；它也不會回傳輸出。所以只用它啟動已寫好的 `.ps1`。
  - 終端機的單一 websocket 訊息超過約 8 KB，伺服器會以 1009 斷線，所以命令列上限 7500 字元、腳本上限 2500 字元。
  - 終端機轉送的是 cmd.exe 的輸出（OEM 字碼頁），中文會變成 `?`。PowerShell 的輸出一律先轉成 UTF-8 再用 base64 傳回。
  - PowerShell 第一次載入模組時會在 stderr 印出 CLIXML 進度訊息，已用 `$ProgressPreference='SilentlyContinue'` 關掉，解析時也會濾掉。
- **DeviceOn 的 Device Log（`/v1/devlog/requests`）在測試伺服器上不能用**：agent 每次都回 `500:Copyfile fail : Syntax or usage error (&d)`，應該是 Portal 的 Device Log 遠端儲存設定有問題，需要管理者檢查。所以 `fetch_device_log` 預設改用終端機查詢，`source=devlog` 保留為備用（檔案格式尚未驗證）。
- 使用者 session 的執行結果會留在裝置的 Application 事件記錄裡（來源 WSH），本機使用者看得到。

### Linux 裝置的遠端終端機（需要 OS 登入）

已在實機（nvthorair075a1，Ubuntu 24.04，2026-12）驗證。Linux agent 的終端機在 PTY 上跑的是 `/bin/login`，開 session 就是 `<host> login:`，跟 Windows 直接給 SYSTEM 的 `cmd.exe` 不同。之前把指令放在第一個請求裡送出，在 Linux 上會被當成帳號，所以 `request_run_command`（`shell=sh`）和讀 `/etc/OEMInfo.ini` 在實機上從來沒有成功過。

- **協定**（照 Portal 的 `WebShell.js`／ShellInABox）：先送 `{"reqId":1,"cmdstr":""}` 開 session，之後每次輸入都送 hex 編碼的 UTF-8（`ls
` → `6C730D`），每則最多 2000 bytes。登入後等到 shell 提示字元（`$`／`#`），再送 `printf <begin>; 指令 ; printf <end>`，輸出取兩個標記之間的內容。標記用 `printf '%s%s
'` 把兩半接起來，所以回顯的指令行（會依終端機寬度換行）不會被誤判成結束。
- **帳密從哪裡來**（`os_login.py`），依序：
  1. MCP server 記憶體裡這台裝置 30 分鐘內登入成功過的帳密；
  2. **MCP elicitation 表單**：由客戶端直接問用戶，帳密只送到 MCP server，不會進到 AI 的對話；
  3. 客戶端不支援表單時：工具回錯誤（OTA 工具則回 `os_image.needs_os_login` 和 `next_step`），請 AI 在對話裡問用戶，再用 `os_user`／`os_password` 參數重新呼叫（`request_run_command`、`get_ota_status`、`wait_for_ota_completion`、`request_ota_install` 都有這兩個參數）。這個做法會讓密碼出現在對話裡。
- 帳密只存在記憶體，不寫檔、不寫 log，也不會放進確認 token 的參數（`actions.py` 會把參數寫進 audit log）。裝置拒絕登入時會清掉快取並再問一次，最多問兩次。映像檔 OTA 之後密碼可能被重設，這時就會再問一次。
- 終端機一開就是 shell（不用登入）的 agent 也支援，這時不會問帳密。
- `request_run_command` 在客戶端不支援表單、又沒有快取時，會先開一個 session 看要不要登入（不輸入任何東西），需要的話在發確認 token 之前就回錯誤，免得用戶確認之後才發現少了帳密。
- **注意**：MCP 規格建議伺服器不要用 form elicitation 收敏感資訊。這裡是刻意的選擇，因為另一個做法（3）會讓密碼進到對話裡。如果之後 Linux agent 改成直接開 shell，就完全不需要帳密。

## 程式結構

```
src/deviceon_mcp/
├── server.py           # 入口：建立 FastMCP、依 DEVICEON_TOOLSETS 註冊工具、stdio / HTTP
├── config.py           # 環境變數設定、保護清單
├── client.py           # DeviceOn REST client（Basic / Bearer）
├── senml.py            # 解析 DeviceOn 的 {"bn", "e": [{"n","v"}]} 資料格式
├── analysis.py         # 週期偵測、相關係數（純 Python）
├── confirm_store.py    # 一次性確認 token
├── actions.py          # 共用的兩段式動作：issue_action / confirm_action
├── terminal.py         # DeviceOn 遠端終端機 websocket client（Windows cmd.exe、Linux login + hex 按鍵）
├── os_login.py         # Linux 終端機的 OS 帳密：記憶體快取、elicitation 表單、對話裡詢問
├── remote_exec.py      # 遠端執行（SYSTEM / 使用者 session）、腳本審查
├── deps.py             # 共用依賴（client、terminal、clock、sleep，方便測試注入）
└── tools/
    ├── __init__.py     # TOOLSETS 註冊表（有需要確認的動作時自動加上 confirm_action）
    ├── common/         # list_devices、confirm_action
    ├── diagnose/       # metrics.py、processes.py、network.py、windows.py、autostart.py
    ├── control/        # capabilities、power、wake（WOL 代理）、autostart（停用排程／服務）、screenshot、data、kvm、protect
    ├── logs/           # eventlog.py（Windows 事件記錄）、events.py（DeviceOn 事件）、shutdown.py（關機原因分析）
    ├── rules/          # engine.py（門檻告警規則：列出、設定、刪除）
    ├── ota/            # status.py（候選裝置、狀態、歷史）、checks.py（環境檢測、失敗診斷）、install.py（ota_control：單台更新）、apps.py（已安裝／可安裝 app、新 app 安裝、解除安裝）、codes.py（錯誤碼分類、事件解析）、codes_data.py（產生的錯誤碼表）
    ├── security/       # 弱點掃描：cpe_map.py（winget id → CPE 對照表與 app 比對）、nvd.py（NVD／KEV 下載、24 小時快取、速率限制、版本比對）、scan.py（scan_app_vulnerabilities）
    ├── publish/        # ota_publish：winget.py（索引、MSZIP、雜湊鏈）、scripts.py（單檔、自帶 PowerShell 的安裝／解除安裝腳本）、package.py（套件 zip 格式）、icon.py（winget／MSI／exe／官網圖示）、publish.py（上架、新版本、刪除、換 icon）、trial.py（測試機試裝與清理）、targets.py（OS tag 解析）、linux.py（Linux 腳本、.deb 解析）
    └── remote/         # command.py
simulator/
├── windows/            # cpu_hog.exe（C#，build.bat 以內建 .NET Framework 4 編譯）
├── windows-task/       # mem_leak.exe + install.ps1 / uninstall.ps1（工作排程器觸發的記憶體暴增）
├── windows-hang/       # hang_app.exe（WinForms 視窗死結 →「沒有回應」，CPU≈0%、記憶體平穩）
├── windows-shutdown/   # pressure_leak.exe + mem_guard.exe（記憶體壓力累積 → 保護性關機，開機後再犯）
├── windows-screensaver/ # hmi_panel.exe + install.ps1（閒置後螢幕保護／鎖定蓋住 HMI，只能用 run_command 修）
└── stress_sim.py       # Linux 用的 Python 版
scripts/
└── probe_process_fields.py  # 直接看 agent 回報的原始 process 欄位（例如 IsActive）
tests/                  # 包含模擬的 DeviceOn 後端（fake_deviceon.py）
```

**新增領域**（例如 `ota`）：建立 `tools/<name>/__init__.py` 並提供 `register(mcp, deps)`，加入 `tools/__init__.py` 的 `TOOLSETS`，部署時在 `DEVICEON_TOOLSETS` 加上名稱（例如 `common,ota`）。

## 安裝（只需做一次）

前置條件：Python 3.10 以上、可連到 DeviceOn Portal、一個 DeviceOn 服務帳號，以及已安裝 `ProcessMonitor` plugin 的目標裝置。

```powershell
cd E:\workspace\DeviceOn\Backend\mcp-server
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"      # Linux/macOS: .venv/bin/pip
.venv\Scripts\python -m pytest             # 預期全部通過，不需要連到 DeviceOn
```

安裝後會產生執行檔 `.venv\Scripts\deviceon-mcp.exe`（Linux/macOS 為 `.venv/bin/deviceon-mcp`）。因為是 editable 安裝，之後修改 `.py` 檔不需要重新安裝（見[修改 MCP Server 的流程](#修改-mcp-server-的流程)）。

**Server 只從環境變數讀取設定，不會讀取 `.env` 檔。** 可用的變數和說明見 [.env.example](.env.example)，它只是一份參考清單。必填的有 `DEVICEON_BASE_URL`（要包含 `/rmm`），以及 `DEVICEON_TOKEN` 或 `DEVICEON_USERNAME` + `DEVICEON_PASSWORD` 其中一組。

> stdio 模式下 stdout 專門用來傳 MCP 協定，所有 log（包括 kill 稽核記錄）都輸出到 stderr。

## 部署到 Claude Code

### 1. 註冊 MCP Server

標準做法：MCP 設定放在 repo 根目錄的 `.mcp.json`（進版控、團隊共用），帳號密碼放在每位成員自己的 Windows 使用者環境變數（不進版控）。

```
Windows 使用者環境變數 ──(Claude Code 啟動時展開 ${VAR})──▶ .mcp.json 的 env ──▶ python -m deviceon_mcp 子程序
```

**步驟 1：設定使用者環境變數（每位成員做一次）**

```powershell
setx DEVICEON_BASE_URL "https://deviceon.wise-paas.com/rmm"
setx DEVICEON_USERNAME "root@advantech.com.tw"
setx DEVICEON_PASSWORD "2022AdvP@ssw0rd"
# 選用：venv 不在預設路徑 E:/workspace/DeviceOn/Backend/mcp-server 時才需要
setx DEVICEON_MCP_PYTHON "E:/workspace/DeviceOn/Backend/mcp-server/.venv/Scripts/python.exe"
```

```powershell
setx DEVICEON_BASE_URL "http://172.22.12.91:8080/rmm"
setx DEVICEON_USERNAME "ota@advantech.com.tw"
setx DEVICEON_PASSWORD "1qaz@WSX"
# 選用：venv 不在預設路徑 E:/workspace/DeviceOn/Backend/mcp-server 時才需要
setx DEVICEON_MCP_PYTHON "E:/workspace/DeviceOn/Backend/mcp-server/.venv/Scripts/python.exe"
```
**步驟 2：完全關閉並重新開啟 VS Code**（或終端機）。`setx` 只對之後新啟動的程式生效，Claude Code 是在啟動時展開 `${VAR}` 的。開一個新的 PowerShell 確認：

```powershell
echo $env:DEVICEON_BASE_URL     # 應顯示剛才設定的網址
```

**步驟 3：`.mcp.json`**（repo 根目錄已附上，內容如下）

```json
{
  "mcpServers": {
    "deviceon": {
      "type": "stdio",
      "command": "${DEVICEON_MCP_PYTHON:-E:/workspace/DeviceOn/Backend/mcp-server/.venv/Scripts/python.exe}",
      "args": ["-m", "deviceon_mcp"],
      "env": {
        "DEVICEON_BASE_URL": "${DEVICEON_BASE_URL}",
        "DEVICEON_USERNAME": "${DEVICEON_USERNAME}",
        "DEVICEON_PASSWORD": "${DEVICEON_PASSWORD}",
        "DEVICEON_TOOLSETS": "common,diagnose,control,logs"
      }
    }
  }
}
```

**步驟 4：在 repo 根目錄啟動 Claude Code**，第一次會跳出視窗詢問是否信任這個專案的 MCP server，選擇同意。

注意事項：
- `.mcp.json` 裡不放任何帳號資訊，可以放心 commit。`DEVICEON_TOOLSETS` 這類非機密的設定直接寫在檔案裡。
- `setx` 會把值以明文存在目前 Windows 使用者的登錄檔（`HKCU\Environment`），同一位使用者執行的程式都讀得到。建議使用權限受限的專用服務帳號。
- DeviceOn 使用自簽憑證時，在 `.mcp.json` 的 `env` 加上 `"DEVICEON_VERIFY_TLS": "false"`。

### 2. 設定工具權限與 timeout（安全關鍵，不要省略）

合併到 repo 根目錄的 `.claude/settings.json`：

```json
{
  "permissions": {
    "allow": [
      "mcp__deviceon__list_devices",
      "mcp__deviceon__analyze_metric_periodicity",
      "mcp__deviceon__get_current_metrics",
      "mcp__deviceon__capture_top_processes",
      "mcp__deviceon__measure_network_throughput",
      "mcp__deviceon__find_unresponsive_windows",
      "mcp__deviceon__get_device_capabilities",
      "mcp__deviceon__request_kill_process",
      "mcp__deviceon__take_screenshot",
      "mcp__deviceon__fetch_device_log",
      "mcp__deviceon__list_device_events",
      "mcp__deviceon__request_power_action",
      "mcp__deviceon__request_ota_install",
      "mcp__deviceon__request_app_install",
      "mcp__deviceon__list_installable_apps",
      "mcp__deviceon__list_installed_apps",
      "mcp__deviceon__list_os_image_packages",
      "mcp__deviceon__request_app_uninstall",
      "mcp__deviceon__request_set_data",
      "mcp__deviceon__request_kvm_session",
      "mcp__deviceon__request_protection_action",
      "mcp__deviceon__request_recovery_action",
      "mcp__deviceon__request_run_command",
      "mcp__deviceon__find_process_autostart",
      "mcp__deviceon__find_wol_relay_candidates",
      "mcp__deviceon__wait_for_device_online",
      "mcp__deviceon__analyze_last_shutdown",
      "mcp__deviceon__request_configure_wol",
      "mcp__deviceon__request_disable_autostart",
      "mcp__deviceon__list_alert_rules",
      "mcp__deviceon__request_set_alert_rule",
      "mcp__deviceon__request_delete_alert_rule",
      "mcp__deviceon__list_ota_candidates",
      "mcp__deviceon__list_installable_devices",
      "mcp__deviceon__get_ota_status",
      "mcp__deviceon__wait_for_ota_completion",
      "mcp__deviceon__get_ota_batch_result",
      "mcp__deviceon__check_ota_readiness",
      "mcp__deviceon__diagnose_ota_failure",
      "mcp__deviceon__search_app_source",
      "mcp__deviceon__get_app_source",
      "mcp__deviceon__list_publish_options",
      "mcp__deviceon__request_publish_app",
      "mcp__deviceon__request_update_app_icon",
      "mcp__deviceon__request_publish_version",
      "mcp__deviceon__list_app_versions",
      "mcp__deviceon__request_delete_app",
      "mcp__deviceon__list_trial_devices",
      "mcp__deviceon__request_trial_install",
      "mcp__deviceon__scan_app_vulnerabilities"
    ],
    "ask": [
      "mcp__deviceon__confirm_action"
    ]
  },
  "env": {
    "MCP_TOOL_TIMEOUT": "660000"
  }
}
```

- 讀取類工具自動放行，Demo 時不會一直跳出確認視窗。
- `confirm_action` 一律詢問：就算 Agent 誤以為使用者已經同意，Claude Code 也會再跳出確認視窗。加上 server 端的 token 機制，總共有兩道關卡。
- `request_*` 可以放行，因為它們只回傳摘要和 token，不會改變裝置。
- 要開啟 control／logs／rules／ota／ota_control／remote，在 `.mcp.json` 的 env 設 `"DEVICEON_TOOLSETS": "common,diagnose,control,logs,rules,ota"`（要從 MCP 安裝 OTA 再加上 `ota_control`）；`remote` 另外要加 `"DEVICEON_ALLOW_REMOTE_COMMAND": "true"`。
- 要讓 AI 上架 app 到應用商店，再加上 `ota_publish`（需要外網，見 [App 上架](#app-上架ota_publish是怎麼運作的)）。可選的 env：`DEVICEON_PUBLISH_LANGUAGE`（描述與更新日誌的語言，預設 `zh-TW`）、`DEVICEON_PUBLISH_CACHE_DIR`、`DEVICEON_UPLOAD_TIMEOUT_SEC`（預設 600）、`DEVICEON_PUBLISH_MAX_DOWNLOAD_MB`（預設 2048）、`DEVICEON_TRIAL_TIMEOUT_SEC`（試裝的總時間上限，預設 600）。試裝的兩個工具要再加上 `ota_control` 才會出現。
- 要掃 app 的已知漏洞（CVE），加上 `security`（唯讀，需要外網連到 `services.nvd.nist.gov` 與 `www.cisa.gov`，見[弱點掃描](#弱點掃描security是怎麼運作的)）。可選的 env：`NVD_API_KEY`（建議設定，速率從每 30 秒 5 次提高到 50 次）、`DEVICEON_CPE_MAP`（額外的 winget id → CPE 對照表 JSON 檔）。
- `MCP_TOOL_TIMEOUT`（毫秒）：`capture_top_processes` 最長會執行 600 秒，設為 11 分鐘可以避免工具執行到一半被中斷。 `request_publish_app`（下載安裝檔）和上架的 `confirm_action`（上傳加上伺服器處理）也受 `DEVICEON_UPLOAD_TIMEOUT_SEC` 限制；上架很大的 app 時，兩個值要一起調高。

### （選用）YOLO 模式：跳過確認

讓 LLM 反覆調整、試跑指令時，不用每次都經過「`request_*` → 詢問使用者 → `confirm_action`」。設計與限制見[安全設計](#安全設計)的 YOLO 模式說明。

**開啟後的差別**

| | 一般模式 | YOLO 模式（列在 `DEVICEON_AUTO_CONFIRM` 的動作） |
|---|---|---|
| `request_*` | 只檢查，回傳摘要和 `confirm_token` | 檢查後**直接執行**，回傳結果與 `auto_confirmed: true` |
| Agent 是否先問使用者 | 要 | 不用，但執行後要說明做了什麼 |
| `confirm_action` | 每次都要 | 不需要；只有被判定為風險的請求（回傳 `auto_confirm_skipped`）才會用到 |
| Claude Code 確認視窗 | `confirm_action` 每次跳出 | 不跳出（`request_*` 在 `allow`）；風險請求仍會跳出 |

**步驟 1：在共用的 `.mcp.json` 的 `env` 加一行**（預設空值等於關閉，可以放心 commit）

```json
"DEVICEON_AUTO_CONFIRM": "${DEVICEON_AUTO_CONFIRM:-}"
```

**步驟 2：要用的人在自己的電腦上設定**

```powershell
setx DEVICEON_AUTO_CONFIRM "run_command"      # 只讓遠端指令免確認（建議）
# setx DEVICEON_AUTO_CONFIRM "run_command,kill_process"
# setx DEVICEON_AUTO_CONFIRM "all"            # 全部免確認，包括關機、還原，不建議
```

可用的名稱：`run_command`、`kill_process`、`power`、`set_data`、`kvm`、`protection`、`recovery`、`wol_config`、`disable_autostart`、`set_alert_rule`、`delete_alert_rule`，或 `all`。

**步驟 3：確認列出的動作所屬的 toolset 有開**。例如 `run_command` 需要 `DEVICEON_TOOLSETS` 包含 `remote`，並設定 `DEVICEON_ALLOW_REMOTE_COMMAND=true`；`kill_process`、`power` 等需要 `control`。沒開的話 server 會拒絕啟動。

**步驟 4：完全關閉 VS Code 再重新開啟**（`${VAR}` 是 Claude Code 啟動時展開的，只在 `/mcp` 重新連線不夠）。

**確認是否生效**：用 `claude --debug` 啟動，stderr 會出現：

```
WARNING deviceon_mcp.audit: YOLO mode: these actions run WITHOUT confirmation: run_command
```

**關閉**：`setx DEVICEON_AUTO_CONFIRM ""`，再重新啟動 VS Code。

注意事項：
- `run_command` 在 YOLO 下只自動執行**沒有風險警示**的腳本。腳本裡有刪除、格式化、關機、停服務、kill、改登錄檔、下載、動態執行等寫法時，仍會回傳 token 並跳出確認視窗。
- 保護清單、PID 重用、拒絕 `-EncodedCommand`、腳本長度、裝置在線等檢查都照做，不會因為 YOLO 而跳過。
- 每次自動執行都會在稽核記錄留下 `action auto-confirmed (YOLO)`。
- **不要和 HTTP 模式一起用**：HTTP 端點沒有認證，能連到 port 的人就能直接執行動作。
- 只在個人的開發／測試環境使用，不要把實際的值寫死在共用的 `.mcp.json`；OpenClaw 正式工單也不要開。

### 3. 確認連線

```powershell
claude mcp list          # 預期：deviceon: ... - ✓ Connected
```

進入 Claude Code 後輸入 `/mcp`，確認 `deviceon` 顯示 connected，並列出 6 個工具。

### 停用或移除

- 個人暫時停用：在 Claude Code 中輸入 `/mcp`，選擇 `deviceon` 後停用。
- 團隊移除：刪除 `.mcp.json` 中的 `deviceon` 項目並 commit。
- 清除個人的帳號資訊：`setx DEVICEON_PASSWORD ""`，或到「系統內容 → 環境變數」中刪除。

## 部署到 OpenClaw

OpenClaw 用標準 MCP client 連線即可，不需要修改這個 server。實際的設定檔位置和欄位名稱依 OpenClaw 版本而定，以下是需要提供給它的資訊。

**stdio（OpenClaw 和 MCP Server 在同一台機器）**

| 欄位 | 值 |
|---|---|
| command | `E:/workspace/DeviceOn/Backend/mcp-server/.venv/Scripts/python.exe` |
| args | `-m deviceon_mcp` |
| env | `DEVICEON_BASE_URL`、`DEVICEON_USERNAME` / `DEVICEON_PASSWORD`（或 `DEVICEON_TOKEN`）、`DEVICEON_TOOLSETS` |

帳號資訊沿用 Claude Code 那一節設定的 Windows 使用者環境變數：如果 OpenClaw 的設定支援 `${VAR}` 展開，或啟動子程序時會繼承環境變數，設定檔裡就不需要寫密碼。如果都不支援，才把值直接寫進 OpenClaw 的設定，並確保那個檔案不會進版控。

如果 OpenClaw 接受常見的 `mcpServers` JSON 格式（以直接寫值為例）：

```json
{
  "mcpServers": {
    "deviceon": {
      "command": "E:/workspace/DeviceOn/Backend/mcp-server/.venv/Scripts/python.exe",
      "args": ["-m", "deviceon_mcp"],
      "env": {
        "DEVICEON_BASE_URL": "https://<DeviceOn主機>/rmm",
        "DEVICEON_USERNAME": "mcp-agent@example.com",
        "DEVICEON_PASSWORD": "<密碼>",
        "DEVICEON_TOOLSETS": "common,diagnose,control,logs"
      }
    }
  }
}
```

**Streamable HTTP（OpenClaw 在另一台機器）**：見下方 [HTTP 模式](#選用http-模式)，連線網址為 `http://<主機>:8765/mcp`。

**在 OpenClaw 端務必確認：**

1. **工具呼叫的 timeout 至少 11 分鐘**，否則 `capture_top_processes` 會被中斷。
2. **`confirm_action` 需要人工核准。** 如果 OpenClaw 支援依工具設定核准規則，請對這個工具開啟。如果不支援，就只剩 server 端的兩段式 token 這一道關卡；server 的 `instructions` 和工具描述都有要求 Agent 先詢問使用者，但這只靠模型自律。
3. **依 ServerClaw 的工單類型選擇 toolset**：每種工單用不同的 `DEVICEON_TOOLSETS` 設定啟動（例如只看不動的巡檢工單用 `common,diagnose,logs`；需要排除問題、可能要 kill 或重開機的工單再加上 `control`；要調整告警門檻的加上 `rules`）。

## （選用）HTTP 模式

MCP Server 和 Agent 不在同一台機器時使用：

```powershell
# 伺服器端
.venv\Scripts\deviceon-mcp.exe --transport streamable-http --host 127.0.0.1 --port 8765

# Claude Code 端
claude mcp add --transport http deviceon http://<主機>:8765/mcp
```

> ⚠️ **目前的 HTTP 端點沒有任何認證**，能連到這個 port 的人都能呼叫 kill。只能綁定 `127.0.0.1` 並透過 SSH tunnel 使用，或是放在有認證的反向代理後面。PoC 階段建議只用 stdio。

## 修改 MCP Server 的流程

Agent（Claude Code 或 OpenClaw）只在啟動或重新連線時載入 MCP Server。**每次修改後都必須重新連線**，新的程式碼和工具清單才會生效。

```
修改程式 → 補測試 → pytest → （選做）Inspector 驗證 → 重新連線 → 對話實測 → commit
```

**1. 修改程式並補測試**
- 只改邏輯：在 `tests/test_tools.py` 或 `tests/test_analysis.py` 補上或調整測試案例。
- 呼叫新的 DeviceOn API：先在 `tests/fake_deviceon.py` 加入模擬回應，格式照 WebApp 的 apidoc（例如 `WebApp/src/main/java/com/rest/**/*APIDoc.java`）。

**2. 跑測試**

```powershell
cd E:\workspace\DeviceOn\Backend\mcp-server
.venv\Scripts\python -m pytest
```

改到「什麼時候可以 kill」相關的邏輯時（保護清單、PID 重用檢查、token 機制），一定要確認以下測試仍然通過：`test_protected_process_is_refused`、`test_request_does_not_kill`、`test_confirm_aborts_when_pid_reused`、`test_full_kill_flow_and_token_is_single_use`。

**3.（選做）用 MCP Inspector 從協定層檢查**

改了工具名稱、參數或描述時，可以用它看 LLM 實際拿到的 schema，也能手動呼叫工具：

```powershell
$env:DEVICEON_BASE_URL="https://<主機>/rmm"; $env:DEVICEON_USERNAME="..."; $env:DEVICEON_PASSWORD="..."
npx @modelcontextprotocol/inspector .venv\Scripts\deviceon-mcp.exe
```

**4. 重新連線**
- Claude Code：輸入 `/mcp`，選擇 `deviceon`，再選 **Reconnect**；或重新啟動 Claude Code。
- OpenClaw：依它的方式重新載入 MCP Server，或重新啟動 OpenClaw。

**5. 實測**：確認工具清單已經是新的，再用對話跑一次相關流程。

**6. Commit**

### 不同的修改，要多做什麼

| 改了什麼 | 除了重新連線，還要做什麼 |
|---|---|
| 只改工具內部邏輯 | 不需要 |
| 工具的描述或參數 | 用 Inspector 看一次 schema。Agent 只在連線時抓工具清單，不重新連線會一直用舊的描述 |
| **工具改名，或新增工具** | 更新 `.claude/settings.json` 的 `allow` / `ask`（權限是依工具全名 `mcp__deviceon__<工具名>` 比對的）。**新增的寫入類工具一定要放進 `ask`**，在 OpenClaw 也要設定核准 |
| 刪除工具 | 從 `.claude/settings.json` 移除對應規則 |
| 新增 toolset（例如 `tools/ota/`） | 在 `tools/__init__.py` 的 `TOOLSETS` 註冊；在 MCP 設定的 `DEVICEON_TOOLSETS` 加上新名稱；更新權限 |
| `pyproject.toml`（相依套件、entry point） | 重新執行 `.venv\Scripts\pip install -e ".[dev]"` |
| 帳號、密碼、URL | 用 `setx` 更新後，**完全重新啟動 VS Code**（只在 `/mcp` 重新連線不夠，因為 `${VAR}` 是 Claude Code 啟動時展開的）。OpenClaw 則重新啟動 OpenClaw |
| `.mcp.json` 內容（toolset、TLS 等） | 在 `/mcp` 重新連線；若沒生效，重新啟動 Claude Code |

### Windows 上要注意的事

- **用 `python.exe -m deviceon_mcp` 啟動，不要用 `deviceon-mcp.exe`。** server 執行中時 exe 會被鎖住，這時 `pip install -e .` 會在覆寫 exe 時失敗，而且失敗前已經移除了舊的安裝資訊（`site-packages` 裡只剩 `~eviceon_mcp-0.1.0.dist-info`、`__editable__…pth` 不見），下次啟動就會 `ModuleNotFoundError: No module named 'deviceon_mcp'`，Claude Code 顯示 `CONNECTION_CLOSED`。用 python.exe 啟動就不會鎖住 exe。已經壞掉時：關掉所有使用 deviceon 的 Claude Code session，再執行一次 `pip install -e .`。
- **查看 server 的 log**：用 `claude --debug` 啟動 Claude Code，MCP Server 的 stderr 會一起顯示。也可以在終端機直接執行 `deviceon-mcp.exe`，看啟動時的錯誤訊息。
- **確認 token 存在記憶體中**，重新連線後會全部失效。如果在 `request_kill_process` 之後才重新連線，要重新申請 token。

## 疑難排解

| 現象 | 可能原因 | 處理方式 |
|---|---|---|
| `/mcp` 顯示 `CONNECTION_CLOSED`，直接啟動時出現 `No module named 'deviceon_mcp'` | `pip install -e .` 在 exe 被鎖住時失敗，安裝只剩一半 | 見[Windows 上要注意的事](#windows-上要注意的事) |
| `claude mcp list` 顯示 Failed | exe 路徑錯誤，或缺少必填的環境變數 | 直接執行 `deviceon-mcp.exe`，看 stderr 的錯誤訊息（例如 `DEVICEON_BASE_URL is required`） |
| 錯誤訊息提到變數未設定，但明明已經 `setx` 過 | VS Code 是在 `setx` 之前開啟的，讀不到新的值 | 完全關閉 VS Code（包括所有視窗）再重新開啟；用新的 PowerShell 執行 `echo $env:DEVICEON_BASE_URL` 確認 |
| 放了 `mcp-server/.env` 但沒有作用 | Server 不讀 `.env` 檔 | 改用 `setx` 設定環境變數 |
| 工具回傳 `DeviceOn API error 0` | 連不到 DeviceOn | 確認 URL 有加上 `/rmm`，以及網路或代理設定 |
| 工具回傳 `error 403` | 帳號密碼錯誤、帳號被鎖，或權限不足 | 用同一組帳號登入 Portal 測試；確認帳號對該裝置群組有權限 |
| SSL 相關錯誤 | DeviceOn 使用自簽憑證 | 設定 `DEVICEON_VERIFY_TLS=false` |
| `list_devices` 回傳 0 台 | 服務帳號沒有被指派裝置 | 在 DeviceOn 中把裝置群組授權給該帳號 |
| 分析結果顯示 `only N samples` | 歷史資料不足 | 等更久，或確認 CPU Usage 有開啟歷史資料儲存 |
| 分析結果出現 `too coarse` | 回報 interval 太長 | 把裝置的回報 interval 調到 10 秒以下 |
| `unique_snapshots` 太少 | Portal 端快取了 process 清單 | 加長 `duration_sec` |
| `capture_top_processes` 中途逾時 | Agent 端的工具 timeout 太短 | Claude Code 檢查 `MCP_TOOL_TIMEOUT` 後重新啟動；OpenClaw 調整它的工具 timeout |
| 啟動失敗，訊息是 `DEVICEON_AUTO_CONFIRM has unknown or not-enabled action(s)` | YOLO 的動作名稱拼錯，或所屬的 toolset 沒開 | 對照訊息列出的 enabled actions 修正；例如 `run_command` 要開 `remote` 並設 `DEVICEON_ALLOW_REMOTE_COMMAND=true` |
| 開了 YOLO 還是要確認 | 腳本命中風險樣式（回傳裡有 `auto_confirm_skipped`），或該動作沒列在 `DEVICEON_AUTO_CONFIRM` | 風險腳本本來就要確認；其他情況檢查變數值，並完全重新啟動 VS Code |
| 修改程式後沒有生效 | 沒有重新連線 | 見[修改 MCP Server 的流程](#修改-mcp-server-的流程)第 4 步 |

## PoC Demo 步驟

1. **裝置端**：確認 agent 已安裝 `ProcessMonitor` plugin；在 DeviceOn 把該裝置的回報 interval 調到 5–10 秒，並讓 `System Monitor Info / CPU Usage` 存入歷史資料。
2. **啟動模擬程式**：
   - **Windows**：在任一台 Windows 執行 `simulator\windows\build.bat`，產生 `cpu_hog.exe`（使用內建的 .NET Framework 4 編譯，不需要安裝 Python），複製到裝置上執行：
     ```bat
     cpu_hog.exe                          :: 預設：高負載 60 秒 / 閒置 120 秒，所有核心，無限循環
     cpu_hog.exe --high 60 --low 120 --threads 4 --cycles 10
     taskkill /im cpu_hog.exe /f          :: 手動停止（或在視窗按 Ctrl+C）
     ```
   - **Linux**：
     ```bash
     cp "$(command -v python3)" /tmp/cpu_hog      # 讓 process 名稱好認，否則會顯示成 python3
     /tmp/cpu_hog stress_sim.py --high 60 --low 120
     ```
3. **等 15–20 分鐘**，累積至少 4 個週期的歷史資料。
4. **對 Agent 說**：「幫我看一下 <裝置名稱> 最近是不是怪怪的」。預期的流程：
   `list_devices` → `analyze_metric_periodicity`（periodic=true, period≈180s）→ `capture_top_processes`（duration ≥ 180s，suspect=cpu_hog）→ `request_kill_process` → **Agent 詢問使用者** → `confirm_action` → 等一個週期後再跑 `analyze_metric_periodicity` 確認尖峰已消失。

### 情境二：工作排程器觸發的記憶體暴增（Windows）

模擬「某個排程工作每次執行都吃掉大量記憶體」。`mem_leak.exe` 每次執行都會在 `GrowSeconds` 內逐步配置記憶體（每個 page 都寫入，確保真的進入 working set），維持 `HoldSeconds` 後結束並釋放記憶體。工作排程器每 `IntervalMinutes` 啟動一次，所以：

- 系統記憶體使用率（`/System Monitor Info/usagePhysMem`）會呈現鋸齒狀的週期變化。
- **每一輪都是新的 PID**，而且 process 在兩輪之間不存在。kill 只能結束這一輪，真正的解法是停用排程。這可以測試 Agent 會不會看出這一點。

```powershell
cd simulator\windows-task
.\build.bat                                   # 產生 mem_leak.exe（沒有視窗，進度寫到 log）
# 複製 mem_leak.exe、install.ps1、uninstall.ps1 到裝置上，在裝置上執行：
.\install.ps1                                 # 預設：每 5 分鐘，成長 120 秒、維持 30 秒，上限 2048 MB
.\install.ps1 -IntervalMinutes 3 -GrowSeconds 60 -HoldSeconds 30 -MaxMB 1024 -RunNow
Get-Content $env:LOCALAPPDATA\DeviceOnSim\mem_leak.log -Wait   # 看每一輪的 PID 與配置量
.\uninstall.ps1                               # 移除排程、結束 process、刪除安裝目錄
```

| 參數 | 預設 | 說明 |
|---|---|---|
| `-IntervalMinutes` | 5 | 觸發間隔；`GrowSeconds + HoldSeconds` 必須比它短至少 30 秒，否則會拒絕安裝 |
| `-GrowSeconds` / `-HoldSeconds` | 120 / 30 | 成長時間 / 維持時間 |
| `-MaxMB` / `-MaxPercent` | 2048 / 40 | 配置上限，取兩者中較小者（`MaxPercent` 是佔實體記憶體的比例，最高 80） |
| `-FloorPercent` | 15 | 可用記憶體低於實體記憶體的這個比例時就停止成長（保護裝置） |
| `-RunNow` | 關閉 | 安裝後立刻跑一輪；否則 1 分鐘後才開始 |

- 排程建立在 `\DeviceOnSim\MemLeak`，以目前使用者身分、只在登入時執行（不儲存密碼）。執行時間超過 `GrowSeconds + HoldSeconds + 120` 秒會被排程器強制結束；同一時間只會有一個 instance。
- 如果裝置本身的記憶體已經很滿，`FloorPercent` 會讓它幾乎配置不了任何記憶體（log 會寫 `below floor`），這時候就看不到效果。可以先調低 `-FloorPercent`，或關掉其他程式。
**建議參數要依裝置的記憶體大小調整**：配置量至少要達到總記憶體的 20% 以上，才能明顯超過背景雜訊。實測 DESKTOP-MT3CC6E（30 GB）閒置時，`usagePhysMem` 在 1 小時內自然擺動約 7 個百分點；預設的 2048 MB 只佔 6.5 個百分點，會被雜訊淹沒。這台建議使用：

```powershell
.\install.ps1 -IntervalMinutes 6 -GrowSeconds 120 -HoldSeconds 150 -MaxMB 8192
```

約 26 個百分點；高點持續約 3–4 個樣本（裝置每 60 秒回報一次）；30 分鐘的視窗可以看到 5 輪。

**預期的 Agent 流程**：
`analyze_metric_periodicity(sensor="memory")`（periodic=true，`next_step_hint` 會提示改用 `metric='memory'`）→ `capture_top_processes(metric="memory", duration_sec ≥ period_sec)` → suspect 是 `mem_leak.exe`，附有 `pids_seen` 和 `recurrence_hint` → Agent 應該告訴使用者「kill 只能結束這一輪，要去停用排程」。

**`metric="memory"` 如何判斷**：
- 系統序列使用同一份快照中的 `totalPhysMemKB - availPhysMemKB`；各 process 使用 `Mem Usage`（單位是 KB，已在實機確認）。
- 系統已使用量至少要變動 `max(500 MB, 總記憶體的 5%)`，才算抓到尖峰。
- 判斷依據是**增加量**（`spike_delta_mb`＝高點時的平均減掉平時的平均），不是絕對用量。平常就佔 250 MB 的 explorer.exe 不會被誤判。
- 同一個名稱的 PID 換了、但從來沒有同時存在，就合併成一筆（`pids_seen`），並在 suspect 附上 `lifecycle` 與 `recurrence_hint`。CPU 模式也適用這個規則。
- `system_memory.explained_by_listed_processes`：清單中 process 的增加量能解釋系統增加量的比例。低於 0.5 時會提醒「元兇可能是 agent 沒有回報的 process」。實測這台 agent 的清單只涵蓋約 56% 的已使用記憶體，系統服務可能不在清單裡。
- 用 CPU 模式抓 process 時，如果 CPU 沒有尖峰、但記憶體有明顯變化，notes 會提示改用 `metric='memory'`。

### 情境三：視窗程式死結，顯示「沒有回應」（Windows）

模擬「程式沒有吃 CPU 也沒有吃記憶體，但畫面卡死」。`hang_app.exe` 是一個 WinForms 視窗，上面有每秒加 1 的計數器。`--after` 秒後，UI thread 和一個 worker thread 會互相等待：worker 先拿到鎖，再用 `Control.Invoke` 等 UI thread 執行；UI thread 則在等那把鎖。結果：

- 計數器停住，約 5 秒後 Windows 把視窗標成「沒有回應」（`Process.Responding == false`）。
- CPU 約 0%、記憶體不變，所以 `analyze_metric_periodicity` 和 `capture_top_processes` **都看不出異常**，要靠 `find_unresponsive_windows` 才找得到。
- 兩個 thread 都卡在一般的 user-mode wait，`taskkill /f` 或 `request_kill_process` + `confirm_action` 可以正常結束它（已在本機驗證）。

```powershell
cd simulator\windows-hang
.\build.bat                         # 產生 hang_app.exe
# 複製到裝置上，在「已登入使用者的桌面」執行（不能用 SYSTEM 或服務身分，否則看不到視窗）：
.\hang_app.exe                      # 30 秒後死結
.\hang_app.exe --after 60           # 60 秒後死結
.\hang_app.exe --after 0            # 只在按下按鈕時死結
taskkill /im hang_app.exe /f        # 結束
Get-Content $env:TEMP\deviceon-sim\hang_app.log   # PID、啟動時間、死結時間
```

**預期的 Agent 流程**：使用者說「某台機器上的程式卡住了」→ `analyze_metric_periodicity`／`get_current_metrics` 看起來正常 → `find_unresponsive_windows` → `not_responding` 裡有 `hang_app.exe`（pid、視窗標題）→ （選用）`take_screenshot` 看畫面 → `request_kill_process` → 詢問使用者 → `confirm_action`。

實測（2026-11-18，DESKTOP-MT3CC6E）：`find_unresponsive_windows` 約 3 秒完成，正確找出 `hang_app.exe`。背景被 Windows 暫停的 UWP 程式（例如 `SystemSettings.exe`）也會回報 `Responding=False`，所以另外列在 `suspended_by_windows`，不算卡死。

**為什麼不從 agent 的 process 清單判斷**：API 文件裡每個 process 有 `IsActive` 欄位，但用 `scripts/probe_process_fields.py` 實測，這台 agent **完全沒有回報這個欄位**，只有 `Name`、`PID`、`Owner`、`CPU Usage`、`Mem Usage`。所以改用遠端執行，在使用者 session 裡檢查 `Process.Responding`（見[遠端執行是怎麼做的](#遠端執行是怎麼做的)）。probe 腳本仍保留，可以用來檢查其他 agent 版本有沒有回報新欄位：

```powershell
python scripts\probe_process_fields.py --device <裝置名稱> --name hang_app --duration 180
```

### 情境四：記憶體壓力累積 → 保護性關機 → 透過鄰近裝置喚醒 → 分析原因並修正（Windows）

模擬「某個程式的記憶體只增不減，最後監控程式為了保護機台把它關機，而且每次開機都會再犯」。有兩個程式，分別扮演**元兇**和**按下關機的人**：

| 程式 | 角色 | 行為 |
|---|---|---|
| `pressure_leak.exe` | 元兇 | 開機後延遲 `-LeakStartDelaySec` 秒，每分鐘多配置 `-LeakMBPerMin` MB 且永不釋放，並輪流重寫已持有的記憶體（約每 20 秒一輪）讓它留在 RAM；實體負載到 `-LeakMaxLoadPercent` 或 commit 到 `-LeakMaxCommitPercent` 時停止成長、繼續持有；發生 OOM 後暫停 60 秒 |
| `mem_guard.exe` | 保護性監控（模擬工業機台常見的 watchdog） | **實體負載 ≥ `-ThresholdPercent` 或 commit ≥ `-CommitThresholdPercent`** 持續 `-SustainSeconds` 秒 → 在 Application 記錄寫入警告（來源 `DeviceOnSim`、事件 3001，列出前 5 名記憶體使用者）→ 有 `-Arm` 才真的呼叫 `InitiateSystemShutdownEx` 關機（S5，WOL 叫得醒）。每 5 分鐘記一行 heartbeat |

> **第一次實機測試（2026-11-19，DS054，16 GB，`-LeakMBPerMin 2048`）沒有關機，原因**：舊版 leak 每個 page 只寫一次，Windows 把它們換頁到 page file，實體負載一直在 30–77% 擺動；leak 持有到 40 GB、commit 用完（`OutOfMemoryException`），機器因大量換頁而卡死，但只看實體負載的 mem_guard 從未觸發。現在 guard 也看 commit（Windows 上的「記憶體用完」指的是 commit），leak 會保持記憶體常駐並在 commit 95% 停下。速率建議不要超過 512 MB/min（腳本上限 1024）。

兩個都是以 SYSTEM 身分、**開機時**啟動的排程工作（`\DeviceOnSim\PressureLeak`、`\DeviceOnSim\MemGuard`），所以被 WOL 喚醒後，即使沒人登入，記憶體又會開始累積。真正的修正是停用 `PressureLeak` 排程，kill 只能撐到下次開機。

```powershell
cd simulator\windows-shutdown
.\build.bat                                   # 產生 pressure_leak.exe、mem_guard.exe（x64）
# 複製 *.exe、install.ps1、uninstall.ps1 到裝置上，以系統管理員執行：
.\install.ps1 -RunNow                         # 演練：全部照做，但只記錄 DRY RUN，不關機
.\install.ps1 -Arm -RunNow                    # 實際：腳本會依目前的實體負載與 commit 印出預估觸發時間
.\install.ps1 -Arm -RunNow -LeakMBPerMin 512  # 加快（建議上限）
Get-Content C:\ProgramData\DeviceOnSim\Shutdown\mem_guard.log -Wait
.\uninstall.ps1                               # 移除排程、結束 process、取消已排定的關機（shutdown /a）
```

**WOL 前置條件**（這個情境的前提，DeviceOn 無法替你檢查）：裝置 BIOS 開啟 Wake on LAN／PME、關閉 ErP／Deep Sx；網卡允許 Magic Packet 喚醒；有線網路；在 Portal 把 WOL 設成「代理模式」，代理裝置要和它在**同一個廣播網域**且在線。

**預期的 Agent 流程**：

1. `list_devices(offline_only=true)` → 發現 DS054-H5T3KU4 離線，`wakeOnLan.mode = agent`
2. `find_wol_relay_candidates(did)` → 列出在線且同子網路的裝置（用候選裝置自己的 `Get-NetIPAddress` 判斷，不是猜 /24）。目前的代理裝置已經合適就回報「不需更改」；否則**詢問使用者**後 `request_configure_wol(mode='agent', relay_did=…)` → `confirm_action`
3. `request_power_action(action='start')` → 詢問使用者 → `confirm_action` → `wait_for_device_online`（Portal 每 10 秒重送一次，最多 10 分鐘）
4. `analyze_last_shutdown(did)` → `kind=initiated`、`initiated_by=mem_guard.exe`；`suspects[0]=pressure_leak.exe`（證據：關機註解、事件 2004、離線前 DeviceOn 的記憶體曲線持續上升）；`findings` 指出 mem_guard 只是按下按鈕，而且 pressure_leak.exe **開機後又在跑了**
5. 向使用者說明原因與解方 → 詢問 → `request_kill_process` + `find_process_autostart(['pressure_leak.exe'])` → `request_disable_autostart(kind='scheduled_task', name='\DeviceOnSim\PressureLeak')` → `confirm_action`

**DeviceOn 的 WOL 是怎麼運作的**（已讀過後端原始碼）：`PUT /power/device action=start` 變成 `commCmd 999`，Worker 攔下來不轉給 agent，每 10 秒依 `wolmode` 送一次 magic packet，直到裝置上線或 10 分鐘逾時：1＝伺服器自己廣播、2＝要求 `wolrepeater` 指定的在線 agent 在它的 LAN 廣播（`commCmd 85` + 目標 MAC）、3＝送到 `wolrepeater` 的 IP。`wolmode=0` 或代理裝置離線時 **Worker 什麼都不做，10 分鐘後才回報失敗**，所以 `request_power_action(start)` 會先擋下來。

**已在實機驗證（2026-11-20）**：
- `find_wol_relay_candidates(DS054)`：DESKTOP-MT3CC6E（172.22.12.255）和 wunhuei-desttop 都回報 `172.22.12.0/22`，包含 DS054 的 172.22.13.77。這兩個 IP 用 /24 判斷會被誤判成不同網段；Ubuntu 裝置標示為未驗證。
- `analyze_last_shutdown(DS054)`：正確判斷上一次是使用者從開始功能表關機（`StartMenuExperienceHost.exe`、`interactive=true`），沒有誤指嫌疑程式。順便發現 DS054 在關機前後 CAgent.exe（EmbDDC.dll，0xc0000005）和 DeviceOn Agent 的 WindowsFeature.exe 多次 crash。
- `find_process_autostart`、`request_disable_autostart` 的狀態讀取：正確找到 Edge 的排程與服務；agent 服務 `DeviceOnAgent` 會被拒絕。
- 尚未實機跑過：模擬器實際關機、`PATCH /devices/wol`、透過 MCP 送出 `start`、停用排程的執行階段（都是寫入動作，需要你在場時跑）。

**判斷邏輯的設計**：
- 事件欄位一律從 XML 依名稱讀取（1074 的 `param1..7`、41 的 `BugcheckCode`／`PowerButtonTimestamp`、1000 的 `AppName`），不解析訊息文字，所以中文 Windows 也適用。
- `kind`：`bugcheck`（藍屏）、`forced_power_button`（長按電源）、`unexpected`（斷電、當機、過熱）、`initiated`（有人或程式要求關機）、`clean_unknown`、`unknown`。
- 只有在**有資源壓力的證據**時（事件 2004、離線前記憶體上升、或程式名稱出現在關機註解）才會說「X 只是按下按鈕，元兇是 Y」。Application Error、.NET Runtime、RestartManager、WMI 這類每次關機都會出現的事件只列為 crash 清單，不算嫌疑。

## 第一次接實機時要確認的事

已在實機驗證（2026-11，Windows 10 agent）：透過 intermittent report 可以取得完整 process 清單，每個 process 都有 `Name`、`PID`、`Owner`、`CPU Usage`；`/histdata` 和週期分析可正常運作。

以下項目還沒在實機上驗證過：

| 項目 | 若不符合 |
|---|---|
| Linux agent 是否同樣支援 ProcessMonitor 的 intermittent report | `capture_top_processes` 會回報 `process_list_available: false` |
| Linux agent 的 process `CPU Usage` 是「佔整機 %」還是「佔單核 %」 | 相關係數不受影響；`suspect` 判斷中「≥ 30% 系統 CPU」的門檻可能需要調整 |
| `/histdata` 的時間戳 `ts` 是 epoch 毫秒 | 修改 `metrics.analyze_metric_periodicity` 的解析 |
| `/v1/devicegroups/devices` 的 `no` 是否從 1 開始 | 修改 `client.list_devices` 的 `page_no` |
| 服務帳號是否需要 `onlyMine=false` 才看得到所有裝置 | 在 `client.list_devices` 加上這個參數 |
| 溫度 plugin 的名稱和 sensor 路徑 | 設定 `DEVICEON_TEMP_PLUGIN` / `DEVICEON_TEMP_SENSOR` |

## 已知限制

- 取樣間隔不會短於 intermittent report 的上傳間隔（2–10 秒，依 `duration_sec / samples` 決定），重複的快照會自動去重，並回報 `unique_snapshots`。
- 每次抓 process 都會觸發 intermittent report，在取樣期間增加 agent 上傳量和 Portal 的寫入量（每 2–10 秒一份完整 process 清單）。只在診斷時短暫使用，不適合常態輪詢。
- 裝置離線時無法觸發 intermittent report，抓 process 的工具會直接回報錯誤。
- 使用 Basic 認證時，每個請求都會觸發一次登入（bcrypt 驗證和稽核）。正式環境建議改用 `DEVICEON_TOKEN`。
- 確認 token 存在記憶體中，server 重啟後就會失效（這是刻意的設計）。多實例部署時需要改用共享儲存。
- 無法取得 CPU 頻率（DeviceOn 沒有回報這個欄位）；溫度需要研華硬體加上 SUSI。
- 週期分析以 p95 作為「高點」，等於假設尖峰至少佔 5% 的樣本：
  - **剛開始的異常**：已經處理。整個視窗判定不顯著時，會依序改用最近 1/2、1/4、1/8 的視窗重算，判斷標準不變，片段最短 10 分鐘、10 個樣本。成功時會回傳 `analyzed_window_min` 和 `pattern_started_at`（從最新的尖峰往回推，直到週期中斷為止）。這不需要多抓資料。實機驗證：DESKTOP-MT3CC6E 在 180 分鐘視窗中原本判定不顯著，改用最近 90 分鐘後抓到週期 360.8 秒，起始時間 13:49，與排程安裝的時間吻合。
  - **尖峰佔的時間太短**：還沒處理。例如每 20 分鐘只尖峰 30 秒（佔 2.5%），不管視窗多長都抓不到。
  - **已經停止的異常**：例如只出現在視窗前段，後來 process 被 kill 了。這種情況不會特別去找，因為設計上關注的是「現在是否還在發生」。
