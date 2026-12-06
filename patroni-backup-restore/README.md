# Patroni 備份與復原平台

| 目錄 | 內容 |
|---|---|
| `app/`、`Dockerfile` | **pitr-console** 網頁主控台（image `pitr-console`） |
| `patroni-image/` | Patroni + PostgreSQL 18 + pgBackRest image，含原地復原用的腳本（image `patroni-pgbackrest`） |
| `deploy/helm/` | Helm chart：`patroni-cluster`（一個 release 一個叢集）、`pitr-console` |
| `deploy/k8s/` | 同樣內容的純 manifest |
| `lab/` | docker compose 實驗環境 |


用網頁做兩件事，不需要登入 K8s 或主機改設定：

1. **檢視備份狀況**：叢集節點、pgBackRest 備份清單、WAL 歸檔，以及目前可以還原的時間區間。
2. **時間點復原（PITR）**：選一個時間點按下確認，系統透過 Patroni 把 PostgreSQL 叢集**原地**還原到那個時間點。失敗時自動放回原資料。
   預設要**雙人覆核**：一人申請、另一人核准後才會執行；緊急時，有緊急權限的人可以單人執行，事後必須覆核。

技術：Python Flask + Bootstrap 5（畫面沿用 cdc-console 的風格）、PostgreSQL 18、Patroni 4、pgBackRest 2.60、S3 repo。
支援 docker compose 和 Kubernetes（manifest 或 Helm chart），都實際跑過還原與失敗回復。

**一個主控台管多個叢集**：同一個 namespace（或同一台 docker 主機）上的 Patroni 叢集會自動被找到，頁首下拉選單切換。

```
瀏覽器 ──▶ pitr-console ──exec──▶ 每個 Patroni 節點（docker exec / kubectl exec）
                                     ├─ patronictl / curl :8008      叢集狀態、清 DCS
                                     ├─ pgbackrest info / backup     備份
                                     └─ pitr.hold / pitr.request     停止、還原
```

## 1. 原地復原怎麼做到的

repo 原本的做法（`docs/pgBackRest_完整備份教學.md` 13 節）要人工 scale down、清 DCS、改 `bootstrap` 設定、重啟、再改回來。這裡把這些步驟改成固定在 image 裡的機制，由網頁觸發：

| 檔案（在每個節點的資料 volume 上，資料目錄外面） | 作用 |
|---|---|
| `pitr.hold` | 存在時，entrypoint 不啟動 Patroni，但容器 / pod 繼續活著，所以 exec 還能用 |
| `pitr.request` | 存在時，Patroni 用 `bootstrap.method: pitr`（pgBackRest restore）；不存在時用 `initdb` |

平常沒有 `pitr.request`，bootstrap 就是 `initdb`，所以不會有「DCS 被清掉就自動還原舊備份」的風險（文件 13 節提到的那個坑）。

作業步驟（作業頁會即時顯示每一步和 log）：

| # | 步驟 | 做什麼 |
|---|---|---|
| 1 | 檢查 | 節點都連得到、repo 有備份、沒有殘留的復原請求 |
| 2 | 停止 Replica | 先停 replica，避免停 leader 時觸發 failover |
| 3 | 停止 Leader | 寫 `pitr.hold`，送 SIGTERM 給 Patroni，等 PostgreSQL 停止 |
| 4 | 清除 DCS | `patronictl remove`，下次啟動才會走 bootstrap |
| 5 | 準備 | 資料目錄改名成 `data.before-pitr-<作業編號>`（回復用），寫入 `pitr.request` |
| 6 | 還原 | 刪掉 `pitr.hold` → Patroni bootstrap → `pgbackrest restore --type=time --target=... --target-action=promote` → PostgreSQL 重播 WAL 到目標並 promote |
| 7 | 驗證 | `pg_is_in_recovery() = false` |
| 8 | 完整備份 | 新 timeline 的第一份 full，讓 replica 能從 repo 重建 |
| 9 | 重建 Replica | 清空 replica 資料目錄並放行，Patroni 用 pgBackRest（失敗退回 pg_basebackup）重建，等到 streaming |
| 10 | 清理 | 刪 `pitr.request`；依選項刪除或保留舊資料目錄 |

**失敗時**（第 2–7 步任何一步）：舊資料目錄放回去，先啟動原 leader，再啟動 replica，叢集回到復原前的狀態。PostgreSQL / Patroni 的 FATAL 訊息會抓進作業紀錄，例如目標時間的 WAL 還沒歸檔時會顯示 `recovery ended before configured recovery target was reached`。第 8、9 步失敗只會標成警告，因為新 leader 已經在服務了。

還原目標有三種：

- **指定時間點**：`--type=time`
- **最新狀態**：重播全部已歸檔的 WAL
- **備份完成時點**：`--type=immediate --set=<備份>`

