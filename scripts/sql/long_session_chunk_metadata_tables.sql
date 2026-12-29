-- Long-session segmentation & chunk metadata tables (ADR 0038 / ADR 0039).
-- Immutable content payloads remain on NAS; all segmentation indices and
-- lightweight summaries are stored in MySQL. Times are UTC.

CREATE TABLE IF NOT EXISTS swe_conversation_archive_boundaries (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '内部自增主键',
    service_unit_key VARBINARY(256) NOT NULL COMMENT 'CMB_CAAS_SERVICEUNITID原值，标识共享同一NAS的服务单元',
    tenant_key VARBINARY(256) NOT NULL COMMENT '租户标识原值',
    source_key VARBINARY(256) NOT NULL COMMENT '来源标识原值',
    agent_key VARBINARY(256) NOT NULL COMMENT 'Agent/工作区标识',
    chat_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '外部Chat UUID',
    boundary_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '归档批次UUID，对应NAS <boundary_id>.jsonl',
    ordinal INT UNSIGNED NOT NULL COMMENT 'Chat内单调递增边界序号，从1开始',
    epoch BIGINT UNSIGNED NOT NULL COMMENT '所属Context Epoch，取代逐消息evidence map',
    archived_message_count INT UNSIGNED NOT NULL COMMENT '本批次归档消息数',
    first_message_id VARCHAR(256) NOT NULL COMMENT '批次首条消息ID',
    last_message_id VARCHAR(256) NOT NULL COMMENT '批次末条消息ID',
    first_timestamp VARCHAR(64) NULL COMMENT '批次首条消息时间戳',
    last_timestamp VARCHAR(64) NULL COMMENT '批次末条消息时间戳',
    created_at DATETIME(6) NOT NULL COMMENT '归档时间，UTC',
    PRIMARY KEY (id),
    UNIQUE KEY uq_archive_boundary_id (service_unit_key, tenant_key, source_key, agent_key, chat_id, boundary_id),
    UNIQUE KEY uq_archive_boundary_ord (service_unit_key, tenant_key, source_key, agent_key, chat_id, ordinal),
    KEY ix_archive_boundary_epoch (service_unit_key, tenant_key, source_key, agent_key, chat_id, epoch, ordinal)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COMMENT='长会话归档边界与分片元数据';

CREATE TABLE IF NOT EXISTS swe_conversation_archived_turns (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '内部自增主键',
    service_unit_key VARBINARY(256) NOT NULL COMMENT '服务单元标识',
    tenant_key VARBINARY(256) NOT NULL COMMENT '租户标识',
    source_key VARBINARY(256) NOT NULL COMMENT '来源标识',
    agent_key VARBINARY(256) NOT NULL COMMENT 'Agent/工作区标识',
    chat_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '外部Chat UUID',
    turn_id VARCHAR(128) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin NOT NULL COMMENT '轮次/问题ID',
    boundary_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '对应NAS <boundary_id>.turns.json',
    anchor_message_id VARCHAR(256) NULL COMMENT '锚点用户消息ID',
    status VARCHAR(32) NOT NULL COMMENT '终态状态',
    admission_order BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '准入顺序',
    capture_disabled TINYINT(1) NOT NULL DEFAULT 0 COMMENT '是否禁用可观测采集',
    question_preview VARCHAR(256) NULL COMMENT '问题短文本预览',
    turn_created_at VARCHAR(64) NULL COMMENT '轮次创建时间',
    archived_at DATETIME(6) NOT NULL COMMENT '归档时间，UTC',
    PRIMARY KEY (id),
    UNIQUE KEY uq_archived_turn (service_unit_key, tenant_key, source_key, agent_key, chat_id, turn_id),
    KEY ix_archived_turn_boundary (service_unit_key, tenant_key, source_key, agent_key, chat_id, boundary_id),
    KEY ix_archived_turn_order (service_unit_key, tenant_key, source_key, agent_key, chat_id, admission_order)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COMMENT='Schema-v2归档Turn索引与列表摘要';

CREATE TABLE IF NOT EXISTS swe_cron_session_chunk_heads (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '内部自增主键',
    service_unit_key VARBINARY(256) NOT NULL COMMENT '服务单元标识',
    tenant_key VARBINARY(256) NOT NULL COMMENT '租户标识',
    source_key VARBINARY(256) NOT NULL COMMENT '来源标识',
    agent_key VARBINARY(256) NOT NULL COMMENT 'Agent/工作区标识',
    session_stem VARBINARY(512) NOT NULL COMMENT '对应SafeJSONSession文件stem',
    active_generation CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '当前生效分块generation UUID',
    chunk_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '当前generation下分块数量',
    total_content_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计消息数',
    total_task_runs_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计task_runs数',
    total_task_messages_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '累计task_messages数',
    updated_at DATETIME(6) NOT NULL COMMENT '最近更新时间，UTC',
    PRIMARY KEY (id),
    UNIQUE KEY uq_cron_chunk_head (service_unit_key, tenant_key, source_key, agent_key, session_stem)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COMMENT='Cron长会话历史分块头元数据';

CREATE TABLE IF NOT EXISTS swe_cron_session_chunks (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '内部自增主键',
    service_unit_key VARBINARY(256) NOT NULL COMMENT '服务单元标识',
    tenant_key VARBINARY(256) NOT NULL COMMENT '租户标识',
    source_key VARBINARY(256) NOT NULL COMMENT '来源标识',
    agent_key VARBINARY(256) NOT NULL COMMENT 'Agent/工作区标识',
    session_stem VARBINARY(512) NOT NULL COMMENT '对应SafeJSONSession文件stem',
    generation CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '所属generation UUID',
    ordinal INT UNSIGNED NOT NULL COMMENT '分块顺序号，从0开始',
    chunk_id CHAR(36) CHARACTER SET ascii COLLATE ascii_bin NOT NULL COMMENT '对应NAS <chunk_id>.json',
    content_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本分块消息数',
    task_runs_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本分块task_runs数',
    task_messages_count INT UNSIGNED NOT NULL DEFAULT 0 COMMENT '本分块task_messages数',
    created_at DATETIME(6) NOT NULL COMMENT '创建时间，UTC',
    PRIMARY KEY (id),
    UNIQUE KEY uq_cron_chunk_ord (service_unit_key, tenant_key, source_key, agent_key, session_stem, generation, ordinal),
    UNIQUE KEY uq_cron_chunk_id (service_unit_key, tenant_key, source_key, agent_key, session_stem, generation, chunk_id)
) ENGINE=InnoDB ROW_FORMAT=DYNAMIC DEFAULT CHARSET=utf8mb4 COMMENT='Cron长会话历史分块明细索引';
