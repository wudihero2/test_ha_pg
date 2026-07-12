# Custom Airflow with Plugins

自定義的 Airflow Docker Image，包含 Patroni 監控和管理的 plugins。

## 目錄結構

```
airflow/
├── Dockerfile              # 自定義 Airflow image 定義
├── requirements.txt        # 額外的 Python 套件
├── build.sh               # 構建腳本
├── .dockerignore          # Docker build 忽略文件
├── plugins/               # 自定義 plugins 目錄
│   ├── __init__.py
│   ├── operators/         # 自定義 operators
│   │   └── postgresql_batch_operator.py
│   ├── hooks/            # 自定義 hooks
│   │   └── patroni_hook.py
│   └── sensors/          # 自定義 sensors
│       └── patroni_health_sensor.py
├── dags/                 # DAGs 目錄
│   └── example_patroni_dag.py
└── config/               # 配置文件目錄（可選）
```

## 功能特性

### 自定義 Operators

#### PostgreSQLBatchOperator
批次執行多個 SQL 語句的 operator。

```python
from operators.postgresql_batch_operator import PostgreSQLBatchOperator

batch_task = PostgreSQLBatchOperator(
    task_id='run_batch_sql',
    postgres_conn_id='postgres_default',
    sql_statements=[
        "VACUUM ANALYZE;",
        "REINDEX DATABASE postgres;",
    ],
    autocommit=True,
)
```

### 自定義 Hooks

#### PatroniHook
與 Patroni REST API 互動的 hook。

```python
from hooks.patroni_hook import PatroniHook

hook = PatroniHook(patroni_conn_id='patroni_default')
status = hook.get_cluster_status()
is_healthy = hook.is_healthy()
```

**功能：**
- `get_cluster_status()` - 獲取集群狀態
- `get_leader()` - 獲取當前 leader
- `is_healthy()` - 健康檢查
- `switchover()` - 執行主從切換
- `restart()` - 重啟節點

### 自定義 Sensors

#### PatroniHealthSensor
監控 Patroni 集群健康狀態的 sensor。

```python
from sensors.patroni_health_sensor import PatroniHealthSensor

health_check = PatroniHealthSensor(
    task_id='check_health',
    patroni_conn_id='patroni_default',
    poke_interval=30,
    timeout=300,
)
```

#### PatroniReplicationSensor
監控 PostgreSQL 複製延遲的 sensor。

```python
from sensors.patroni_health_sensor import PatroniReplicationSensor

replication_check = PatroniReplicationSensor(
    task_id='check_replication',
    postgres_conn_id='postgres_default',
    max_lag_seconds=10,
    poke_interval=30,
)
```

### Task Failure Event Listener

自動監控並處理所有 Task 失敗事件的 Listener。

**功能：**
- 🔔 多渠道通知（Slack、Email、Webhook）
- 📊 失敗記錄到數據庫
- 🚨 整合 Prometheus Alertmanager
- 📈 導出 Prometheus 指標

**快速設定：**

```bash
# 進入 Airflow 容器
kubectl exec -it airflow-scheduler-0 -n airflow -- bash

# 執行設定腳本
/opt/airflow/scripts/setup_listener.sh

# 或手動設定
python /opt/airflow/config/listener_config_example.py
```

**測試：**

```bash
# 觸發測試 DAG
airflow dags trigger test_failure_listener

# 查看日誌確認 listener 運作
kubectl logs airflow-scheduler-0 -n airflow | grep -i "failure"
```

**詳細文檔：** 請參閱 [Task Failure Listener 文檔](docs/TASK_FAILURE_LISTENER.md)

## 快速開始

### 1. 構建 Docker Image

```bash
cd airflow/

# 基本構建
./build.sh

# 或指定 image 名稱和 tag
IMAGE_NAME=my-airflow IMAGE_TAG=1.0.0 ./build.sh

# 推送到 registry
DOCKER_REGISTRY=your-registry.com IMAGE_NAME=airflow IMAGE_TAG=1.0.0 ./build.sh
```

