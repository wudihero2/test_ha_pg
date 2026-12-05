# AGENTS.md

Patroni / PostgreSQL 高可用與備份還原的實驗 repo。

## 目錄

- `patroni-backup-restore/`：主要專案。
  - `app/`：pitr-console 網頁主控台（Flask + Bootstrap 5）。
  - `patroni-image/`：PostgreSQL 18 + Patroni 4 + pgBackRest 的 image。
  - `deploy/helm/`、`deploy/k8s/`：部署用的 Helm chart 和純 manifest。
  - `lab/`：docker compose 實驗環境。
  - 細節看 `patroni-backup-restore/README.md`。
- `docs/`：Patroni、pgBackRest 的說明文件（繁體中文）。
- 根目錄的 `patroni_k8s.yaml`、`barman_*`、`airflow*` 等：早期實驗（PG 17 + Barman）。保留原樣，新功能不要改這些檔案。
- `tools/paste_bundle.py`：把 `patroni-backup-restore/` 打包成一個 shell 腳本，產出 `dist/patroni-backup-restore-bundle.sh`。

## 規則

- 公司用 **PostgreSQL 18**：新的 image、設定、路徑都用 18（例如 `/usr/lib/postgresql/18/bin`）。
- 文件和介面文字用繁體中文；程式碼和註解用英文。

## push 前一定要重新產生 bundle

公司可以瀏覽 GitHub，但不能 `git clone`。程式碼是靠 `dist/patroni-backup-restore-bundle.sh` 帶過去的（打開 Raw，複製貼上，再 `bash` 執行）。所以只要 `patroni-backup-restore/` 或 `tools/paste_bundle.py` 有變動，push 前一定要照下面做：

```bash
tools/paste_bundle.py                       # 重新產生 dist/patroni-backup-restore-bundle.sh
# 驗證：解到一個空目錄，跟原始檔比對要完全一樣
tmp=$(mktemp -d) && bash dist/patroni-backup-restore-bundle.sh "$tmp" \
  && diff -r -x var -x __pycache__ -x .DS_Store -x users.txt patroni-backup-restore "$tmp/patroni-backup-restore" \
  && echo OK
git add dist/patroni-backup-restore-bundle.sh   # 跟程式變更放在同一個 commit
```

**bundle 驗證通過、而且已經 commit 之後才可以 push。**

bundle 只能帶 UTF-8 文字檔、LF 換行。不要在 `patroni-backup-restore/` 放二進位檔（圖片請用 SVG）。

## 常用指令

```bash
cd patroni-backup-restore/lab
docker-compose up -d --build        # 兩個 Patroni 叢集 + S3 + 主控台 → http://localhost:8080
./seed.sh && CLUSTER=orders ./seed.sh
helm lint patroni-backup-restore/deploy/helm/*   # 在 repo 根目錄執行
```

- 本機的 docker 是 colima。從主機跑 Python 程式碼時要設 `DOCKER_HOST=unix://$HOME/.colima/default/docker.sock`。
- 實驗環境的帳號：`admin` / `admin-lab-pass`、`viewer` / `viewer-lab-pass`（只限 lab 使用）。
