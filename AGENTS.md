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
- pitr-console 只用 SQLite（稽核、作業、核准都在同一個檔案），不引入其他資料庫或外部服務；流量很低，固定單一副本。

## 介面與操作偏好

- 頁面保持簡潔，以主要清單、狀態和常用操作為主；避免同頁攤開大量表單與說明。次要表單、日誌與詳細資訊，點按鈕後再顯示。
- **可操作的入口要明確做成按鈕**，包含新增、編輯、授權、開啟表單、查看詳細資訊及展開／收合。按鈕要有清楚的動作文字，以及可辨識的邊框或底色，讓使用者一眼知道可以點。
- 不使用只有小三角形、淡色文字、純圖示、滑鼠移入才出現，或整列暗藏點擊等不明顯的入口；不要直接使用未做按鈕樣式的 `<details><summary>` 作為展開控制。
- 展開／收合按鈕需反映目前狀態，例如「展開詳細資訊」／「收合詳細資訊」。重要錯誤、執行狀態與復原確認，仍需在操作時清楚可見。
- 作業編號、帳號名稱等資料文字本身不要暗藏連結。需要開啟記錄時，使用帶邊框或底色、包含動作文字的按鈕，例如「查看作業 #15」；只有 `#15`、名稱或圖示，即使可點擊也不符合規則。作業紀錄與舊資料目錄的來源作業必須一致。
- 左下角帳號區只保留登入名稱與明顯的「查看帳號資訊」按鈕，不攤開角色或叢集範圍清單；詳細權限進入帳號資訊後查看。
- 清單內的新增、編輯、審核等短表單，預設使用彈出表單；取消後留在原清單，儲存後保留原網址的篩選／排序。只有確實需要獨立工作流程的操作才使用另一頁，不因實作方便任意跳頁。
- 稽核 JSON、長訊息、完整日誌等大量內容，使用明確的「查看內容／查看日誌」按鈕開啟可捲動的視窗，不直接把表格列展開成大段內容。少量補充說明才使用展開／收合按鈕。
- 這些偏好必須由持久化的 UI 規則測試與瀏覽器測試保護。修改介面時執行 `cd patroni-backup-restore && python tools/check_ui.py`；新增頁面或操作也要加入檢查。測試需驗證可見按鈕樣式與動作文字、表單在視窗內開啟、取消／儲存／驗證錯誤流程，以及長內容不撐開表格；不能只檢查 class 或檔案存在，也不能為了讓測試通過而放寬上述偏好。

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
- 實驗環境的帳號：`lab/users.lab.txt` 第一次啟動時會匯入 SQLite，admin 為 `admin / admin`，其他帳號密碼是 `<帳號>-lab-pass`（alice、bob、carol、viewer；只限 lab 使用）。既有帳號不會自動重設，之後一律在網頁「帳號管理」維護。