### 2. 配置 Airflow Connections

在 Airflow UI 中添加以下連接：

#### PostgreSQL Connection
```
Conn Id: patronidemo_primary
Conn Type: Postgres
Host: patronidemo-primary.default.svc.cluster.local
Schema: postgres
Login: postgres
Password: your-password
Port: 5432
```

#### Patroni HTTP Connection
```
Conn Id: patronidemo_patroni
Conn Type: HTTP
Host: patronidemo-0.patronidemo-headless.default.svc.cluster.local
Port: 8008
```

### 3. 使用 Helm 部署

修改 `values.yaml`：

```yaml
images:
  airflow:
    repository: custom-airflow
    tag: latest
    pullPolicy: IfNotPresent

# 如果使用 volume mount 而非打包到 image
dags:
  persistence:
    enabled: true
    existingClaim: airflow-dags

# 環境變數
env:
  - name: AIRFLOW__CORE__LOAD_EXAMPLES
    value: 'False'
  - name: AIRFLOW__CORE__LOAD_DEFAULT_CONNECTIONS
    value: 'False'
```

部署：

```bash
helm upgrade --install airflow apache-airflow/airflow \
  --namespace airflow \
  --create-namespace \
  -f values.yaml
```

### 4. 使用 docker-compose 本地測試

創建 `docker-compose.yml`：

```yaml
version: '3.8'
services:
  postgres:
    image: postgres:16
    environment:
      POSTGRES_USER: airflow
      POSTGRES_PASSWORD: airflow
      POSTGRES_DB: airflow
    volumes:
      - postgres-db-volume:/var/lib/postgresql/data

  airflow-init:
    image: custom-airflow:latest
    depends_on:
      - postgres
    environment:
      - AIRFLOW__CORE__EXECUTOR=LocalExecutor
      - AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=postgresql+psycopg2://airflow:airflow@postgres/airflow
    command: >
      bash -c "airflow db init &&
               airflow users create
                   --username admin
                   --firstname Admin
                   --lastname User
                   --role Admin
                   --email admin@example.com
                   --password admin"

  airflow-webserver:
    image: custom-airflow:latest
    depends_on:
      - postgres
      - airflow-init
    environment:
      - AIRFLOW__CORE__EXECUTOR=LocalExecutor
      - AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=postgresql+psycopg2://airflow:airflow@postgres/airflow
    ports:
      - "8080:8080"
    command: webserver

  airflow-scheduler:
    image: custom-airflow:latest
    depends_on:
      - postgres
      - airflow-init
    environment:
      - AIRFLOW__CORE__EXECUTOR=LocalExecutor
      - AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=postgresql+psycopg2://airflow:airflow@postgres/airflow
    command: scheduler

volumes:
  postgres-db-volume:
```

啟動：

```bash
docker-compose up -d
```

訪問：http://localhost:8080（username: admin, password: admin）

## 添加新的 Plugins

### 1. 創建新的 Operator

```python
# plugins/operators/my_custom_operator.py
from airflow.models import BaseOperator
from airflow.utils.decorators import apply_defaults

class MyCustomOperator(BaseOperator):
    @apply_defaults
    def __init__(self, param1, param2, **kwargs):
        super().__init__(**kwargs)
        self.param1 = param1
        self.param2 = param2

    def execute(self, context):
        # Your logic here
        pass
```

### 2. 創建新的 Hook

```python
# plugins/hooks/my_custom_hook.py
from airflow.hooks.base import BaseHook

class MyCustomHook(BaseHook):
    def __init__(self, conn_id='default'):
        super().__init__()
        self.conn_id = conn_id

    def get_conn(self):
        # Return connection object
        pass
```

### 3. 創建新的 Sensor

```python
# plugins/sensors/my_custom_sensor.py
from airflow.sensors.base import BaseSensorOperator

class MyCustomSensor(BaseSensorOperator):
    def poke(self, context):
        # Return True if condition is met
        return True
```

### 4. 重新構建 Image

