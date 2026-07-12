"""
Patroni Health Sensor

Sensor for monitoring Patroni cluster health.
"""

from typing import Any
from airflow.sensors.base import BaseSensorOperator
from airflow.utils.decorators import apply_defaults

from hooks.patroni_hook import PatroniHook


class PatroniHealthSensor(BaseSensorOperator):
    """
    Sensor that waits for Patroni cluster to be healthy.

    :param patroni_conn_id: Connection ID for Patroni
    :param timeout: Sensor timeout in seconds
    :param poke_interval: Interval between health checks
    """

    template_fields = ('patroni_conn_id',)
    ui_color = '#7c7'

    @apply_defaults
    def __init__(
        self,
        *,
        patroni_conn_id: str = 'patroni_default',
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.patroni_conn_id = patroni_conn_id

    def poke(self, context: Any) -> bool:
        """
        Check if Patroni node is healthy.

        :param context: Airflow context
        :return: True if healthy, False otherwise
        """
        hook = PatroniHook(patroni_conn_id=self.patroni_conn_id)

        self.log.info(f'Checking Patroni health for connection: {self.patroni_conn_id}')

        try:
            is_healthy = hook.is_healthy()

            if is_healthy:
                self.log.info('Patroni cluster is healthy')
                return True
            else:
                self.log.warning('Patroni cluster is not healthy yet')
                return False

        except Exception as e:
            self.log.error(f'Error checking Patroni health: {str(e)}')
            return False


class PatroniReplicationSensor(BaseSensorOperator):
    """
    Sensor that waits for PostgreSQL replication to be in sync.

    :param postgres_conn_id: Connection ID for PostgreSQL
    :param max_lag_seconds: Maximum allowed replication lag in seconds
    """

    template_fields = ('postgres_conn_id', 'max_lag_seconds')
    ui_color = '#7c7'

    @apply_defaults
    def __init__(
        self,
        *,
        postgres_conn_id: str = 'postgres_default',
        max_lag_seconds: int = 10,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.postgres_conn_id = postgres_conn_id
        self.max_lag_seconds = max_lag_seconds

    def poke(self, context: Any) -> bool:
        """
        Check if replication lag is within acceptable limits.

        :param context: Airflow context
        :return: True if lag is acceptable, False otherwise
        """
        from airflow.providers.postgres.hooks.postgres import PostgresHook

        hook = PostgresHook(postgres_conn_id=self.postgres_conn_id)

        sql = """
        SELECT
            CASE
                WHEN pg_last_wal_receive_lsn() = pg_last_wal_replay_lsn() THEN 0
                ELSE EXTRACT(EPOCH FROM now() - pg_last_xact_replay_timestamp())
            END AS lag_seconds
        WHERE pg_is_in_recovery();
        """

        self.log.info('Checking replication lag...')

        try:
            result = hook.get_first(sql)

            if result is None:
                self.log.warning('Not a replica or query returned no results')
                return True  # Assume primary is always in sync

            lag_seconds = float(result[0]) if result[0] else 0

            self.log.info(f'Current replication lag: {lag_seconds:.2f} seconds')

            if lag_seconds <= self.max_lag_seconds:
                self.log.info(f'Replication lag is acceptable (<= {self.max_lag_seconds}s)')
                return True
            else:
                self.log.warning(
                    f'Replication lag ({lag_seconds:.2f}s) exceeds '
                    f'threshold ({self.max_lag_seconds}s)'
                )
                return False

        except Exception as e:
            self.log.error(f'Error checking replication lag: {str(e)}')
            return False
