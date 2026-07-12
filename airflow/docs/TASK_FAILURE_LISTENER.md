# Task Failure Event Listener

自動監控並處理 Airflow Task 失敗事件的 Listener。

## 功能特性

### 🔔 多渠道通知
- **Slack**: 發送格式化的失敗通知到 Slack 頻道
- **Email**: 發送詳細的 HTML 郵件報告
- **Webhook**: 發送 JSON payload 到自定義 API endpoint

### 📊 失敗記錄
- 自動記錄失敗資訊到數據庫
- 包含完整的 task 元數據和執行細節
- 支持後續分析和報表生成

### 🚨 告警整合
- 與 Prometheus Alertmanager 整合
- 自動創建結構化的 alert
- 支持告警分級和路由

### 📈 指標監控
- 導出 Prometheus 格式的指標
- 失敗計數器和執行時長直方圖
- 支持按 DAG、Task、Operator 分組

## 架構

```
Task 執行失敗
    ↓
Airflow Listener Hook
    ↓
TaskFailureListener.on_task_instance_failed()
    ↓
    ├─→ 記錄到數據庫 (_log_to_database)
    ├─→ 發送通知 (_send_notification)
    │   ├─→ Slack
    │   ├─→ Email
    │   └─→ Webhook
    ├─→ 創建告警 (_create_alert)
    └─→ 執行自定義邏輯 (_execute_custom_logic)
```

## 快速開始

### 1. 啟用 Listener

Listener 會在 Airflow 啟動時自動載入（已在 `plugins/listeners/__init__.py` 註冊）。

確認 `airflow.cfg` 中啟用了 plugins：

```ini
[core]
plugins_folder = /opt/airflow/plugins
```

### 2. 配置 Airflow Variables

#### 方式 A: 使用 Python 腳本配置

```bash
# 進入 Airflow 容器
kubectl exec -it airflow-scheduler-0 -n airflow -- bash

# 執行配置腳本
python /opt/airflow/config/listener_config_example.py
```

#### 方式 B: 在 Airflow UI 手動配置

進入 **Admin → Variables**，創建以下變數：

**1. task_failure_notification** (JSON)

```json
{
  "slack_enabled": true,
  "slack_webhook_url": "https://hooks.slack.com/services/YOUR/WEBHOOK/URL",
  "email_enabled": true,
  "email_to": ["team@example.com"],
  "webhook_enabled": false,
  "webhook_url": "https://your-api.example.com/webhook"
}
```

**2. failure_log_db_conn** (String, 可選)

```
postgresql://airflow:password@patronidemo-primary:5432/airflow_monitoring
```

**3. alertmanager_url** (String, 可選)

```
http://alertmanager.monitoring.svc.cluster.local:9093
```

**4. environment** (String)

```
production
```

### 3. 創建失敗記錄表（可選）

如果要啟用數據庫記錄，需要創建表：

```sql
CREATE TABLE airflow_task_failures (
    id SERIAL PRIMARY KEY,
    dag_id VARCHAR(250) NOT NULL,
    task_id VARCHAR(250) NOT NULL,
    execution_date TIMESTAMP NOT NULL,
    failed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    try_number INTEGER,
    max_tries INTEGER,
    duration INTEGER,
    operator VARCHAR(100),
    hostname VARCHAR(250),
    log_url TEXT,
    previous_state VARCHAR(50)
);

CREATE INDEX idx_task_failures_dag_task ON airflow_task_failures(dag_id, task_id);
CREATE INDEX idx_task_failures_failed_at ON airflow_task_failures(failed_at);
```

### 4. 測試 Listener

觸發測試 DAG：

```bash
# 觸發測試 DAG
airflow dags trigger test_failure_listener

# 查看執行狀態
airflow dags state test_failure_listener

# 查看任務日誌
airflow tasks logs test_failure_listener task_will_fail_python 2024-01-01
```

## 配置詳解

### Slack 通知配置

#### 1. 獲取 Slack Webhook URL

1. 前往 https://api.slack.com/apps
2. 創建或選擇一個 App
3. 啟用 "Incoming Webhooks"
4. 添加 Webhook 到頻道
5. 複製 Webhook URL

#### 2. 消息格式

Listener 會發送包含以下資訊的 Slack 消息：

```
🚨 Airflow Task Failure Alert

DAG: patroni_monitoring
Task: check_patroni_health
Execution Date: 2024-01-01 10:00:00
Attempt: 2/3
Duration: 45s
Hostname: airflow-worker-0

[View Logs]
```

### Email 通知配置

#### 1. 配置 Airflow SMTP

在 `airflow.cfg` 或環境變數中配置：

```ini
[email]
email_backend = airflow.providers.smtp.notifications.smtp.SmtpNotifier
email_conn_id = smtp_default
```

或使用環境變數：

```bash
AIRFLOW__EMAIL__EMAIL_BACKEND=airflow.providers.smtp.notifications.smtp.SmtpNotifier
AIRFLOW__EMAIL__EMAIL_CONN_ID=smtp_default
```

