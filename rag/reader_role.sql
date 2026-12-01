-- 只读账号 policy_reader：查询服务（rag/mcp_server.py）只用它连接 policydb。
-- 可重复执行。用超级用户运行：
--   /opt/homebrew/opt/postgresql@18/bin/psql -d policydb -f rag/reader_role.sql
--
-- 只授 SELECT；会话默认只读、语句超时 15 秒。以后新建的表也自动授予 SELECT（由运行本脚本的账号建的表，应与建表、跑流水线的账号相同）。
-- 注意：本机 pg_hba.conf 对本机连接一律 trust，任何本机程序都能以超级用户身份连库。
-- 这个账号约束的是查询服务；Agent 用终端直接连库时仍不受约束。

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'policy_reader') THEN
        CREATE ROLE policy_reader LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END $$;

ALTER ROLE policy_reader SET default_transaction_read_only = on;
ALTER ROLE policy_reader SET statement_timeout = '15s';
ALTER ROLE policy_reader SET idle_in_transaction_session_timeout = '60s';
ALTER ROLE policy_reader CONNECTION LIMIT 8;

GRANT CONNECT ON DATABASE policydb TO policy_reader;
GRANT USAGE ON SCHEMA public TO policy_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO policy_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO policy_reader;   -- 不写 FOR ROLE 即当前账号