```bash
./build.sh
```

## 開發最佳實踐

### 1. Plugin 目錄結構

保持清晰的目錄結構：

```
plugins/
├── __init__.py           # Plugin 註冊
├── operators/            # Custom operators
│   ├── __init__.py
│   └── *.py
├── hooks/               # Custom hooks
│   ├── __init__.py
│   └── *.py
├── sensors/             # Custom sensors
│   ├── __init__.py
│   └── *.py
└── utils/               # Utility functions
    ├── __init__.py
    └── *.py
```

### 2. 版本控制

在 `requirements.txt` 中固定套件版本：

```txt
apache-airflow==2.10.3
apache-airflow-providers-postgres==5.10.0
```

### 3. 測試

在本地測試 plugins：

```bash
# 進入容器
docker run -it --rm custom-airflow:latest bash

# 測試 import
python -c "from operators.postgresql_batch_operator import PostgreSQLBatchOperator"

# 測試 DAG
airflow dags list
airflow dags test patroni_monitoring 2024-01-01
```

### 4. 日誌記錄

在 plugins 中使用 `self.log`：

```python
def execute(self, context):
    self.log.info('Starting task execution')
    self.log.warning('This is a warning')
    self.log.error('This is an error')
```

## 故障排查

### 問題 1: Plugin 無法導入

**症狀：**
```
ModuleNotFoundError: No module named 'operators'
```

**解決：**
1. 確認 plugins 目錄結構正確
2. 確認 `PYTHONPATH` 包含 plugins 目錄
3. 檢查 `__init__.py` 文件存在

### 問題 2: Permission Denied

**症狀：**
```
PermissionError: [Errno 13] Permission denied: '/opt/airflow/plugins'
```

**解決：**
在 Dockerfile 中確保正確的權限：

```dockerfile
RUN chown -R airflow:root ${AIRFLOW_HOME}/plugins \
    && chmod -R 755 ${AIRFLOW_HOME}/plugins
```

### 問題 3: DAG 不顯示

**症狀：**
DAG 在 Airflow UI 中看不到

**解決：**
1. 檢查 DAG 文件語法錯誤
2. 查看 scheduler 日誌
3. 確認 DAG 文件在正確的目錄

```bash
kubectl logs -n airflow airflow-scheduler-0 -f
```

## 進階配置

### 使用 Secret 管理敏感資訊

在 Kubernetes 中使用 Secret：

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: airflow-connections
  namespace: airflow
type: Opaque
stringData:
  AIRFLOW_CONN_PATRONIDEMO_PRIMARY: postgresql://postgres:password@patronidemo-primary:5432/postgres
  AIRFLOW_CONN_PATRONIDEMO_PATRONI: http://patronidemo-0.patronidemo-headless:8008
```

在 Helm values 中引用：

```yaml
extraEnvFrom:
  - secretRef:
      name: airflow-connections
```

### 自定義 Airflow 配置

創建 `config/airflow.cfg`：

```ini
[core]
executor = KubernetesExecutor
load_examples = False

[kubernetes]
worker_container_repository = custom-airflow
worker_container_tag = latest
```

## 更新和維護

### 更新 Airflow 版本

1. 修改 Dockerfile 中的基礎 image 版本：
```dockerfile
FROM apache/airflow:2.11.0-python3.11
```

2. 更新 requirements.txt 中的套件版本

3. 重新構建和測試：
```bash
./build.sh
docker-compose up -d
```

### 備份和恢復

備份 Airflow 數據庫：

```bash
kubectl exec -n airflow airflow-postgresql-0 -- \
  pg_dump -U airflow airflow > airflow_backup.sql
```

## 參考資源

- [Airflow Documentation](https://airflow.apache.org/docs/)
- [Airflow Plugins](https://airflow.apache.org/docs/apache-airflow/stable/authoring-and-scheduling/plugins.html)
- [Patroni Documentation](https://patroni.readthedocs.io/)
- [PostgreSQL Documentation](https://www.postgresql.org/docs/)
