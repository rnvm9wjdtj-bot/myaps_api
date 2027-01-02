-- =====================================================
-- 监控模块数据库表建表脚本 (SQLite版本)
-- 版本: V001
-- 生成时间: 自动生成
-- 说明: 可重入脚本，支持重复执行和增量更新
--
-- 约定（重要）：
--   本脚本只负责 CREATE TABLE（含基础列），所有「后续新增列」及其索引
--   一律由 core/database.py 的 ensure_sqlite_monitor_tables() 通过
--   _ensure_column_exists + CREATE INDEX IF NOT EXISTS 幂等补齐。
--
--   原因：本脚本通过 cursor.executescript() 在老库上整体执行，是一个隐式事务。
--   若此处写入「引用后续新增列的索引」（如 trace_id / request_timestamp），
--   老库首次执行时该列尚不存在 → "no such column" → 整个 executescript 回滚，
--   连原本应新建的表（如 db_server_status_snapshots）也一起建不出来。
--   新增列 / 新索引请务必只在 core/database.py 里维护。
-- =====================================================

-- =====================================================
-- 1. API 请求记录表
-- =====================================================
CREATE TABLE IF NOT EXISTS api_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id VARCHAR(36),
    trace_id VARCHAR(20),
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    method VARCHAR(10) NOT NULL,
    path VARCHAR(512) NOT NULL,
    query_params TEXT,
    status_code INTEGER NOT NULL,
    response_time REAL NOT NULL,
    client_ip VARCHAR(64),
    user_agent TEXT,
    payload_size INTEGER,
    response_size INTEGER,
    request_body TEXT,
    response_body TEXT,
    is_slow INTEGER DEFAULT 0,
    slow_threshold REAL,
    is_error INTEGER DEFAULT 0,
    error_message TEXT,
    is_internal INTEGER DEFAULT 0
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_api_requests_timestamp ON api_requests(timestamp);
CREATE INDEX IF NOT EXISTS idx_api_requests_path ON api_requests(path);
CREATE INDEX IF NOT EXISTS idx_api_requests_status_code ON api_requests(status_code);
CREATE INDEX IF NOT EXISTS idx_api_requests_response_time ON api_requests(response_time);
CREATE INDEX IF NOT EXISTS idx_api_requests_is_slow ON api_requests(is_slow);
CREATE INDEX IF NOT EXISTS idx_api_requests_is_error ON api_requests(is_error);
CREATE INDEX IF NOT EXISTS idx_api_requests_is_internal ON api_requests(is_internal);
CREATE INDEX IF NOT EXISTS idx_api_requests_request_id ON api_requests(request_id);
-- 注：trace_id 是后续通过 ALTER TABLE 增量补列的字段，老库在首次执行本脚本时该列尚不存在，
-- 若在此处创建索引会触发 "no such column: trace_id" 并导致整个 executescript 回滚。
-- 该索引由 core/database.py 的 ensure_sqlite_monitor_tables() 在补列完成后幂等创建。
CREATE INDEX IF NOT EXISTS idx_api_requests_client_ip ON api_requests(client_ip);
CREATE INDEX IF NOT EXISTS idx_api_requests_method ON api_requests(method);
CREATE INDEX IF NOT EXISTS idx_api_requests_timestamp_status ON api_requests(timestamp, status_code);

-- =====================================================
-- 2. 对外 HTTP 请求记录表
-- =====================================================
CREATE TABLE IF NOT EXISTS outbound_api_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id VARCHAR(20),
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    request_timestamp DATETIME,
    method VARCHAR(10) NOT NULL,
    url TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    duration REAL NOT NULL,
    request_headers TEXT,
    payload_size INTEGER,
    response_size INTEGER,
    request_body TEXT,
    response_headers TEXT,
    response_body TEXT,
    error_message TEXT,
    module VARCHAR(255),
    is_error INTEGER DEFAULT 0,
    is_slow INTEGER DEFAULT 0,
    is_internal INTEGER DEFAULT 0
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_outbound_timestamp ON outbound_api_requests(timestamp);
-- 注：request_timestamp / trace_id 是后续通过 ALTER TABLE 增量补列的字段，老库首次执行本脚本时列尚不存在，
-- 在此创建索引会触发 "no such column" 并导致整个 executescript 回滚。
-- 对应索引由 core/database.py 的 ensure_sqlite_monitor_tables() 在补列完成后幂等创建。
CREATE INDEX IF NOT EXISTS idx_outbound_module ON outbound_api_requests(module);
CREATE INDEX IF NOT EXISTS idx_outbound_status_code ON outbound_api_requests(status_code);
CREATE INDEX IF NOT EXISTS idx_outbound_is_error ON outbound_api_requests(is_error);
CREATE INDEX IF NOT EXISTS idx_outbound_is_slow ON outbound_api_requests(is_slow);
CREATE INDEX IF NOT EXISTS idx_outbound_is_internal ON outbound_api_requests(is_internal);
CREATE INDEX IF NOT EXISTS idx_outbound_method ON outbound_api_requests(method);
CREATE INDEX IF NOT EXISTS idx_outbound_timestamp_status ON outbound_api_requests(timestamp, status_code);

