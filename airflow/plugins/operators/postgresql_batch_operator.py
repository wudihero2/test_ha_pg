"""
Custom PostgreSQL Batch Operator

Example operator for executing batch operations on PostgreSQL via Patroni.
"""

from typing import Any, Optional, Sequence
from airflow.models import BaseOperator
from airflow.providers.postgres.hooks.postgres import PostgresHook
from airflow.utils.decorators import apply_defaults


class PostgreSQLBatchOperator(BaseOperator):
    """
    Executes multiple SQL statements in a batch transaction.

    :param sql_statements: List of SQL statements to execute
    :param postgres_conn_id: Reference to Postgres connection id
    :param database: Database to execute the SQL statements
    :param autocommit: Whether to auto-commit the transaction
    """

    template_fields: Sequence[str] = ('sql_statements',)
    template_ext: Sequence[str] = ('.sql',)
    ui_color = '#ededed'

    @apply_defaults
    def __init__(
        self,
        *,
        sql_statements: list[str],
        postgres_conn_id: str = 'postgres_default',
        database: Optional[str] = None,
        autocommit: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.sql_statements = sql_statements
        self.postgres_conn_id = postgres_conn_id
        self.database = database
        self.autocommit = autocommit

    def execute(self, context: Any) -> None:
        """Execute the batch SQL statements."""
        self.log.info(f'Executing {len(self.sql_statements)} SQL statements in batch')

        hook = PostgresHook(
            postgres_conn_id=self.postgres_conn_id,
            schema=self.database
        )

        try:
            with hook.get_conn() as conn:
                with conn.cursor() as cursor:
                    for idx, sql in enumerate(self.sql_statements, 1):
                        self.log.info(f'Executing statement {idx}/{len(self.sql_statements)}')
                        cursor.execute(sql)

                    if self.autocommit:
                        conn.commit()
                        self.log.info('Transaction committed')
        except Exception as e:
            self.log.error(f'Error executing batch SQL: {str(e)}')
            raise

        self.log.info('Batch SQL execution completed successfully')
