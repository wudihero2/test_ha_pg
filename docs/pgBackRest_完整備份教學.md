# pgBackRest 完整備份教學

> 目標：一次搞懂 pgBackRest 的**所有**備份能力 —— 全量 (Full)、差異 (Differential)、增量 (Incremental)、WAL 歸檔 (Archive)、還原 (Restore)、PITR (時間點還原)，以及一堆你可能還不知道的進階功能（並行、壓縮、加密、多倉庫、S3/MinIO、驗證、到期策略、備份中繼備份 backup-from-standby 等）。

---

## 目錄

1. [pgBackRest 是什麼 / 跟 Barman 差在哪](#1-pgbackrest-是什麼)
2. [核心概念（一定要先懂）](#2-核心概念)
3. [安裝](#3-安裝)
4. [設定檔 pgbackrest.conf 全解析](#4-設定檔)
5. [初始化 Stanza 與 WAL 歸檔](#5-初始化-stanza-與-wal-歸檔)
6. [三種備份類型：Full / Differential / Incremental](#6-三種備份類型)
7. [還原 Restore（含 PITR 時間點還原）](#7-還原-restore)
8. [進階功能大全（你可能不知道的）](#8-進階功能大全)
9. [到期與保留策略 Retention](#9-到期與保留策略)
10. [驗證與監控](#10-驗證與監控)
11. [雲端儲存 S3 / MinIO / Azure / GCS](#11-雲端儲存)
12. [常用指令速查表](#12-指令速查表)
13. [搭配 Patroni / K8s](#13-搭配-patroni--k8s)
14. [排程與最佳實踐](#14-排程與最佳實踐)

---

## 1. pgBackRest 是什麼

pgBackRest 是 PostgreSQL 的**專業級備份/還原工具**，用 C 寫的，效能極高。它取代傳統的 `pg_basebackup` + 手寫 WAL 歸檔腳本。

### 跟 Barman 的差異（你們現在用 Barman）

| 面向 | pgBackRest | Barman |
|------|-----------|--------|
| 語言/效能 | C，多程序並行，非常快 | Python，較慢 |
| 增量備份 | ✅ 頁級 (block/page-level) 增量，超省空間 | ✅ 但多為檔案級 |
| 壓縮 | ✅ lz4/zstd/gz/bz2，可調等級 | ✅ |
| 加密 | ✅ 內建 AES-256-CBC | ⚠️ 需靠外部 |
| 平行處理 | ✅ `--process-max` | 較弱 |
| 多倉庫 (multi-repo) | ✅ 可同時備到本地+S3 | ⚠️ |
| 雲原生 (S3/Azure/GCS) | ✅ 原生支援 | ✅ (較新版本) |
| Delta restore | ✅ 只還原變動的部分 | ⚠️ |

一句話：**pgBackRest 在增量、並行、加密、雲端上更強**，是目前社群最推薦的方案。

---

## 2. 核心概念

先建立心智模型，後面才不會亂。

### Stanza（倉庫/配置單元）
一個 **stanza** = 一個 PostgreSQL 叢集的備份配置。名字自己取（例如 `main`、`demo`）。所有指令都要帶 `--stanza=xxx`。

### Repository（Repo，備份儲存庫）
備份實際存放的地方。可以是：
- 本地磁碟 (`repo1-path=/var/lib/pgbackrest`)
- S3 / MinIO
- Azure Blob / Google GCS
- SFTP

**重點：pgBackRest 支援多個 repo**（`repo1`、`repo2`...），可以同一份備份**同時**存到本地 + 雲端。

### WAL Archive（WAL 歸檔）
PostgreSQL 把每個寫入操作記在 WAL (Write-Ahead Log)。pgBackRest 透過 `archive_command` 把 WAL **持續**推送到 repo。有了連續 WAL，才能做：
- **PITR（Point-In-Time Recovery，時間點還原）**
- 增量/差異備份的基礎

### 三種備份類型（重點中的重點）

```
Full（全量）      ┌──────────────────────────────┐  完整複製整個資料庫
                 └──────────────────────────────┘

Differential（差異）        ┌─────────┐  只存「自上次 Full 以來」變動的
（基準 = 上次 Full）        └─────────┘

Incremental（增量）             ┌──┐    只存「自上次任何備份以來」變動的
（基準 = 上次任何備份）          └──┘    （最省空間）
```

- **Full**：獨立完整，還原最快，佔空間最大。
- **Differential (diff)**：基準永遠是「最近一次 Full」。還原只需要 Full + 一個 diff。
- **Incremental (incr)**：基準是「最近一次備份」（不管是 full/diff/incr）。最省空間，但還原需要一整條鏈：Full → incr → incr → ...

> 💡 pgBackRest 的增量是**頁級 (page-level)**，透過每頁的 LSN 判斷是否變動，比檔案級省超多空間。

---

## 3. 安裝

### Debian / Ubuntu
```bash
sudo apt-get install pgbackrest
```

### RHEL / Rocky
```bash
sudo dnf install pgbackrest
```

### 從 PGDG 官方 repo（建議，版本最新）
```bash
# PostgreSQL 官方 apt repo 已含 pgbackrest
sudo apt-get install -y pgbackrest
pgbackrest version   # 確認版本，建議 >= 2.50
```

### Docker / K8s
官方沒有單獨 image，通常是自己包一層，或用 Crunchy/Zalando 的 postgres image（已內建）。你們 Patroni 用的 Spilo image 其實**已經內建 pgBackRest**。

---

## 4. 設定檔

主設定檔在 `/etc/pgbackrest/pgbackrest.conf`（或 `/etc/pgbackrest.conf`）。

### 最小可用範例（本地備份）

```ini
[global]
# 備份儲存庫路徑
repo1-path=/var/lib/pgbackrest
# 保留 2 份 full 備份，超過自動刪
repo1-retention-full=2
# 壓縮：zstd 速度/壓縮比最佳
repo1-block=y
compress-type=zst
compress-level=6
# 並行程序數（依 CPU 核心調整）
process-max=4
# 記錄等級
log-level-console=info
log-level-file=detail

[main]
# stanza 名稱 = main
pg1-path=/var/lib/postgresql/16/main
pg1-port=5432
```

### 完整參數解析（重要參數逐一說明）

```ini
[global]
#── Repo（儲存庫）───────────────────────────────
repo1-path=/var/lib/pgbackrest      # repo1 存放路徑
repo1-retention-full=2              # 保留幾份 full（到期策略，見第9節）
repo1-retention-diff=4              # 保留幾份 diff
repo1-cipher-type=aes-256-cbc       # 加密演算法（none=不加密）
repo1-cipher-pass=<你的密碼>         # 加密金鑰（強烈建議放 environment/secret）

#── 壓縮───────────────────────────────────────
compress-type=zst                   # none/gz/lz4/zst/bz2，zst 最推薦
compress-level=6                    # 壓縮等級，越高越省空間但越慢

#── 並行───────────────────────────────────────
process-max=4                       # 同時幾個 worker（備份/還原/壓縮）

#── 備份行為───────────────────────────────────
start-fast=y                        # 立刻觸發 checkpoint 開始備份（不等）
backup-standby=y                    # 從 standby 節點備份，減輕 primary 負載
delta=y                             # restore/backup 時只處理差異，加速
archive-check=y                     # 備份時檢查 WAL 是否有正常歸檔
archive-copy=n                      # 是否把備份需要的 WAL 一起複製進備份集

#── WAL 歸檔───────────────────────────────────
archive-async=y                     # 非同步歸檔，效能大增（強烈建議開）
archive-push-queue-max=1GB          # 歸檔佇列上限（避免磁碟塞爆）
spool-path=/var/spool/pgbackrest    # async 模式的暫存路徑

#── 記錄───────────────────────────────────────
log-level-console=info
log-level-file=detail
log-path=/var/log/pgbackrest

[main]
pg1-path=/var/lib/postgresql/16/main   # PGDATA 路徑
pg1-port=5432
pg1-socket-path=/var/run/postgresql     # 用 unix socket 連
# 若備份 standby，還要設 pg2-host 等
```

> 🔐 **加密金鑰別寫死在檔案裡**，用環境變數 `PGBACKREST_REPO1_CIPHER_PASS` 或 K8s Secret 帶入。

---

## 5. 初始化 Stanza 與 WAL 歸檔

### 步驟 1：設定 PostgreSQL 的 archive_command

編輯 `postgresql.conf`：

```ini
# 開啟 WAL 歸檔
archive_mode = on
archive_command = 'pgbackrest --stanza=main archive-push %p'
# 建議：至少 replica，PITR 需要
wal_level = replica
# 讓 pgBackRest 能發起備份
max_wal_senders = 3
```

改完 **reload / restart**：
```bash
sudo systemctl restart postgresql
# 或 SELECT pg_reload_conf();  （archive_mode 改動需要 restart）
```

### 步驟 2：建立 stanza

```bash
sudo -u postgres pgbackrest --stanza=main stanza-create
```

這會在 repo 建立目錄結構、初始化中繼資料。

### 步驟 3：驗證設定是否正確

```bash
sudo -u postgres pgbackrest --stanza=main check
```

`check` 會：
- 確認 pgBackRest 能連到 PostgreSQL
- **實際觸發一次 WAL switch**，確認 `archive_command` 真的能把 WAL 推到 repo

看到 `INFO: check command end: completed successfully` 就對了。

---

## 6. 三種備份類型

### Full（全量）
```bash
sudo -u postgres pgbackrest --stanza=main --type=full backup
```

### Differential（差異，基準=上次 full）
```bash
sudo -u postgres pgbackrest --stanza=main --type=diff backup
```

### Incremental（增量，基準=上次任何備份）
```bash
sudo -u postgres pgbackrest --stanza=main --type=incr backup
```

> 📌 **不指定 `--type` 時的預設行為**：
> - 如果從沒做過 full → pgBackRest 自動升級成 full
> - 否則預設是 **incr**（增量）

### 查看目前有哪些備份
```bash
sudo -u postgres pgbackrest --stanza=main info
```

輸出範例（教你怎麼讀）：
```
stanza: main
    status: ok
    cipher: aes-256-cbc

    db (current)
        wal archive min/max (16): 000000010000000000000001/00000001000000000000000A

        full backup: 20240115-120000F
            timestamp start/stop: 2024-01-15 12:00:00 / 2024-01-15 12:03:20
            database size: 1.2GB, database backup size: 1.2GB
            repo1: backup set size: 300MB, backup size: 300MB   ← 壓縮後

        diff backup: 20240115-120000F_20240115-180000D
            ↑ 命名規則：<full時間>F_<這次時間>D（D=diff）

        incr backup: 20240115-120000F_20240115-190000I
            ↑ I=incremental
```

**命名規則解讀**：
- `20240115-120000F` → Full
- `..._20240115-180000D` → 依附於該 full 的 Differential
- `..._20240115-190000I` → Incremental

### 一個典型的一週備份策略
```
週日  full  ← 完整基準
週一  incr
週二  incr
週三  diff  ← 一個中繼差異點，加速還原
週四  incr
週五  incr
週六  incr
```

---

## 7. 還原 Restore

### 最基本：還原到最新備份

⚠️ 還原前 PostgreSQL 必須**停止**，且 PGDATA 目錄要清空（或用 delta）。

```bash
sudo systemctl stop postgresql

sudo -u postgres pgbackrest --stanza=main restore

sudo systemctl start postgresql
```

### Delta Restore（超實用，只還原差異）
如果 PGDATA 還在、只是想快速回復，不用清空目錄：
```bash
sudo -u postgres pgbackrest --stanza=main --delta restore
```
pgBackRest 會比對 checksum，**只覆蓋不一致的檔案**，大幅加速。

### PITR — 時間點還原（Point-In-Time Recovery）

這是備份的殺手級功能：還原到**任意精確時間點**（例如「刪錯資料表前一秒」）。

#### 還原到指定時間
```bash
sudo -u postgres pgbackrest --stanza=main \
  --type=time --target="2024-01-15 18:29:00" \
  restore
```

#### 還原到指定交易 ID (XID)
```bash
pgbackrest --stanza=main --type=xid --target="1234567" restore
```

#### 還原到指定的還原點 (Named Restore Point)
先在資料庫建立標記：
```sql
SELECT pg_create_restore_point('before_big_migration');
```
再還原：
```bash
pgbackrest --stanza=main --type=name --target="before_big_migration" restore
```

#### 還原到指定 LSN
```bash
pgbackrest --stanza=main --type=lsn --target="0/1A2B3C4D" restore
```

#### `--type` 的所有還原目標類型
| type | 意義 |
|------|------|
| `default` | 還原並重播所有可用 WAL（回到最新） |
| `immediate` | 備份一致後**立即停止**，不重播額外 WAL（最快，回到備份當下） |
| `time` | 還原到某時間點 |
| `xid` | 還原到某交易 ID |
| `lsn` | 還原到某 LSN |
| `name` | 還原到具名還原點 |
| `none` | 不做 recovery（用於複製 standby） |

#### PITR 重要選項
```bash
# target-action：到達目標後怎麼辦
--target-action=promote   # 直接開放寫入（最常用）
--target-action=pause     # 暫停，讓你確認
--target-action=shutdown  # 到點後關閉

# target-exclusive：是否「包含」目標那筆交易
--target-exclusive        # 停在目標「之前」（不含目標交易）

# target-timeline：時間線
--target-timeline=current
```

#### 還原特定的備份（不是最新那份）
```bash
pgbackrest --stanza=main --set=20240115-120000F restore
```

> ⚠️ 還原完成、確認資料正確後，**建議重新做一次 full 備份 + stanza-create**，因為時間線已改變。

---

## 8. 進階功能大全

這一節都是「你可能還不知道」的東西。

### 8.1 Backup from Standby（從備援節點備份）
在 primary 壓力大時，讓 pgBackRest 從 replica 讀資料、只跟 primary 要一點點中繼資訊，大幅降低 primary I/O：
```ini
[main]
pg1-host=primary-host
pg1-path=/var/lib/postgresql/16/main
pg2-host=standby-host
pg2-path=/var/lib/postgresql/16/main
backup-standby=y
```

### 8.2 多倉庫 Multi-Repo（同時備到本地 + S3）
一份備份**同時**寫到兩個地方，一個壞了還有另一個：
```ini
[global]
repo1-path=/var/lib/pgbackrest         # 本地
repo2-type=s3                          # 雲端
repo2-s3-bucket=my-pgbackup
repo2-s3-endpoint=s3.amazonaws.com
repo2-s3-region=us-east-1
repo2-retention-full=4
```
指定備份到某個 repo：
```bash
pgbackrest --stanza=main --repo=2 backup
```

### 8.3 加密（Encryption）
```ini
[global]
repo1-cipher-type=aes-256-cbc
repo1-cipher-pass=<用 openssl rand -base64 48 產生>
```
建 stanza 時就要設好，之後不能改（改了舊備份讀不到）。

### 8.4 平行處理（Parallelism）
```bash
# 用 8 個程序備份/還原，壓縮也並行
pgbackrest --stanza=main --process-max=8 backup
```

### 8.5 壓縮演算法選擇
| type | 特性 |
|------|------|
| `none` | 不壓縮，最快，最佔空間 |
| `lz4` | 極快，壓縮比中等（CPU 有限時首選） |
| `zst` (zstd) | **速度/壓縮比最佳平衡，官方推薦** |
| `gz` | 傳統，相容性好 |
| `bz2` | 壓縮比高但慢 |

```bash
pgbackrest --stanza=main --compress-type=zst --compress-level=9 backup
```

### 8.6 Block Incremental（區塊級增量，2.46+ 新功能）
比頁級更細，只存變動的區塊，超省空間（大型資料庫必開）：
```ini
[global]
repo1-block=y
```

### 8.7 Bundle（打包小檔案，2.41+）
把大量小檔案打包成大檔，減少 S3 的 API 請求數與 overhead：
```ini
[global]
repo1-bundle=y
repo1-bundle-size=20MB
repo1-bundle-limit=2MB
```

### 8.8 Archive Async（非同步 WAL 歸檔）
高寫入量時 WAL 產生很快，async 模式用批次+並行推送，避免 primary 卡住：
```ini
[global]
archive-async=y
spool-path=/var/spool/pgbackrest
archive-push-queue-max=1GB      # 佇列爆了就丟棄（保護磁碟）
archive-get-queue-max=1GB
```

### 8.9 部分還原 / 只還原特定表空間或資料庫
```bash
# 只還原指定資料庫（其他 db 還原成空殼，省時間）
pgbackrest --stanza=main --db-include=mydb restore

# 排除特定表空間
pgbackrest --stanza=main --tablespace-map-all=/new/path restore
```

### 8.10 還原時重新映射路徑
```bash
# PGDATA 換位置
pgbackrest --stanza=main --pg1-path=/new/pgdata restore

# 表空間換位置
pgbackrest --stanza=main \
  --tablespace-map=ts_name=/new/tablespace/path restore
```

### 8.11 Backup Annotation（備份加註記，2.41+）
給備份貼標籤，方便管理：
```bash
pgbackrest --stanza=main --annotation=reason="release-v2" backup
```

### 8.12 Repo 之間搬移備份
```bash
# 直接對 repo 操作，不需連 DB
pgbackrest --stanza=main --repo=1 info
```

### 8.13 Manifest（備份清單）
每個備份都有 `backup.manifest`，記錄每個檔案的 checksum、大小、權限。`verify` 指令用它做完整性檢查。

### 8.14 SFTP Repo（備到遠端 SSH 主機，2.34+）
```ini
repo1-type=sftp
repo1-sftp-host=backup.example.com
repo1-sftp-host-user=pgbackup
repo1-path=/backups
repo1-sftp-private-key-file=/home/postgres/.ssh/id_rsa
```

---

## 9. 到期與保留策略

pgBackRest 會在**每次備份後自動 expire（刪除過期備份）**，也可手動觸發。

```ini
[global]
repo1-retention-full=2        # 只留 2 份 full（連帶刪掉相依的 diff/incr 與 WAL）
repo1-retention-diff=6        # 留 6 份 diff
repo1-retention-archive=2     # WAL 只留最近 2 份 full 需要的（archive 到期）
repo1-retention-archive-type=full   # WAL 到期以 full 為基準（也可 diff/incr）
```

### 按時間保留（2.42+）
```ini
repo1-retention-full-type=time
repo1-retention-full=30        # 保留 30 天內的 full
```

### 手動 expire
```bash
pgbackrest --stanza=main expire
```

> 💡 **重點觀念**：刪掉一份 full，會連帶刪掉依附它的所有 diff/incr 和用不到的 WAL。所以 retention 是「以 full 為單位」在思考。

---

## 10. 驗證與監控

### verify — 檢查備份完整性
```bash
# 驗證 repo 裡所有備份與 WAL 的 checksum 是否正確
pgbackrest --stanza=main verify
```
這會實際讀取每個檔案、比對 manifest 裡的 checksum，抓出靜默損毀 (bit rot)。**建議定期跑**。

### info — 查狀態（可輸出 JSON 給監控系統）
```bash
pgbackrest --stanza=main --output=json info
```
把 JSON 丟給 Prometheus exporter / 監控腳本，判斷：
- 最後一次備份時間（太久沒備份就告警）
- WAL archive min/max（歸檔有沒有斷）
- backup status 是否 ok

### 監控要盯的指標
| 指標 | 為什麼重要 |
|------|-----------|
| 最後 full/incr 備份時間 | 備份是否照排程進行 |
| WAL archive 是否連續 | 斷了就不能 PITR |
| repo 空間使用 | 別讓 repo 塞爆 |
| verify 結果 | 抓靜默損毀 |
| archive-push 佇列長度 | async 歸檔跟不跟得上寫入 |

---

## 11. 雲端儲存

### S3 / MinIO
```ini
[global]
repo1-type=s3
repo1-s3-bucket=pgbackup
repo1-s3-endpoint=s3.amazonaws.com     # MinIO 就填你的 endpoint
repo1-s3-region=us-east-1
repo1-s3-key=<ACCESS_KEY>              # 建議用環境變數
repo1-s3-key-secret=<SECRET_KEY>
repo1-path=/main-backup

# MinIO / 自架 S3 常需要：
repo1-s3-uri-style=path                # MinIO 用 path style
repo1-storage-verify-tls=n             # 自簽憑證時關掉 TLS 驗證（測試用）
```

> 你們專案有 `minio.yaml`，pgBackRest 可以直接把 MinIO 當 S3 repo 用，設 `repo1-s3-endpoint` 指向 MinIO service 即可。

### Azure Blob
```ini
repo1-type=azure
repo1-azure-account=<account>
repo1-azure-key=<key>
repo1-azure-container=pgbackup
```

### Google Cloud Storage
```ini
repo1-type=gcs
repo1-gcs-bucket=pgbackup
repo1-gcs-key=/path/to/service-account.json
```

---

## 12. 指令速查表

```bash
# ── 初始化 ──
pgbackrest --stanza=main stanza-create      # 建立 stanza
pgbackrest --stanza=main stanza-upgrade     # PG 大版本升級後執行
pgbackrest --stanza=main stanza-delete      # 刪除 stanza
pgbackrest --stanza=main check              # 驗證設定 + WAL 歸檔

# ── 備份 ──
pgbackrest --stanza=main --type=full backup
pgbackrest --stanza=main --type=diff backup
pgbackrest --stanza=main --type=incr backup   # (預設)

# ── 還原 ──
pgbackrest --stanza=main restore                       # 最新
pgbackrest --stanza=main --delta restore               # 只還差異
pgbackrest --stanza=main --type=time \
  --target="2024-01-15 18:00:00" restore               # PITR
pgbackrest --stanza=main --set=20240115-120000F restore # 指定備份

# ── 管理/監控 ──
pgbackrest --stanza=main info                # 列出所有備份
pgbackrest --stanza=main --output=json info  # JSON 給監控
pgbackrest --stanza=main verify              # 完整性驗證
pgbackrest --stanza=main expire              # 手動清過期
pgbackrest --stanza=main archive-push %p     # (由 archive_command 呼叫)
pgbackrest --stanza=main archive-get %f %p   # (由 restore_command 呼叫)
```

---

## 13. 搭配 Patroni / K8s

你們是 Patroni + K8s 環境，pgBackRest 有幾個整合重點。

### Patroni 直接支援 pgBackRest

Patroni 可以用 pgBackRest 做兩件事：**日常建立 replica / 歸檔 WAL**，以及**災難還原 (bootstrap 從備份還原)**。這兩者的觸發時機完全不同，一定要分清楚。

#### 完整設定範例

```yaml
bootstrap:
  method: pgbackrest
  pgbackrest:
    command: pgbackrest --stanza=main --delta restore
    keep_existing_recovery_conf: true
    no_params: true

postgresql:
  # 讓新 replica 用 pgBackRest 而非 pg_basebackup 建立
  create_replica_methods:
    - pgbackrest
    - basebackup
  pgbackrest:
    command: pgbackrest --stanza=main --delta restore
    keep_data: true
    no_leader: true      # Patroni 4 起改名；舊名 no_master 會被當成參數傳給 pgbackrest 而失敗
    no_params: true
  # WAL 歸檔
  recovery_conf:
    restore_command: pgbackrest --stanza=main archive-get %f "%p"
  parameters:
    archive_mode: 'on'
    archive_command: 'pgbackrest --stanza=main archive-push %p'
```

#### 逐段解釋 `postgresql:` 這段在做什麼

這段管的是**日常運作**——怎麼建 replica、怎麼歸檔/取回 WAL。**從第一次部署就該放**，因為是持續運作的機制。

**`create_replica_methods`**
```yaml
create_replica_methods:
  - pgbackrest
  - basebackup
```
當 Patroni 要建立/重建一個 replica 時，用什麼方法拉資料。這是**有順序的清單**：先試 `pgbackrest`，失敗才 fallback 到 `basebackup`。
- `pgbackrest` → 從備份庫 (repo) restore，速度快、對 primary 負載低（資料從 repo 拉，不是從 primary 硬拉）。
- `basebackup` → Patroni 內建，直接 `pg_basebackup` 從 primary 複製，是 repo 不可用時的保底。

每個方法名稱會對應到下面同名的一段設定。

**`pgbackrest:`（這個方法的細節）**
```yaml
pgbackrest:
  command: pgbackrest --stanza=main --delta restore
  keep_data: true
  no_leader: true
  no_params: true
```
| 欄位 | 意思 |
|------|------|
| `command` | 真正要跑的指令：用 stanza `main` 把備份 restore 到新節點。`--delta` = 只還原有差異的檔案，加速。 |
| `keep_data: true` | 還原前**不要先清空資料目錄**，搭配 `--delta` 只覆蓋不一致的檔案，不用整個砍掉重來。 |
| `no_leader: true` | （Patroni 3 以前叫 `no_master`）這方法**不需要 primary 在線上**也能執行（資料從 repo 拉）。這正是它比 basebackup 好的地方——primary 掛了也能重建 replica。 |
| `no_params: true` | 叫 Patroni **不要自動附加它預設的一堆參數**，完全以你 `command` 裡寫的為準，避免衝突。 |

**`recovery_conf` → `restore_command`**
```yaml
recovery_conf:
  restore_command: pgbackrest --stanza=main archive-get %f "%p"
```
replica 在追資料 / 還原時，**缺哪個 WAL 檔就用這個指令去備份庫抓回來**。`archive-get` 是 `archive-push` 的反向操作；`%f` = 需要的 WAL 檔名，`%p` = 要放到的本地路徑。PITR 和 replica 追進度都靠這個。

**`parameters`（寫進 postgresql.conf）**
```yaml
parameters:
  archive_mode: 'on'
  archive_command: 'pgbackrest --stanza=main archive-push %p'
```
| 參數 | 意思 |
|------|------|
| `archive_mode: 'on'` | 開啟 WAL 歸檔。開了之後每寫滿一個 WAL 段就呼叫 `archive_command`。 |
| `archive_command` | 每個 WAL 段產生後，`archive-push` 把它**推送到備份庫**。這是「連續 WAL 歸檔」的核心，沒有它就不能做增量備份和 PITR。 |

#### 三個指令的關係（一張圖看懂）

```
             ┌─────────── PostgreSQL 運作中 ───────────┐
             │                                          │
  archive_command                              restore_command
  (archive-push)                                (archive-get)
             │  WAL 段產生就推出去          缺 WAL 時抓回來 │
             ▼                                          ▲
        ┌──────────────── 備份庫 repo ────────────────┐
        │  (本地 / MinIO / S3，存 full/incr 備份 + WAL) │
        └──────────────────────────────────────────────┘
             ▲
    create_replica_methods: pgbackrest
        command: ...restore
    (建新 replica 時，從 repo 拉整份資料)
```
- **`archive_command`（archive-push）**：平時，WAL 一直往 repo 推。
- **`restore_command`（archive-get）**：需要某個 WAL 時，從 repo 拉回來。
- **`create_replica_methods` 的 restore**：建新節點時，從 repo 拉整份基底資料。

三個合起來，就是「持續備份 + 隨時能重建節點 + 能 PITR」的完整閉環。

---

### ⚠️ 重要：`bootstrap` 段第一次部署要不要填？

這是最容易踩坑的地方。**`bootstrap` 段只在「叢集第一次初始化」（DCS 完全乾淨）時才會跑一次**，之後 pod 重啟、換 leader 都不會再跑。`bootstrap.method` 決定第一次初始化時怎麼生資料：
- **`initdb`（預設）** → 建立一個**全新的空資料庫**
- **`pgbackrest`** → 不建空庫，改成**從既有 pgBackRest 備份還原**出來

#### 情境 A：全新叢集、手上沒有任何備份（最常見的「第一次部署」）

**不要**用 `method: pgbackrest`——你根本還沒有備份可還原，Patroni 會去跑 restore 然後失敗。第一次部署應該用 `initdb`：

```yaml
bootstrap:
  method: initdb          # ← 用 initdb 建空庫（或直接省略，這是預設）
  initdb:
    - encoding: UTF8
    - data-checksums

postgresql:
  # create_replica_methods / pgbackrest / archive_command 照上面正常填
  ...
```

- ✅ `create_replica_methods`、`postgresql.pgbackrest`、`archive_command` → **從第一次部署就填**，這些是日常運作用的，對全新叢集無害。
- ❌ `bootstrap.method: pgbackrest` → **第一次全新部署不要填**，它是災難還原 / 從備份複製叢集才用的。

> **雞生蛋問題**：`archive_command` 一開機就生效，但這時 stanza 還沒建，WAL 歸檔會一直失敗刷 error。標準流程：部署（initdb）→ 進 pod 跑 `pgbackrest --stanza=main stanza-create` → `check` 確認歸檔通了 → 做第一次 full backup。Spilo image 通常會用環境變數自動處理這步。

#### 情境 B：想從既有備份還原/複製出一個叢集（DR、搬遷、複製環境）

這時候才用 `bootstrap.method: pgbackrest`，意思是「這叢集第一次啟動時不要 initdb，去 pgBackRest 把備份 restore 回來」。這是給**全新部署一個要從備份長出來的叢集**用的。

> **為什麼平時不能一直放著 `method: pgbackrest`？** 萬一哪天 DCS 被清掉（或叢集全滅重建），Patroni 一看 DCS 空的、method 又是 pgbackrest，就會**自動去 restore 舊備份，蓋掉你現在的新資料**。很危險，所以正常運作時要維持 `initdb`。

---

### 部署後要做「備份還原」時，需要改設定檔嗎？

分兩種還原，答案完全不同：

| 你要做的事 | 要改設定嗎 | 怎麼做 |
|-----------|----------|--------|
| replica 壞了重建 | ❌ 不用 | Patroni 自動用 `create_replica_methods`，全自動 |
| 加新的 replica 節點 | ❌ 不用 | 同上，自動 |
| 整叢集 PITR 回到某時間點 | ✅ 臨時改，還原完改回 | 見下方步驟 |
| 從備份複製一個**新的**測試叢集 | ✅ 但那是新叢集的設定 | 新叢集直接用情境 B 部署 |

**單一 replica 重建**靠日常設定就自動完成，不用動任何檔案。但**整叢集 PITR**沒辦法自動，因為 `bootstrap` 只在 DCS 乾淨時才跑，現在叢集在跑、DCS 有資料，Patroni 不會理會 bootstrap。所以整叢集 PITR 要「打掉重新 bootstrap」：

#### 整叢集 PITR Runbook

1. **停掉 Patroni**（scale down 到 0，或停 service）
2. **清掉 DCS 裡的叢集狀態**（`patronictl remove <cluster>`，或砍掉對應的 K8s configmap/endpoint）
3. **臨時改 `bootstrap` 段**，加上 PITR 目標：
   ```yaml
   bootstrap:
     method: pgbackrest
     pgbackrest:
       command: >
         pgbackrest --stanza=main
         --type=time --target="2026-07-11 15:00:00"
         --delta restore
       no_params: true
   ```
4. **重新啟動** → DCS 乾淨了，Patroni 會跑 bootstrap，用 pgBackRest 還原到那個時間點
5. 還原成功、確認資料正確後，**把 `bootstrap.method` 改回 `initdb`**（或移除），避免下次不小心又觸發還原

### K8s 佈署重點
- **設定檔**：用 ConfigMap 掛 `pgbackrest.conf`（類似你們現在的 `patroni-config-cm.yaml`）。
- **加密/S3 金鑰**：用 Secret + 環境變數 `PGBACKREST_REPO1_CIPHER_PASS`、`PGBACKREST_REPO1_S3_KEY` 帶入。
- **repo 儲存**：本地用 PVC，或直接用 MinIO（你們已有 `minio.yaml`）當 S3 repo。
- **定期備份**：用 K8s `CronJob` 跑 `pgbackrest backup`（見下一節），或用 Spilo image 內建的 cron。
- **Spilo image 已內建 pgBackRest**，可透過環境變數啟用（`USE_PGBACKREST` 之類，視 image 而定）。

### 從 Barman 遷移到 pgBackRest 的建議
1. 先讓兩者並存（archive_command 只能設一個，可用包裝腳本同時推到兩邊，或先切 WAL 歸檔）。
2. 在測試環境驗證 pgBackRest 的 stanza-create + check + 一次 full + restore 全流程。
3. 確認 PITR 能還原後，再把 primary 的 `archive_command` 切成 pgBackRest。
4. 保留 Barman 一段時間當雙保險，再退役。

---

## 14. 排程與最佳實踐

### Cron 排程範例（傳統主機）
```cron
# 每週日 01:00 做 full
0 1 * * 0 postgres pgbackrest --stanza=main --type=full backup

# 週一到週六 01:00 做 incr
0 1 * * 1-6 postgres pgbackrest --stanza=main --type=incr backup

# 每天 03:00 verify（完整性檢查）
0 3 * * * postgres pgbackrest --stanza=main verify
```

### ⚠️ 先搞懂：什麼該用 Cron，什麼不該

| 動作 | 觸發方式 | 為什麼 |
|------|---------|--------|
| Full / Diff / Incr 備份 | **CronJob（定時）** | 這是「定時快照」，本來就該排程 |
| WAL 歸檔 | **`archive_command`（事件驅動，不是 cron）** | PostgreSQL 每寫滿一個 WAL 段就**自動**呼叫，是持續即時的，用 cron 反而錯 |

**WAL 不需要、也不該用 cron。** 它由 PostgreSQL 在每個 WAL 段產生時自動 push（見第 5、13 節的 `archive_command`）。你只要把 `archive_mode=on` + `archive_command` 設好，WAL 就會源源不斷進 repo。

#### 如果不開 WAL 歸檔（archive_mode=off）會怎樣？

| 失去的能力 | 說明 |
|-----------|------|
| ❌ 沒有 PITR | 只能還原到「某次備份的當下」，不能還原到任意時間點 |
| ❌ 增量/差異備份不可靠 | 還原時需要備份之間的 WAL 才能達到一致狀態，沒 WAL 會有資料 gap |
| ❌ replica 追不上 | `restore_command`(archive-get) 沒東西可拿，primary 掛了就補不了洞 |
| ⚠️ 資料遺失視窗 (RPO) 暴增 | 每天 1 次 full 又沒 WAL → crash 最多丟「一整天」；有 WAL → 最多丟幾秒~幾分 |

> **結論**：沒有 WAL 歸檔，備份就退化成「每日全備快照」，RPO 從幾秒暴增到一整天，且完全沒有 PITR。archive_command 一定要開，而且跟 cron 無關。

### K8s CronJob 範例（Full / Diff / Incr 三種）

三個 CronJob 各排一種備份類型。差別只在 `--type` 和 `schedule`：

```yaml
# ── 全量 Full：每週日 01:00 ──
apiVersion: batch/v1
kind: CronJob
metadata:
  name: pgbackrest-full
spec:
  schedule: "0 1 * * 0"          # 週日 01:00
  concurrencyPolicy: Forbid      # 上一次還沒跑完就不要疊上去
  jobTemplate:
    spec:
      backoffLimit: 1
      template:
        spec:
          restartPolicy: OnFailure
          containers:
            - name: pgbackrest
              image: your-pgbackrest-image   # 內含 pgbackrest（見下方 Dockerfile 章節）
              command: ["pgbackrest", "--stanza=main", "--type=full", "backup"]
              volumeMounts:
                - { name: pgbackrest-conf, mountPath: /etc/pgbackrest }
          volumes:
            - name: pgbackrest-conf
              configMap: { name: pgbackrest-config }
---
# ── 差異 Diff：每週三 01:00（一個中繼加速點）──
apiVersion: batch/v1
kind: CronJob
metadata:
  name: pgbackrest-diff
spec:
  schedule: "0 1 * * 3"          # 週三 01:00
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      backoffLimit: 1
      template:
        spec:
          restartPolicy: OnFailure
          containers:
            - name: pgbackrest
              image: your-pgbackrest-image
              command: ["pgbackrest", "--stanza=main", "--type=diff", "backup"]
              volumeMounts:
                - { name: pgbackrest-conf, mountPath: /etc/pgbackrest }
          volumes:
            - name: pgbackrest-conf
              configMap: { name: pgbackrest-config }
---
# ── 增量 Incr：每天 01:00（週日/週三會被上面覆蓋，或改成 1,2,4,5,6）──
apiVersion: batch/v1
kind: CronJob
metadata:
  name: pgbackrest-incr
spec:
  schedule: "0 1 * * 1,2,4,5,6"  # 週一二四五六 01:00
  concurrencyPolicy: Forbid
  jobTemplate:
    spec:
      backoffLimit: 1
      template:
        spec:
          restartPolicy: OnFailure
          containers:
            - name: pgbackrest
              image: your-pgbackrest-image
              command: ["pgbackrest", "--stanza=main", "--type=incr", "backup"]
              volumeMounts:
                - { name: pgbackrest-conf, mountPath: /etc/pgbackrest }
          volumes:
            - name: pgbackrest-conf
              configMap: { name: pgbackrest-config }
```

> **這樣排出來的一週策略**：週日 full → 週一二 incr → 週三 diff → 週四五六 incr。`concurrencyPolicy: Forbid` 確保備份不會互相重疊。
>
> **注意**：CronJob 的 pod 要能連到 PostgreSQL（設好 `pg1-host` 指向 Patroni 的 primary service）並掛到同一個 repo（PVC 或 S3/MinIO）。若 repo 是本地 PVC，CronJob 要和 DB pod 掛同一個 volume；用 MinIO/S3 當 repo 則沒這限制，最單純。

### Dockerfile：怎麼裝 pgBackRest

你們現在的 `Dockerfile` 是 `postgres:17` + patroni + barman。要加 pgBackRest 只需在 `apt-get install` 那段補一個套件：

```dockerfile
FROM postgres:17

RUN export DEBIAN_FRONTEND=noninteractive \
    && apt-get update -y \
    # ...（你們原本 patroni 那串）... \
    # 原本裝 barman 的地方，順手把 pgbackrest 一起裝
    && apt-get install -y barman barman-cli barman-cli-cloud \
    && apt-get install -y pgbackrest \
    && ...
```

**最小改動版**（只加一行）：在你們原本這行

```dockerfile
&& apt-get install -y barman barman-cli barman-cli-cloud \
```

後面加一行：

```dockerfile
&& apt-get install -y pgbackrest \
```

`postgres:17` 官方 image 已經掛了 PGDG apt repo，所以 `apt-get install -y pgbackrest` 直接就能裝到最新版，不用另外加 repo。

**驗證版本**（build 完可在 container 內確認）：
```bash
pgbackrest version    # e.g. pgBackRest 2.5x
```

若要建立設定/log/spool 目錄與權限，可在 Dockerfile 補：
```dockerfile
RUN mkdir -p /etc/pgbackrest /var/log/pgbackrest /var/spool/pgbackrest \
    && chown -R postgres:postgres /etc/pgbackrest /var/log/pgbackrest /var/spool/pgbackrest
```

> `pgbackrest.conf` 本身建議用 **ConfigMap 掛進 `/etc/pgbackrest/`**（不要 bake 進 image），這樣改設定不用重 build。加密/S3 金鑰則用 Secret + 環境變數帶入。

### 最佳實踐清單 ✅
1. **每週 full + 每天 incr/diff**，兼顧空間與還原速度。
2. **開 `archive-async=y`**，高寫入負載時效能差很多。
3. **開 `backup-standby=y`**（有 replica 時），減輕 primary。
4. **多倉庫**：本地 repo1 + 雲端 repo2，符合 3-2-1 備份原則。
5. **加密**：repo 存到雲端一定要 `aes-256-cbc`。
6. **定期 `verify`**，抓靜默損毀。
7. **定期演練還原**（restore drill）——沒測過的備份等於沒有備份。
8. **監控最後備份時間 + WAL 連續性**，斷了要立刻告警。
9. **用 `zst` 壓縮**，速度與壓縮比最佳。
10. **retention 以 full 為單位思考**，別讓 WAL 無限增長。

---

## 附錄：一次跑通的完整流程（Quick Start）

```bash
# 1. 裝
sudo apt-get install -y pgbackrest

# 2. 設定 /etc/pgbackrest/pgbackrest.conf（見第4節最小範例）

# 3. postgresql.conf 設定 archive
#    archive_mode = on
#    archive_command = 'pgbackrest --stanza=main archive-push %p'
#    wal_level = replica
sudo systemctl restart postgresql

# 4. 建 stanza + 檢查
sudo -u postgres pgbackrest --stanza=main stanza-create
sudo -u postgres pgbackrest --stanza=main check

# 5. 第一次 full 備份
sudo -u postgres pgbackrest --stanza=main --type=full backup

# 6. 之後做增量
sudo -u postgres pgbackrest --stanza=main --type=incr backup

# 7. 查看
sudo -u postgres pgbackrest --stanza=main info

# 8. 還原（PITR 到某時間點）
sudo systemctl stop postgresql
sudo -u postgres pgbackrest --stanza=main \
  --type=time --target="2024-01-15 18:00:00" --delta restore
sudo systemctl start postgresql
```

---

## 參考連結
- 官方文件：https://pgbackrest.org/
- 使用手冊：https://pgbackrest.org/user-guide.html
- 設定參數：https://pgbackrest.org/configuration.html
- 指令參考：https://pgbackrest.org/command.html

---

> 📝 本文涵蓋 pgBackRest 全量/差異/增量備份、WAL 歸檔、PITR 還原、加密、壓縮、並行、多倉庫、雲端、驗證、到期、Patroni/K8s 整合等完整功能。搭配你們既有的 Patroni + MinIO 環境可直接落地。