表單會擋掉早於最舊備份完成時間、或晚於最後一次 WAL 歸檔時間（`pg_stat_archiver`）的目標。

## 2. 多叢集

主控台從節點的 label 找叢集，不需要事先設定叢集清單：

| 環境 | 哪些是節點 | 叢集名稱從哪來 |
|---|---|---|
| Kubernetes | 符合 `PITR_K8S_SELECTOR`（預設 `application=patroni`）的 pod | `cluster-name` label 的值 |
| docker | 帶 `pitr.cluster` label 的容器 | 該 label 的值 |

- 每個叢集的 Patroni scope 和 pgBackRest stanza 從節點自己的環境變數（`PATRONI_SCOPE`、`PGBACKREST_STANZA`）讀，主控台不用另外設定。
- 每個叢集同時最多一個復原作業；A 叢集在復原時，B 叢集照常可以操作。
- 作業紀錄有叢集欄位；稽核紀錄的「對象」就是叢集名稱。
- 復原表單會帶著開啟時的叢集名稱。如果在其他分頁切換過叢集，送出會被擋下，不會復原到錯的叢集。
- 只想顯示部分叢集時，設 `PITR_CLUSTERS=orders,billing`。
- 帳號權限不分叢集：admin 可以復原所有叢集。
- 每個叢集要有自己的 repo 路徑（或 bucket）。patroni-cluster chart 預設用 `/<叢集名稱>`。

## 3. 實驗環境（docker compose）

```bash
cd lab
docker-compose up -d --build      # etcd + 兩個 Patroni 叢集 (PG18 + pgBackRest) + S3 + 主控台
./seed.sh                         # patronidemo：第一次 full 備份 + 每 5 秒寫一筆的 pitr_demo 表
CLUSTER=orders ./seed.sh          # 第二個叢集 orders 也一樣
open http://localhost:8080        # admin / admin；其他 lab 帳號密碼是 <帳號>-lab-pass
./seed.sh rows                    # 看最近的資料
TYPE=incr ./seed.sh backup        # 再做一次備份
```

- `patronidemo`：pg1–pg3，stanza `main`；`orders`：ord1–ord2，stanza `orders`。兩個叢集共用 etcd 和 S3，repo 路徑分開。
- Lab 帳號只在 SQLite 帳號表是空的時候匯入。既有環境更新程式不會重設密碼；若先前使用 `admin-lab-pass`，仍使用原密碼。

- S3 用 SeaweedFS，因為 MinIO 已經不再公開發布 Docker image（docker.io 和 quay.io 都拉不到）。pgBackRest 只認 S3 協定，`PGBACKREST_REPO1_*` 設定換成 MinIO 也一樣。
- pgBackRest 只用 HTTPS 連 S3，所以 compose 會產生自簽憑證（`certs` 服務），並設 `PGBACKREST_REPO1_STORAGE_VERIFY_TLS=n`。

## 4. Kubernetes：Helm chart（建議）

`deploy/helm/` 有兩個 chart：

| chart | 內容 |
|---|---|
| `patroni-cluster` | **一個 release 就是一個叢集**：StatefulSet、primary / replica Service、RBAC、密碼 Secret、pgBackRest S3 設定、每日備份 CronJob |
| `pitr-console` | 主控台：Deployment（固定 1 個副本）、RBAC、PVC（稽核紀錄）、帳號 Secret、Service / Ingress、`helm test` |

```bash
docker build -t <registry>/patroni-pgbackrest:18 patroni-image
docker build -t <registry>/pitr-console:1.1.0 .

# 每個叢集一個 release（release 名稱就是叢集名稱）
helm install orders  deploy/helm/patroni-cluster -f orders.yaml
helm install billing deploy/helm/patroni-cluster -f billing.yaml
kubectl exec orders-0 -- pgbackrest --type=full backup       # 第一次備份（之後由 CronJob 做）

# 一個主控台
helm install pitr-console deploy/helm/pitr-console -f console.yaml
helm test pitr-console
```

`orders.yaml` 範例：

```yaml
replicas: 3
image: { repository: registry.example.com/patroni-pgbackrest, tag: "18" }
storage: { size: 100Gi, storageClass: fast-ssd }
pgbackrest:
  repo:
    s3: { endpoint: minio.storage.svc, port: 9000, existingSecret: orders-s3 }   # 或 key / keySecret
backup: { schedule: "0 1 * * *", timeZone: Asia/Taipei }
```

`console.yaml` 範例：

```yaml
image: { repository: registry.example.com/pitr-console }
envLabel: PROD
bootstrapAdmin: { name: admin }   # 第一個管理員；密碼自動產生並存在 Secret，見 helm install 的 NOTES
selfSignup: true                  # 開放註冊（需 admin 啟用）
ingress:
  enabled: true
  className: nginx
  hosts: [{ host: pitr.example.com, paths: [{ path: /, pathType: Prefix }] }]
  tls: [{ secretName: pitr-tls, hosts: [pitr.example.com] }]
```

