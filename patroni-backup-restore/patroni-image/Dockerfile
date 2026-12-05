# Patroni + pgBackRest on PostgreSQL 18 (lab image; the same layout is used by deploy/k8s)
FROM postgres:18

RUN export DEBIAN_FRONTEND=noninteractive \
    && apt-get update -y \
    && apt-get install -y --no-install-recommends \
         pgbackrest python3 python3-venv curl jq procps gettext-base openssl ca-certificates \
    && python3 -m venv /opt/patroni \
    && /opt/patroni/bin/pip install --no-cache-dir 'patroni[etcd3,kubernetes,psycopg3]' \
    && ln -s /opt/patroni/bin/patroni /usr/local/bin/patroni \
    && ln -s /opt/patroni/bin/patronictl /usr/local/bin/patronictl \
    && mkdir -p /home/postgres/pgdata /etc/patroni /etc/pgbackrest /tmp/pgbackrest \
    && chown -R postgres:postgres /home/postgres /etc/pgbackrest /tmp/pgbackrest \
    && sed -i "s|/var/lib/postgresql.*|/home/postgres:/bin/bash|" /etc/passwd \
    && apt-get clean -y && rm -rf /var/lib/apt/lists/* /root/.cache

COPY patroni.yml.tpl /etc/patroni/patroni.yml.tpl
COPY entrypoint.sh pitr_bootstrap.sh pitr_post_init.sh /usr/local/bin/
RUN chmod 755 /usr/local/bin/entrypoint.sh /usr/local/bin/pitr_bootstrap.sh /usr/local/bin/pitr_post_init.sh

ENV LC_ALL=C.UTF-8 LANG=C.UTF-8 PATH=/usr/lib/postgresql/18/bin:$PATH
USER postgres
WORKDIR /home/postgres
EXPOSE 5432 8008
CMD ["/usr/local/bin/entrypoint.sh"]
