#!/usr/bin/env bash
# 故障演练：建一个一次性 PostgreSQL 集群（只监听 127.0.0.1 的随机端口），跑 tests/test_pipeline_drills.py，跑完停掉删除。
# 不碰正式库、~/PolicyData、GitHub，不调用付费接口。
# 用法：bash tests/run_drills.sh [unittest 的参数，如 -k missing_pdf]
set -euo pipefail
cd "$(dirname "$0")/.."
PGBIN="${PGBIN:-/opt/homebrew/opt/postgresql@18/bin}"
PY="${PY:-.venv/bin/python}"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/policy-drill.XXXXXX")"
cleanup() {
  LC_ALL=C "$PGBIN/pg_ctl" -D "$WORK/pg" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT
PORT="$("$PY" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
LC_ALL=C "$PGBIN/initdb" -D "$WORK/pg" -U drill --locale=C -E UTF8 -A trust >/dev/null
LC_ALL=C "$PGBIN/pg_ctl" -D "$WORK/pg" -l "$WORK/pg.log" -w start \
  -o "-p $PORT -c listen_addresses=127.0.0.1 -c unix_socket_directories= -c fsync=off -c max_connections=40" >/dev/null
export PGHOST=127.0.0.1 PGPORT="$PORT" PGUSER=drill PIPELINE_DRILL=1 DRILL_WORK="$WORK" PGBIN
unset PGDATABASE PGPASSWORD DASHSCOPE_API_KEY DEEPSEEK_API_KEY
"$PGBIN/createdb" policydb_ingest_test
"$PGBIN/psql" -q -v ON_ERROR_STOP=1 -d policydb_ingest_test -f schema.sql
"$PGBIN/psql" -q -v ON_ERROR_STOP=1 -d policydb_ingest_test \
  -c "CREATE ROLE policy_reader LOGIN" -c "ALTER ROLE policy_reader SET default_transaction_read_only = on" \
  -c "GRANT SELECT ON ALL TABLES IN SCHEMA public TO policy_reader"
"$PY" -m unittest -v tests.test_pipeline_drills "$@"