- 密碼和 session 金鑰沒填會自動產生，`helm upgrade` 時沿用（用 `lookup` 讀回現有 Secret）。
- 帳號在網頁上管理，跟 Helm 無關。改主控台設定或換 image 會重啟 pod。**復原作業進行中不要 `helm upgrade` 主控台**，否則作業會被標成中斷。
- 主控台的 PVC 標了 `helm.sh/resource-policy: keep`，`helm uninstall` 後稽核紀錄還在。
- `helm uninstall` 叢集時，PVC 和 Patroni 的 configmap（`<name>-config`、`<name>-leader`…）會留著。要用同名重建時，兩者都要先刪掉。
- 主控台可以管別的 namespace 的叢集：設 `targetNamespace`，Role 會建在那個 namespace。
- 用本機 kind 實測過：裝 `orders`（2 節點）＋主控台，加上原本用 manifest 裝的 `patronidemo`。主控台兩個都找得到；手動觸發 CronJob 備份成功；`helm test` 通過；`orders` 時間點復原成功，pod 沒有重啟；`helm upgrade` 後密碼和金鑰不變。

## 5. Kubernetes：純 manifest

`deploy/k8s/patroni-pgbackrest.yaml` 是以 repo 根目錄的 `patroni_k8s.yaml` 為基礎改的（同樣叫 patronidemo，用 configmaps 當 DCS），改動如下：

- image 換成 `patroni-image/`（PG18 + Patroni 4 + pgBackRest + pitr 腳本），和 compose 用同一個 image。
- 拿掉 liveness probe：節點停在 hold 狀態時不能被 kubelet 重啟。readiness 失敗沒關係。
- 加上 pgBackRest 環境變數、S3 Secret，以及每天備份的 CronJob（週日 full，其他天 incr）。
- postgres-exporter sidecar 和 ServiceMonitor 沒有放進來，需要的話可以從原檔照搬。

```bash
docker build -t <registry>/patroni-pgbackrest:18 patroni-image
docker build -t <registry>/pitr-console:1.1.0 .
# 改 image、S3 endpoint、Secret 後：
kubectl apply -f deploy/k8s/patroni-pgbackrest.yaml
kubectl exec patronidemo-0 -- pgbackrest --stanza=main --type=full backup   # 第一次備份
kubectl apply -f deploy/k8s/console.yaml
kubectl port-forward svc/pitr-console 8080:8080
```

- 主控台的 ServiceAccount 只需要 `pods` get/list、`pods/exec` create、`pods/log` get。
- Deployment 必須維持 `replicas: 1`：作業在主控台的程序裡跑，狀態存在 SQLite（PVC）。
- 叢集裡的 MinIO 要開 TLS（pgBackRest 的限制），自簽憑證即可。
- 用 kind 驗證過：PITR 成功、強制失敗後自動回復成功，過程中 pod 都沒有重啟（RESTARTS 0）。

## 6. 帳號、權限、雙人覆核、稽核

### 帳號

帳號存在主控台的 SQLite 裡（跟稽核、作業紀錄放在同一個檔案），在網頁上管理，不用改檔案、也不用重新部署。

| 角色 | 可以做什麼 |
|---|---|
| `viewer` | 只能看。所有人都能看所有叢集，這個角色只是讓「只能看」的帳號也寫得出來 |
| `requester` | 申請復原、申請 PostgreSQL 帳號／權限變更。申請要經過**另一個人**核准才會執行 |
| `approver` | 核准或駁回別人的申請（復原、PostgreSQL 變更）；事後覆核緊急復原；可檢視 PostgreSQL 管理頁 |
| `admin` | 看稽核紀錄、刪除舊資料目錄、**管理主控台帳號、直接修改 PostgreSQL 帳號／角色／資料庫／權限（不需核准）、備份與還原主控台 SQLite** |
| `breakglass` | 緊急復原：不經核准立即執行，事後必須覆核 |

- 角色可以複選，也可以限定叢集範圍（「全部叢集」會包含日後新增的叢集）。看的權限不受限制（PostgreSQL 管理頁除外，見下方）。
- 帳號頁與平台帳號管理裡的角色標籤，滑鼠移過去或用 Tab 聚焦時會顯示該角色的說明。
- **任何人都不能核准自己的申請**，也不能覆核自己執行的緊急復原。

**帳號怎麼來**