-- =====================================================
-- 3. 系统日志表
-- =====================================================
CREATE TABLE IF NOT EXISTS system_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id VARCHAR(20),
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    level VARCHAR(10) NOT NULL,
    module VARCHAR(255) NOT NULL,
    function VARCHAR(255) NOT NULL,
    line_number INTEGER NOT NULL,
    message TEXT NOT NULL,
    details TEXT,
    stack_trace TEXT,
    process_id INTEGER,
    thread_id INTEGER,
    thread_name VARCHAR(255)
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_logs_timestamp ON system_logs(timestamp);
-- 注：system_logs.trace_id 是后续通过 ALTER TABLE 增量补列的字段，老库首次执行本脚本时列尚不存在，
-- 在此创建索引会触发 "no such column: trace_id" 并导致整个 executescript 回滚。
-- idx_logs_trace_id 由 core/database.py 的 ensure_sqlite_monitor_tables() 在补列完成后幂等创建。
CREATE INDEX IF NOT EXISTS idx_logs_level ON system_logs(level);
CREATE INDEX IF NOT EXISTS idx_logs_module ON system_logs(module);
CREATE INDEX IF NOT EXISTS idx_logs_function ON system_logs(function);
CREATE INDEX IF NOT EXISTS idx_logs_timestamp_level ON system_logs(timestamp, level);

-- =====================================================
-- 4. Binlog 位置记录表
-- =====================================================
CREATE TABLE IF NOT EXISTS binlog_positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    server_id VARCHAR(255) NOT NULL,
    log_file VARCHAR(255) NOT NULL,
    log_pos INTEGER NOT NULL,
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_binlog_server_id ON binlog_positions(server_id);

-- =====================================================
-- 5. 已处理事件记录表（用于去重）
-- =====================================================
CREATE TABLE IF NOT EXISTS processed_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id VARCHAR(512) UNIQUE NOT NULL,
    log_file VARCHAR(255) NOT NULL,
    log_pos INTEGER NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    table_name VARCHAR(255) NOT NULL,
    database_name VARCHAR(255) NOT NULL,
    processed_at DATETIME DEFAULT CURRENT_TIMESTAMP
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_events_event_id ON processed_events(event_id);
CREATE INDEX IF NOT EXISTS idx_events_log_file_pos ON processed_events(log_file, log_pos);
CREATE INDEX IF NOT EXISTS idx_events_processed_at ON processed_events(processed_at);

-- =====================================================
-- 6. 失败操作记录表
-- =====================================================
CREATE TABLE IF NOT EXISTS failed_operations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    operation_id VARCHAR(64) UNIQUE NOT NULL,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    db_name VARCHAR(100) NOT NULL,
    function_name VARCHAR(255) NOT NULL,
    args_json TEXT NOT NULL,
    kwargs_json TEXT NOT NULL,
    error_message TEXT NOT NULL,
    error_type VARCHAR(255) NOT NULL,
    status VARCHAR(50) DEFAULT 'pending',
    retry_count INTEGER DEFAULT 0,
    max_retries INTEGER DEFAULT 10,
    last_retry_time DATETIME,
    next_retry_time DATETIME,
    event_type VARCHAR(100),
    event_data TEXT,
    metadata TEXT
);

-- 索引（幂等创建）
CREATE INDEX IF NOT EXISTS idx_failed_timestamp ON failed_operations(timestamp);
CREATE INDEX IF NOT EXISTS idx_failed_db_name_status ON failed_operations(db_name, status);
CREATE INDEX IF NOT EXISTS idx_failed_next_retry_status ON failed_operations(next_retry_time, status);
CREATE INDEX IF NOT EXISTS idx_failed_event_type ON failed_operations(event_type);

-- =====================================================
-- 7. 版本管理表
-- =====================================================
CREATE TABLE IF NOT EXISTS schema_version (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version VARCHAR(16) UNIQUE NOT NULL,
    applied_at DATETIME DEFAULT CURRENT_TIMESTAMP,
    description TEXT,
    sql_scripts TEXT,
    status VARCHAR(16) DEFAULT 'applied'
);

-- =====================================================
-- 8. 监控操作审计表（受保护端点写操作 + 登录事件）
-- =====================================================
CREATE TABLE IF NOT EXISTS monitor_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts DATETIME DEFAULT CURRENT_TIMESTAMP,
    actor VARCHAR(100) NOT NULL,        -- 用户名 / om / anonymous
    method VARCHAR(10) NOT NULL,        -- GET/POST/PUT/DELETE
    path VARCHAR(512) NOT NULL,        -- 请求路径
    status INTEGER NOT NULL,            -- 响应状态码
    ip VARCHAR(64),                     -- 客户端 IP
    detail TEXT                         -- 简要参数摘要
);

-- 索引（幂等创建，引用的都是本表原有列，可留在 SQL 脚本）
CREATE INDEX IF NOT EXISTS idx_audit_ts ON monitor_audit_log(ts);
CREATE INDEX IF NOT EXISTS idx_audit_actor ON monitor_audit_log(actor);
CREATE INDEX IF NOT EXISTS idx_audit_path ON monitor_audit_log(path);