#### 2. 創建 SMTP Connection

在 Airflow UI 創建 SMTP connection：

```
Conn Id: smtp_default
Conn Type: Email (SMTP)
Host: smtp.gmail.com
Port: 587
Login: your-email@gmail.com
Password: your-app-password
Extra: {"use_tls": true}
```

### Webhook 通知配置

Webhook 會發送以下 JSON payload：

```json
{
  "event": "task_failure",
  "timestamp": "2024-01-01T10:00:00.000Z",
  "data": {
    "dag_id": "patroni_monitoring",
    "task_id": "check_health",
    "execution_date": "2024-01-01T09:00:00",
    "try_number": 2,
    "max_tries": 3,
    "duration": 45,
    "operator": "PatroniHealthSensor",
    "hostname": "airflow-worker-0",
    "log_url": "http://airflow.example.com/log?..."
  }
}
```

## 使用範例

### 範例 1: 基本使用

```python
from airflow import DAG
from airflow.operators.python import PythonOperator
from datetime import datetime

def my_task():
    # 如果這個 task 失敗，listener 會自動觸發
    raise Exception("Something went wrong!")

with DAG('my_dag', start_date=datetime(2024, 1, 1)) as dag:
    task = PythonOperator(
        task_id='my_task',
        python_callable=my_task,
    )
```

### 範例 2: 搭配自定義 Callback

```python
def custom_failure_callback(context):
    """額外的失敗處理邏輯"""
    print(f"Task {context['task_instance'].task_id} failed!")
    # 執行額外的清理工作

task = PythonOperator(
    task_id='my_task',
    python_callable=my_task,
    on_failure_callback=custom_failure_callback,  # 額外的 callback
)
```

Listener 和 callback 都會被觸發，可以執行不同的邏輯。

### 範例 3: 關鍵任務標記

對於關鍵任務，使用特定的 DAG ID 前綴或標籤：

```python
with DAG(
    'patroni_backup',  # 被 listener 識別為關鍵 DAG
    tags=['critical', 'production'],
    start_date=datetime(2024, 1, 1),
) as dag:
    critical_task = PythonOperator(...)
```

Listener 會對 `patroni_` 開頭的 DAG 產生更高優先級的告警。

## 自定義擴展

### 添加新的通知渠道

在 `task_failure_listener.py` 中添加新的通知方法：

```python
@staticmethod
def _send_custom_notification(failure_info: dict, config: dict):
    """Send notification to custom service."""
    try:
        # Your custom notification logic
        custom_service_url = config.get('custom_service_url')
        # ... send notification
        logger.info("Custom notification sent")
    except Exception as e:
        logger.error(f"Failed to send custom notification: {str(e)}")
```

然後在 `_send_notification` 方法中調用：

```python
if notification_config.get('custom_enabled', False):
    TaskFailureListener._send_custom_notification(failure_info, notification_config)
```

### 添加額外的失敗處理邏輯

在 `_execute_custom_logic` 方法中添加：

```python
@staticmethod
def _execute_custom_logic(failure_info: dict, task_instance: TaskInstance):
    # 範例：自動創建 JIRA ticket
    if failure_info['dag_id'] in ['critical_dag_1', 'critical_dag_2']:
        create_jira_ticket(failure_info)

    # 範例：自動觸發回滾操作
    if failure_info['task_id'] == 'deploy_production':
        trigger_rollback(failure_info)

    # 範例：更新狀態儀表板
    update_dashboard_status(failure_info)
```

## 監控和告警

### Prometheus 指標

Listener 導出以下指標：

```
# 失敗計數器
airflow_task_failures_total{dag_id="patroni_monitoring",task_id="check_health",operator="PatroniHealthSensor"} 5

# 執行時長
airflow_task_duration_seconds{dag_id="patroni_monitoring",task_id="check_health",state="failed"} 45.0
```

### 查詢失敗記錄

```sql
-- 查看最近 24 小時的失敗
SELECT
    dag_id,
    task_id,
    COUNT(*) as failure_count,
    MAX(failed_at) as last_failure
FROM airflow_task_failures
WHERE failed_at > NOW() - INTERVAL '24 hours'
GROUP BY dag_id, task_id
ORDER BY failure_count DESC;

-- 查看特定 DAG 的失敗趨勢
SELECT
    DATE_TRUNC('hour', failed_at) as hour,
    COUNT(*) as failures
FROM airflow_task_failures
WHERE dag_id = 'patroni_monitoring'
  AND failed_at > NOW() - INTERVAL '7 days'
GROUP BY hour
ORDER BY hour;

-- 查看失敗率最高的 Task
SELECT
    task_id,
    operator,
    AVG(try_number) as avg_attempts,
    COUNT(*) as total_failures
FROM airflow_task_failures
WHERE failed_at > NOW() - INTERVAL '30 days'
GROUP BY task_id, operator
HAVING COUNT(*) > 10
ORDER BY total_failures DESC;
```