| 方式 | 說明 |
|---|---|
| 自己註冊 | 登入頁的「註冊帳號」（`/register`）。註冊後是「待啟用」，沒有任何角色，不能登入；admin 在「平台帳號管理」審核，勾選角色和叢集後啟用。設 `PITR_SELF_SIGNUP=0` 可以關閉註冊 |
| admin 建立 | 「平台帳號管理」→「新增帳號」。系統產生一組臨時密碼，只顯示一次；使用者第一次登入必須改密碼 |
| 第一個管理員 | 帳號表是空的時候，用 `PITR_BOOTSTRAP_ADMIN` 和 `PITR_BOOTSTRAP_PASSWORD` 建立，預設 **`admin / admin`**，第一次登入必須改密碼。明確設空密碼則自動產生並印在 log；Helm chart 的密碼存在 Secret（見 NOTES）。既有帳號不受影響 |
| 從 1.1 / 1.2 升級 | 帳號表是空的時候，`PITR_USERS_FILE` 指到的舊 `users.txt` 會匯入一次，之後不再讀取 |

**平台帳號管理（admin）**：啟用、停用、改角色和叢集範圍、重設密碼（產生臨時密碼並登出對方所有裝置）、解除登入鎖定。

- **權限變更即時生效**：每次請求都從 SQLite 讀帳號，停用或改角色後，對方下一次點擊就生效。
- **防止把自己鎖在外面**：不能移除自己的 admin 角色或停用自己；最後一個啟用中的 admin 也不能被移除。
- **密碼規則**：至少 10 個字元、不能包含帳號名稱、至少 4 種不同字元。改密碼時會讓其他裝置上的登入失效。
- **登入失敗鎖定**：連續失敗 5 次鎖 5 分鐘，記在 SQLite 裡，主控台重啟不會歸零。admin 可以手動解鎖。
- **所有 admin 都忘記密碼時**：進容器執行 `python -m app reset-password <user> --admin`，會產生一組臨時密碼並確保該帳號是 admin。這個動作也會記進稽核紀錄。
  - K8s：`kubectl exec deploy/<主控台> -- python -m app reset-password ops --admin`

### 復原流程

```
requester 送出申請（必填原因，變更單號選填）
   └─ 待核准 ──→ approver 核准（輸入叢集名稱）──→ 重新檢查目標時間是否仍可還原 ──→ 立即執行
           ├──→ approver 駁回（必填原因）
           ├──→ 申請人取消
           └──→ 超過 PITR_APPROVAL_TTL_HOURS（預設 4 小時）自動逾期

breakglass 勾選「緊急執行」──→ 立即執行（作業標示「緊急」）──→ 結束後列入「待事後覆核」──→ 另一位 approver 覆核
```

- 同一個叢集同時只能有一筆待核准或執行中的作業，所以核准時不會撞到別的作業。
- 核准者有待處理的申請、或有緊急復原待覆核時，頁面上方會出現提示，作業紀錄也有對應的分頁。
- 申請人在作業頁等待時，頁面會自動偵測狀態變化（核准、駁回）並重新整理。

### 舊資料目錄

「舊資料目錄」頁列出各節點上復原時保留的 `data.before-pitr-<作業>`，以及 Patroni bootstrap 失敗時留下的目錄，會顯示大小和來源作業。

- 所有人都能看；只有該叢集的 `admin` 可以刪除。
- 叢集有作業在執行時不能刪，因為失敗回復時需要這些目錄。
- 刪除前會檢查目錄名稱格式，而且只能刪剛列出來的目錄，不能用來刪別的路徑。

### PostgreSQL 管理

側欄「PostgreSQL 管理」（`/postgres`）操作**目前選取的 Patroni 叢集**，與「平台帳號管理」的主控台帳號分開。依該叢集上的角色決定能做什麼，後端也會檢查：

| 角色（該叢集） | 在 PostgreSQL 管理頁 |
|---|---|
| `admin` | 直接執行變更（不需核准） |
| `requester` | 同樣的視窗，但按鈕是「送出申請」，必填原因、可填變更單號；**核准後才執行** |
| `approver` | 只能檢視，並在「變更申請」分頁審核他人的申請 |
| 其他 | 看不到這一頁 |

頁面先顯示清單，點按鈕才開啟操作視窗；每個視窗都會即時顯示**將執行的 SQL**（密碼以 `********` 顯示）。失敗時重開原視窗並保留非機密欄位，密碼需重新輸入。

- **帳號／角色**：建立 LOGIN 帳號與密碼、建立 NOLOGIN 角色、變更一般登入帳號密碼、授予／撤銷角色成員（`INHERIT TRUE, SET TRUE`，不授予 `ADMIN OPTION`）。每列有：
  - 「查看權限」：列出該角色在各資料庫、各 Schema 的權限，並標出來源（直接授權、繼承自哪個角色、PUBLIC），也列出預設權限（default privileges）。資料表與序列以「權限 數量/總數」表示，例如 `SELECT 3/3`。
  - 「設定存取權限」：開啟下面的「設定 Schema 存取」，並帶入這個角色。