-- =====================================================
-- 记录版本（幂等）
-- =====================================================
INSERT OR IGNORE INTO schema_version (version, description, sql_scripts)
VALUES (
    'V001',
    '初始化监控模块表结构：api_requests, outbound_api_requests, system_logs, binlog_positions, processed_events, failed_operations',
    'monitor_tables.sql V001'
);

-- =====================================================
-- 8. MySQL 实例级服务端指标快照表（SHOW GLOBAL STATUS / INNODB_METRICS 差分）
-- =====================================================
CREATE TABLE IF NOT EXISTS db_server_status_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    instance_host VARCHAR(255),
    instance_port INTEGER,
    db_version VARCHAR(64),
    uptime_seconds BIGINT,
    managed_schemas TEXT,
    threads_connected INTEGER,
    threads_running INTEGER,
    max_used_connections INTEGER,
    max_connections INTEGER,
    connections_total BIGINT,
    aborted_connects_total BIGINT,
    aborted_clients_total BIGINT,
    questions_total BIGINT,
    slow_queries_total BIGINT,
    interval_seconds REAL,
    connections_delta INTEGER,
    aborted_connects_delta INTEGER,
    aborted_clients_delta INTEGER,
    aborted_connect_ratio REAL,
    ratio_sample_eligible INTEGER,
    roll_window_seconds REAL,
    roll_connections_delta INTEGER,
    roll_aborted_connects_delta INTEGER,
    roll_aborted_connect_ratio REAL,
    roll_sample_eligible INTEGER,
    peer_address_errors_total BIGINT,
    peer_address_errors_delta BIGINT,
    roll_peer_address_errors_delta BIGINT,
    questions_delta BIGINT,
    questions_rate REAL,
    slow_queries_delta BIGINT,
    deadlocks_delta BIGINT,
    lock_timeouts_delta BIGINT,
    row_lock_waits_delta BIGINT,
    buffer_pool_wait_free_delta BIGINT,
    data_pending_fsyncs INTEGER,
    redo_pending_fsyncs INTEGER,
    redo_pending_writes INTEGER,
    buffer_pool_size_bytes BIGINT,
    buffer_pool_pages_total INTEGER,
    long_query_time REAL,
    digest_collected INTEGER DEFAULT 0,
    collect_error TEXT
);

CREATE INDEX IF NOT EXISTS idx_db_srv_status_ts ON db_server_status_snapshots(timestamp);

-- =====================================================
-- 9. MySQL performance_schema digest 模板快照表（全来源 Top-N）
-- =====================================================
CREATE TABLE IF NOT EXISTS db_digest_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    snapshot_id INTEGER,
    schema_name VARCHAR(128),
    managed INTEGER DEFAULT 0,
    digest VARCHAR(64) NOT NULL,
    digest_text TEXT,
    count_star BIGINT,
    avg_timer_ms REAL,
    max_timer_ms REAL,
    sum_timer_ms REAL,
    first_seen DATETIME,
    last_seen DATETIME,
    last_seen_age_hours REAL,
    rows_examined BIGINT,
    rows_sent BIGINT,
    no_index_used BIGINT,
    rank_avg INTEGER,
    rank_sum INTEGER
);

CREATE INDEX IF NOT EXISTS idx_db_digest_ts ON db_digest_snapshots(timestamp);
CREATE INDEX IF NOT EXISTS idx_db_digest_schema ON db_digest_snapshots(schema_name);
CREATE INDEX IF NOT EXISTS idx_db_digest_digest ON db_digest_snapshots(digest);
CREATE INDEX IF NOT EXISTS idx_db_digest_last_seen ON db_digest_snapshots(last_seen);
CREATE INDEX IF NOT EXISTS idx_db_digest_snapshot ON db_digest_snapshots(snapshot_id);

-- 10. 公网撞库扫描源 IP 快照表（performance_schema.host_cache 按来源 IP 聚合认证失败）
-- =====================================================
CREATE TABLE IF NOT EXISTS db_bruteforce_source_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
    snapshot_id INTEGER,
    host VARCHAR(255) NOT NULL,
    auth_errors BIGINT,
    auth_errors_delta BIGINT,
    handshake_errors BIGINT,
    connect_errors BIGINT,
    first_seen DATETIME,
    last_seen DATETIME,
    last_seen_age_hours REAL
);

CREATE INDEX IF NOT EXISTS idx_db_bruteforce_ts ON db_bruteforce_source_snapshots(timestamp);
CREATE INDEX IF NOT EXISTS idx_db_bruteforce_host ON db_bruteforce_source_snapshots(host);
CREATE INDEX IF NOT EXISTS idx_db_bruteforce_snapshot ON db_bruteforce_source_snapshots(snapshot_id);

-- =====================================================
-- 完成提示与验证
-- =====================================================
-- 验证建表结果（执行此查询以确认所有表已创建）
SELECT name FROM sqlite_master WHERE type='table' ORDER BY name;
SELECT 'Schema version applied: ' || version AS result FROM schema_version ORDER BY applied_at DESC LIMIT 1;