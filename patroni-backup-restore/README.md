# patroni-backup-restore：Patroni 備份檢視與時間點復原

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
open http://localhost:8080        # admin / admin-lab-pass、viewer / viewer-lab-pass
./seed.sh rows                    # 看最近的資料
TYPE=incr ./seed.sh backup        # 再做一次備份
```

- `patronidemo`：pg1–pg3，stanza `main`；`orders`：ord1–ord2，stanza `orders`。兩個叢集共用 etcd 和 S3，repo 路徑分開。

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
users:                      # 或 usersExistingSecret: <Secret，key 為 users.txt>
  - { name: admin, role: admin,  hash: "scrypt:32768:8:1$..." }
  - { name: ops,   role: viewer, hash: "scrypt:32768:8:1$..." }
ingress:
  enabled: true
  className: nginx
  hosts: [{ host: pitr.example.com, paths: [{ path: /, pathType: Prefix }] }]
  tls: [{ secretName: pitr-tls, hosts: [pitr.example.com] }]
```

- 密碼和 session 金鑰沒填會自動產生，`helm upgrade` 時沿用（用 `lookup` 讀回現有 Secret）。
- 改帳號不會重啟主控台（每次登入都重讀 `users.txt`）。其他設定變更或換 image 會重啟。**復原作業進行中不要 `helm upgrade` 主控台**，否則作業會被標成中斷。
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
kubectl create secret generic pitr-console-users --from-file=users.txt=./users.txt
kubectl apply -f deploy/k8s/console.yaml
kubectl port-forward svc/pitr-console 8080:8080
```

- 主控台的 ServiceAccount 只需要 `pods` get/list、`pods/exec` create、`pods/log` get。
- Deployment 必須維持 `replicas: 1`：作業在主控台的程序裡跑，狀態存在 SQLite（PVC）。
- 叢集裡的 MinIO 要開 TLS（pgBackRest 的限制），自簽憑證即可。
- 用 kind 驗證過：PITR 成功、強制失敗後自動回復成功，過程中 pod 都沒有重啟（RESTARTS 0）。

## 6. 帳號、權限、稽核

- `users.txt`：一行一個帳號，格式 `user:role:hash`，role 是 `viewer` 或 `admin`。範例見 `users.example.txt`。
- 產生 hash：`python -m app hash-password`（或 `docker run --rm -i pitr-console python -m app hash-password`）。
- 檔案在每次登入時重新讀取，改完不用重啟。
- viewer 可以看叢集、備份、作業紀錄；admin 另外可以執行復原、看稽核紀錄。
- 連續登入失敗 5 次會鎖 5 分鐘。所有表單都有 CSRF token，CSP 禁止 inline script。
- 稽核紀錄記錄登入、登出、登入失敗、申請復原、復原結果。SQLite 用 trigger 擋住 UPDATE 和 DELETE，只能新增。
- 執行復原要在確認視窗輸入叢集名稱。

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
| `PITR_STANZA` | `main` | 節點沒有 `PGBACKREST_STANZA` 環境變數時用的 stanza |
| `PITR_USERS_FILE` | `users.txt` | 帳號檔 |
| `PITR_SECRET_KEY` | 隨機 | session 簽章金鑰。沒設的話，主控台重啟後所有人要重新登入 |
| `PITR_DATA_DIR` | `./var` | SQLite（稽核、作業） |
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