- **設定 Schema 存取**（最常用）：選角色、資料庫、一或多個 Schema，再選等級：
  - 唯讀：`USAGE` + 資料表 `SELECT` + 序列 `SELECT`
  - 讀寫：唯讀 + 資料表 `INSERT / UPDATE / DELETE` + 序列 `USAGE`
  - 移除存取：撤銷此角色在這些 Schema 的直接授權（不動資料庫 `CONNECT`、PUBLIC 與繼承來的權限）
  - 預設勾選「之後新建的資料表與序列也套用」，會下 `ALTER DEFAULT PRIVILEGES FOR ROLE <建立者>`。建立者預設是各 Schema 的擁有者；如果資料表是 migration 帳號建的，要改選那個帳號。`GRANT ... ON ALL TABLES` 本身只涵蓋目前已存在的表。
  - 所有語句在同一個交易裡執行。
- **資料庫**：建立資料庫並指定一般角色為 owner；授予／撤銷 `CONNECT`、`CREATE`、`TEMPORARY`（資料庫層級，不含資料表讀寫）。
- **物件權限**：上方一排按鈕切換「資料庫 › Schema › 類型」，點了就換清單，不用開視窗。授權欄依接收者分組顯示，擁有者的全部權限合併成「全部（擁有者）」。每列「設定權限」只勾該物件；「批次設定權限」可在視窗內勾選多個物件（全選／全不選），整批在一個交易裡執行，任何一個物件被改名或刪除就整批不執行。支援 Schema 的 `USAGE / CREATE`、資料表／檢視表的 `SELECT / INSERT / UPDATE / DELETE / TRUNCATE / REFERENCES / TRIGGER / MAINTAIN`、Sequence 的 `USAGE / SELECT / UPDATE`，以及 Function／Procedure 的 `EXECUTE`；接收者可為一般角色或 `PUBLIC`，不授予轉授權能力。
- **變更申請**：requester 送出的申請列在這裡，按「審核申請」／「查看申請」開視窗看原因、變更單號與 SQL。
  - 核准者按「核准並執行」會立即在主節點執行；執行前依目前狀態**重新產生 SQL，與申請時不同就不執行**（例如物件已更名、Schema 擁有者已換人），申請標為失敗。
  - 駁回必填說明；申請人可以取消；超過 `PITR_APPROVAL_TTL_HOURS` 自動逾期。任何人都不能核准自己的申請。
  - 變更密碼／建立帳號的申請只存 SCRAM 驗證資料（不存明文），核准、駁回、取消或逾期後立即清除。
  - 核准者有待處理的申請時，側欄與頁面上方會提示。全部記入稽核紀錄。