### Grafana 儀表板

創建 Grafana 儀表板來可視化失敗趨勢：

```sql
-- Panel 1: 失敗趨勢（時間序列）
SELECT
    $__timeGroup(failed_at, '1h') as time,
    COUNT(*) as "Failures"
FROM airflow_task_failures
WHERE $__timeFilter(failed_at)
GROUP BY time
ORDER BY time;

-- Panel 2: Top 失敗 DAGs（表格）
SELECT
    dag_id as "DAG",
    COUNT(*) as "Failures",
    MAX(failed_at) as "Last Failure"
FROM airflow_task_failures
WHERE $__timeFilter(failed_at)
GROUP BY dag_id
ORDER BY "Failures" DESC
LIMIT 10;
```

## 故障排查

### 問題 1: Listener 沒有被觸發

**檢查步驟：**

1. 確認 plugins 目錄正確掛載：
```bash
kubectl exec -it airflow-scheduler-0 -- ls -la /opt/airflow/plugins/listeners/
```

2. 檢查 Airflow 日誌：
```bash
kubectl logs airflow-scheduler-0 -n airflow | grep -i listener
```

3. 驗證 listener 已註冊：
```bash
airflow plugins
```

應該看到 `event_listeners_plugin` 出現在列表中。

### 問題 2: 通知沒有發送

**檢查步驟：**

1. 確認 Variable 已設定：
```bash
airflow variables get task_failure_notification
```

2. 查看 scheduler 日誌中的錯誤：
```bash
kubectl logs airflow-scheduler-0 -n airflow | grep -i "notification"
```

3. 測試 Slack webhook：
```bash
curl -X POST YOUR_WEBHOOK_URL \
  -H 'Content-Type: application/json' \
  -d '{"text":"Test message"}'
```

### 問題 3: 數據庫記錄失敗

**檢查步驟：**

1. 確認數據庫連接：
```bash
airflow variables get failure_log_db_conn
```

2. 測試數據庫連接：
```bash
kubectl exec -it airflow-scheduler-0 -- bash
psql "postgresql://airflow:password@patronidemo-primary:5432/airflow_monitoring"
```

3. 檢查表是否存在：
```sql
\dt airflow_task_failures
```

### 問題 4: Listener 影響性能

如果 listener 影響 Airflow 性能：

1. **禁用數據庫記錄**：
```python
# 移除 failure_log_db_conn variable
airflow variables delete failure_log_db_conn
```

2. **減少通知頻率**：
```python
# 在 listener 中添加節流邏輯
if failure_info['try_number'] == failure_info['max_tries']:
    # 只在最後一次重試失敗時發送通知
    send_notification()
```

3. **異步處理**：
```python
# 使用 Celery 或線程池異步處理
from concurrent.futures import ThreadPoolExecutor

executor = ThreadPoolExecutor(max_workers=5)
executor.submit(send_notification, failure_info)
```

## 最佳實踐

### 1. 通知策略

- ✅ 對關鍵 DAG 使用 Slack 立即通知
- ✅ 一般 DAG 使用 Email 摘要（每小時或每天）
- ✅ 使用不同的 Slack 頻道區分緊急程度
- ❌ 避免對每個重試都發送通知

### 2. 失敗分類

```python
# 在 custom logic 中分類失敗
if 'timeout' in str(context.get('exception', '')).lower():
    severity = 'warning'  # 超時可能是臨時問題
elif failure_info['try_number'] < failure_info['max_tries']:
    severity = 'info'  # 還有重試機會
else:
    severity = 'critical'  # 最後一次重試也失敗
```

### 3. 數據保留

定期清理舊的失敗記錄：

```sql
-- 保留 90 天的記錄
DELETE FROM airflow_task_failures
WHERE failed_at < NOW() - INTERVAL '90 days';
```

或創建自動清理的 DAG：

```python
cleanup_task = PostgresOperator(
    task_id='cleanup_old_failures',
    sql="DELETE FROM airflow_task_failures WHERE failed_at < NOW() - INTERVAL '90 days'",
)
```

### 4. 監控 Listener 本身

監控 listener 的健康狀態：

```python
listener_health_metric = Gauge(
    'airflow_listener_health',
    'Health status of the failure listener'
)

# 在 listener 中更新
listener_health_metric.set(1)  # 1 = healthy, 0 = unhealthy
```

## 參考資源

- [Airflow Listeners Documentation](https://airflow.apache.org/docs/apache-airflow/stable/administration-and-deployment/listeners.html)
- [Airflow Plugins](https://airflow.apache.org/docs/apache-airflow/stable/authoring-and-scheduling/plugins.html)
- [Slack Incoming Webhooks](https://api.slack.com/messaging/webhooks)
- [Prometheus Alertmanager](https://prometheus.io/docs/alerting/latest/alertmanager/)
