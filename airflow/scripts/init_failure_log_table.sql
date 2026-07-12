-- Task Failure Logging Table
-- Run this SQL to create the table for logging task failures

-- Create table
CREATE TABLE IF NOT EXISTS airflow_task_failures (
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

-- Create indexes for better query performance
CREATE INDEX IF NOT EXISTS idx_task_failures_dag_task
    ON airflow_task_failures(dag_id, task_id);

CREATE INDEX IF NOT EXISTS idx_task_failures_failed_at
    ON airflow_task_failures(failed_at DESC);

CREATE INDEX IF NOT EXISTS idx_task_failures_execution_date
    ON airflow_task_failures(execution_date);

CREATE INDEX IF NOT EXISTS idx_task_failures_operator
    ON airflow_task_failures(operator);

-- Create view for failure statistics
CREATE OR REPLACE VIEW task_failure_stats AS
SELECT
    dag_id,
    task_id,
    operator,
    COUNT(*) as total_failures,
    COUNT(DISTINCT DATE(failed_at)) as failure_days,
    MAX(failed_at) as last_failure,
    MIN(failed_at) as first_failure,
    AVG(duration) as avg_duration,
    AVG(try_number) as avg_attempts
FROM airflow_task_failures
GROUP BY dag_id, task_id, operator;

-- Create view for recent failures
CREATE OR REPLACE VIEW recent_task_failures AS
SELECT
    dag_id,
    task_id,
    execution_date,
    failed_at,
    try_number,
    max_tries,
    duration,
    operator,
    hostname,
    log_url
FROM airflow_task_failures
WHERE failed_at > NOW() - INTERVAL '24 hours'
ORDER BY failed_at DESC;

-- Create view for failure trends (hourly)
CREATE OR REPLACE VIEW task_failure_trends_hourly AS
SELECT
    DATE_TRUNC('hour', failed_at) as hour,
    dag_id,
    COUNT(*) as failure_count,
    COUNT(DISTINCT task_id) as distinct_tasks,
    AVG(duration) as avg_duration
FROM airflow_task_failures
WHERE failed_at > NOW() - INTERVAL '7 days'
GROUP BY hour, dag_id
ORDER BY hour DESC, failure_count DESC;

-- Grant permissions (adjust as needed)
-- GRANT SELECT, INSERT ON airflow_task_failures TO airflow;
-- GRANT SELECT ON task_failure_stats TO airflow;
-- GRANT SELECT ON recent_task_failures TO airflow;
-- GRANT SELECT ON task_failure_trends_hourly TO airflow;

-- Sample queries

-- Query 1: Top 10 failing tasks in last 7 days
-- SELECT
--     dag_id,
--     task_id,
--     COUNT(*) as failures,
--     MAX(failed_at) as last_failure
-- FROM airflow_task_failures
-- WHERE failed_at > NOW() - INTERVAL '7 days'
-- GROUP BY dag_id, task_id
-- ORDER BY failures DESC
-- LIMIT 10;

-- Query 2: Failure rate by hour of day
-- SELECT
--     EXTRACT(HOUR FROM failed_at) as hour_of_day,
--     COUNT(*) as failures
-- FROM airflow_task_failures
-- WHERE failed_at > NOW() - INTERVAL '30 days'
-- GROUP BY hour_of_day
-- ORDER BY hour_of_day;

-- Query 3: Tasks that frequently exhaust retries
-- SELECT
--     dag_id,
--     task_id,
--     COUNT(*) as times_exhausted,
--     MAX(failed_at) as last_exhausted
-- FROM airflow_task_failures
-- WHERE try_number >= max_tries
-- GROUP BY dag_id, task_id
-- ORDER BY times_exhausted DESC;

COMMENT ON TABLE airflow_task_failures IS 'Logs all Airflow task failures for analysis and monitoring';
COMMENT ON COLUMN airflow_task_failures.dag_id IS 'DAG identifier';
COMMENT ON COLUMN airflow_task_failures.task_id IS 'Task identifier within the DAG';
COMMENT ON COLUMN airflow_task_failures.execution_date IS 'Scheduled execution date of the task';
COMMENT ON COLUMN airflow_task_failures.failed_at IS 'Timestamp when the task failed';
COMMENT ON COLUMN airflow_task_failures.try_number IS 'Which attempt number failed';
COMMENT ON COLUMN airflow_task_failures.max_tries IS 'Maximum number of retry attempts configured';
COMMENT ON COLUMN airflow_task_failures.duration IS 'Task execution duration in seconds';
COMMENT ON COLUMN airflow_task_failures.operator IS 'Airflow operator type used';
COMMENT ON COLUMN airflow_task_failures.hostname IS 'Worker hostname that executed the task';
COMMENT ON COLUMN airflow_task_failures.log_url IS 'URL to task logs in Airflow UI';