- 物件清單支援欄位篩選與排序，儲存後保留範圍與篩選。函式與程序顯示完整參數簽章，授權時依物件 OID 與簽章核對，避免混淆同名多載；支援既有物件的大小寫、引號與中文名稱。可管理 `postgres` 資料庫內的使用者物件；範本資料庫、`pg_*` 與 `information_schema` 不開放修改。
- 「物件權限」只套用到所選既有物件；要涵蓋之後新建的物件請用「設定 Schema 存取」。資料庫 CONNECT、Schema USAGE、資料表及 Sequence 權限各自獨立。Function／Procedure 預設可能已授權 PUBLIC，撤銷某個角色的直接 EXECUTE 不代表它已失去執行權。[PostgreSQL 18 GRANT](https://www.postgresql.org/docs/18/sql-grant.html)
- 密碼先轉為 SCRAM-SHA-256 驗證資料，再透過 Docker／Kubernetes exec 的 **stdin** 傳入主節點；明文與驗證資料不放在 exec 命令參數、主控台 SQLite 或稽核紀錄。操作使用節點既有 postgres Unix socket 連線，不新增管理資料庫。
- admin 可授予／撤銷 `pg_monitor`、`pg_read_all_settings`、`pg_read_all_stats`、`pg_stat_scan_tables`；這些是整個 PG 叢集的監控權限，非單一 database。監控角色本身不可改密碼或當作其他角色的成員；一般帳號取得監控角色後仍可改密碼、撤銷成員資格。詳見 [PostgreSQL 18 預定義角色](https://www.postgresql.org/docs/18/predefined-roles.html)。
- 其他 PG 系統角色、高權限角色及其成員、Patroni 複寫／rewind 帳號僅供檢視，不提供超級使用者、刪除資料庫或任意 SQL 功能。一般名稱使用小寫英文字母、數字及底線，最多 63 字元。
- 待核准或執行中的復原會暫停該叢集 PG 修改；沒有可用主節點也不執行。瀏覽器需使用 HTTPS（LAB 可用 HTTP）。操作成功與未完成都會記入稽核，失敗頁不回傳原始 SQL／密碼。
- 撤銷直接授權後，使用者仍可能從 PUBLIC、其他角色或擁有者身分取得權限；要看某個角色實際能做什麼，用角色列的「查看權限」（不含資料欄層級權限與 RLS）。

### 表格篩選與排序

叢集備份、作業紀錄、稽核紀錄、帳號、舊目錄與 PostgreSQL 管理表格共用同一操作方式：點欄名排序，再點反向；旁邊漏斗可設定文字包含、選項、日期區間或數值範圍。上方條件標籤可移除單一條件或全部清除。

條件和排序保留在網址中，可加入書籤。日期以目前選取時區的完整日期為範圍（含迄日）；容量數值欄會標明 bytes／KiB。作業與稽核會先篩選完整 SQLite 資料，再分頁；每頁 20／50／100／200 筆，可輸入頁碼跳頁，超過最後一頁會自動調整。

清單頁以查閱資料和操作按鈕為主。平台新增／編輯帳號、變更／重設密碼、作業核准／駁回／覆核都在點擊後開啟視窗；時間點復原保留獨立流程頁。詳細稽核內容、長備註與作業日誌在可捲動視窗內閱讀；完成作業的步驟與少量說明可按按鈕展開。正常叢集的節點清單預設收起，異常時展開；錯誤與執行中狀態維持可見。

各頁頂部提供明顯的「**導覽**」按鈕，參考 `cdc-console` 的逐步框選方式，說明目前頁面的操作入口。按「上一步／下一步」或左右方向鍵移動，「結束導覽」或 Esc 關閉；不會自動跳出、不會代按操作按鈕，也不會送出任何備份、授權或復原請求。沒有權限或目前畫面看不到的項目會跳過，桌面、手機與中英文共用同一機制。詳細資訊以有邊框的「展開…／收合…」按鈕呈現，不靠小箭頭或不明顯的文字點擊。

左下角僅顯示帳號名稱與「查看帳號資訊」按鈕；角色與叢集範圍在帳號資訊頁查看，不攤開在側欄。

### 主控台 SQLite 備份與還原

admin 登入後，左側「**平台備份與還原**」（`/database`）：

- **下載 SQLite 備份**：使用 SQLite Backup API 產生一致的 `.db`，不用停止主控台。包含帳號、稽核、作業與核准紀錄，請把下載檔另外保存。
- **備份到 MinIO**：點按鈕開啟視窗，填 bucket、路徑與本次操作的 Access Key／Secret Key（臨時金鑰可另填 Session Token），按下備份。每次使用帶時間及隨機碼的新檔名，不覆蓋舊備份；關閉視窗會清空金鑰。
- **上傳並還原**：點「從電腦上傳」開啟視窗，選擇檔案並勾選確認。上限 64 MiB，必須是與目前資料結構相同的完整備份，並含有效的 admin 帳號。檢查失敗不會覆蓋現有資料。
- **從 MinIO 還原**：點「從 MinIO 選擇」開啟視窗 → 輸入 bucket、路徑及專用金鑰 →「列出備份」→ 選檔 → 勾選確認 →「從 MinIO 還原」。列出至多 200 筆可用檔案（掃描至多 1000 個物件），超過會提示縮小路徑；選取後若物件被更換，還原會拒絕並要求重新列出。由主控台建立的 MinIO 備份也會檢查 SHA-256。關閉視窗會清空金鑰、檔案選取及確認；傳輸期間需等結果回來後才能關閉。
- 有 PostgreSQL 復原作業或其他請求正在執行時，還原會被擋下；真正還原期間其他請求暫時回應 503，完成後可重新登入。健康檢查持續可用。
- 還原前自動保存 `PITR_DATA_DIR/pitr-console.before-restore.db`，只保留最近一份，可展開備份區的「詳細說明」下載後重新上傳。這份放在原磁碟，不能取代另外保存的備份。
- 帳號、密碼和歷史紀錄一起回到備份時間，所有登入都會失效。備份裡待核准的申請會取消、執行中的作業標成中斷，不會自動執行；需另外確認 PostgreSQL 實際狀態。
- 下載和還原會寫入稽核紀錄。備份後的新紀錄保存在還原前備份裡；還原後的資料庫則包含備份原有紀錄與本次還原事件。

這個功能只處理主控台 SQLite，不包含 PostgreSQL、pgBackRest repository、環境變數或 Kubernetes Secret。使用標準 SQLite 檔案，Docker 和 Kubernetes 共用同一實作，不需另外部署 Job 或服務。主控台無法啟動時，仍需停止主控台後從磁碟／PVC 離線還原，網頁無法處理這種情況。

#### MinIO 設定

MinIO 為選用功能，沿用既有 MinIO／S3 相容儲存，不改變主控台只使用 SQLite 的架構；備份仍由 admin 手動觸發，沒有排程。

```yaml
# pitr-console Helm values
proxyHops: 1   # 只有主控台僅能由一層可信任的 HTTPS ingress 存取時才設為 1
sqliteBackup:
  s3:
    endpoint: https://minio.example.com:9000
    region: us-east-1
    bucket: console-backups
    prefix: pitr-console/
    caConfigMap: ""  # 內部 CA：填含有 ca.crt 的 ConfigMap 名稱
```

- endpoint 固定在部署設定，網頁不能任意更改。bucket／路徑是可修改的預設值，實際存取範圍由 MinIO policy 限制。先建立 bucket，再用專用金鑰操作；可參考 [最小權限範例](deploy/minio-sqlite-policy.example.json)，修改裡面的 bucket 與 prefix。不上傳 MinIO root 帳密。
- 主控台連線 MinIO 強制 HTTPS 並驗證憑證，不提供略過驗證開關。內部 CA 可掛載檔案並設 `PITR_SQLITE_S3_CA_FILE`。Helm 的 `caConfigMap` 會掛到 `/etc/pitr-console-s3/ca.crt`。
- 瀏覽器也須透過 HTTPS 存取主控台；僅 `PITR_ENV_LABEL=LAB` 允許本機 HTTP 測試。TLS 終止在 ingress 時，可設 `PITR_PROXY_HOPS=1` 信任一層代理的 `X-Forwarded-Proto`；必須限制只能透過該代理存取主控台，預設不信任轉送標頭。
- 金鑰以 POST 傳入，只供本次請求使用，不寫入 SQLite、Cookie、localStorage 或應用程式日誌。列出後留在目前表單供選檔還原，備份／還原送出時或離開頁面時清空；伺服器不把金鑰回填進 HTML。代理／APM 也不要記錄請求本文或 SDK 除錯資訊。
- Lab 沿用 SeaweedFS 的 S3 相容 API：bucket `pitr-console`、路徑 `sqlite/`，專用 Access Key **`pitr-console`**、Secret Key **`pitr-console-lab-secret`**（僅限 lab）。主控台只掛載 CA 公開憑證，不掛載 S3 私鑰。
- Lab 的 SeaweedFS 設 `-volume.max=32`，讓 pgBackRest 與 SQLite bucket 各自配置 volume；這是可管理 volume 的數量，不會預先配置 32 個完整 volume 的磁碟空間。
- 舊 Lab 更新時，先讓 `certs` 重新執行以建立 `s3-ca` volume，以 `docker-compose up -d --no-deps s3` 更新 `s3` 載入新帳號與 volume 數量設定，再執行 `s3-init` 建立新 bucket，最後重建主控台。全新 `docker-compose up -d --build` 會自動處理。

PostgreSQL 復原仍由主控台背景執行緒處理：適合目前單副本、低流量需求。若未來要求主控台重啟或升級時復原仍持續，再考慮獨立 Kubernetes Job；單純改成 Job 並不會讓中斷流程自動安全重試。

驗證：安裝 `requirements.txt` 後，在 `patroni-backup-restore/` 執行 `python -m unittest discover -s tests -v`。測試使用暫存 SQLite，不連接實際 PostgreSQL 或 Docker。

### 介面偏好的自動檢查

作業與來源作業以「查看作業 #編號」按鈕開啟；平台帳號的編輯／審核留在清單內使用彈出表單，取消與儲存保留篩選、排序。稽核 JSON、長作業備註與完整日誌用「查看內容／查看日誌」開啟可捲動視窗。

在 `patroni-backup-restore/` 執行一次環境安裝，再跑完整檢查：

```bash
python -m pip install -r requirements-test.txt
python -m playwright install chromium
python tools/check_ui.py
```

若本機已安裝 Chrome，可省略 Chromium 安裝，以 `PITR_TEST_BROWSER_CHANNEL=chrome python tools/check_ui.py` 執行。測試會啟動臨時的本機 Flask 伺服器與 SQLite，模擬 PostgreSQL／舊目錄資料，不操作正式帳號或叢集。

- `tests/test_ui_contracts.py`：檢查各清單的操作文字與按鈕、表單位置、長內容視窗與權限，並用刻意違規的範例證明規則能攔下退步。
- `tests/e2e/test_ui.py`：以瀏覽器驗證實際邊框／底色、桌面與手機尺寸、取消不儲存、驗證錯誤保留輸入、儲存保留清單位置、重設確認及內容安全顯示。缺少瀏覽器或依賴會失敗，不會悄悄略過。
- GitHub Actions 的 `UI preferences` 工作流程在相關檔案 push／PR 時執行相同命令。規則來源為根目錄 `AGENTS.md`；新增頁面或操作時也要擴充測試案例。測試保護可明確定義的偏好，版面是否整潔仍需人工檢視。

PostgreSQL 物件授權另有真實 PG 18 整合測試，CI 使用獨立的 `postgres:18-alpine` service 執行。手動測試時，先準備可用 `docker exec -u postgres` 執行 psql 的**專用測試容器**，再執行：

```bash
PITR_PG_TEST_CONTAINER=專用測試容器名稱 python -m unittest discover -s tests/integration -v
```

整合測試建立隨機名稱的資料庫與角色並清除，實測所有支援權限的授予／撤銷、多載簽章、特殊名稱、PUBLIC 與物件變更後的拒絕行為；不要指定正式容器。

### 其他安全措施

- 所有表單都有 CSRF token，CSP 禁止 inline script。
- 稽核紀錄記錄：登入、登出、登入失敗、註冊、帳號建立、啟用、修改（含修改前後的角色）、重設密碼、改密碼、解鎖、申請、核准、駁回、取消、逾期、緊急復原、事後覆核、復原結果、刪除舊目錄。SQLite 用 trigger 擋住 UPDATE 和 DELETE，只能新增。
- 送出申請、核准都要輸入叢集名稱確認。
- 所有資料都在同一個 SQLite 檔案裡，不需要其他資料庫。

## 7. 設定（環境變數）

| 變數 | 預設 | 說明 |
|---|---|---|
| `PITR_EXECUTOR` | `docker` | `docker` 或 `k8s` |
| `PITR_DOCKER_LABEL` | `pitr.cluster` | docker：帶這個 label 的容器是節點，值是叢集名稱 |
| `PITR_K8S_NAMESPACE` | `default` | k8s：叢集所在的 namespace |
| `PITR_K8S_SELECTOR` | `application=patroni` | k8s：哪些 pod 是節點 |
| `PITR_K8S_CLUSTER_LABEL` | `cluster-name` | k8s：這個 label 的值是叢集名稱 |
| `PITR_K8S_CONTAINER` | 空 | k8s：exec 哪個 container。空白時用跟叢集同名的，沒有就用第一個 |
| `PITR_CLUSTERS` | 空 | 只顯示這些叢集（逗號分隔），空白表示全部 |
| `PITR_APPROVAL_TTL_HOURS` | `4` | 復原申請沒人核准時，幾小時後逾期 |
| `PITR_STANZA` | `main` | 節點沒有 `PGBACKREST_STANZA` 環境變數時用的 stanza |
| `PITR_BOOTSTRAP_ADMIN` / `PITR_BOOTSTRAP_PASSWORD` | `admin` / `admin` | 第一個管理員，只在帳號表是空的時候使用；首次登入改密碼，明確設空密碼則自動產生 |
| `PITR_SELF_SIGNUP` | `1` | 開放註冊（`0` 關閉） |
| `PITR_USERS_FILE` | 空 | 升級用：帳號表是空的時候匯入一次舊的 `users.txt` |
| `PITR_SECRET_KEY` | 隨機 | session 簽章金鑰。沒設的話，主控台重啟後所有人要重新登入 |
| `PITR_DATA_DIR` | `./var` | SQLite（稽核、作業） |
| `PITR_SQLITE_S3_ENDPOINT` | 空 | 選用 MinIO／S3 HTTPS 位址，空白停用 |
| `PITR_SQLITE_S3_REGION` | `us-east-1` | S3 簽章使用的 region |
| `PITR_SQLITE_S3_BUCKET` / `PITR_SQLITE_S3_PREFIX` | 空 / `pitr-console/` | 網頁 bucket／路徑預設值 |
| `PITR_SQLITE_S3_CA_FILE` | 空 | 內部 CA 檔案路徑；空白使用標準信任清單 |
| `PITR_PROXY_HOPS` | `0` | 信任幾層代理的 HTTPS 標頭；只限不可繞過的可信任代理 |
| `PITR_TZ` | `Asia/Taipei` | 預設時區（每個人可以在左下角切換） |
| `PITR_ENV_LABEL` | 空 | 頁首的環境標籤，`PROD` 會顯示紅色 |
| `PITR_RESTORE_TIMEOUT` / `PITR_BACKUP_TIMEOUT` / `PITR_REPLICA_TIMEOUT` | 3600 / 7200 / 3600 | 秒 |
| `PITR_NODE_*` | 對應 image 的路徑 | 節點上的 volume、資料目錄、patroni.yml、socket |

## 8. 注意事項

- 復原期間**整個叢集停止服務**。lab 的資料量（23 MB）大約停 12 秒、整個作業 35 秒；正式環境主要取決於備份還原和 WAL 重播的時間。
- 還原後 timeline 會加 1。目標時間是沿著目前的歷史線往回找；如果某段時間在被捨棄的舊 timeline 上，就找不回來。
- 舊資料目錄如果勾選保留，會一直留在原節點（`data.before-pitr-N`），需要定期清理。
- 主控台在作業中途重啟的話，作業會標成「中斷」。這時請到「叢集與備份」看哪些節點還是「暫停中」，用 `rm /home/postgres/pgdata/pitr.hold`（以及必要時刪掉 `pitr.request`）人工處理。
- Patroni 4 把 `create_replica_methods` 的 `no_master` 改名成 `no_leader`。舊名稱會被當成參數傳給 pgbackrest 而失敗，`docs/pgBackRest_完整備份教學.md` 已經一起修正。
