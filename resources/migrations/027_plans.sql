-- 管理端写操作统一为“生成计划 → 提交”：计划编号同时是幂等键，
-- 取代原来按功能分开的预检表与请求去重表（都只保存短期数据）。
CREATE TABLE plans (
  id TEXT PRIMARY KEY,
  actor TEXT NOT NULL,
  kind TEXT NOT NULL,
  scope_id INTEGER,
  state TEXT NOT NULL CHECK(state IN ('ready','committing','done')),
  summary_json TEXT NOT NULL CHECK(json_valid(summary_json)),
  data_json TEXT NOT NULL CHECK(json_valid(data_json)),
  choices_hash TEXT,
  result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL
);

CREATE INDEX ix_plans_expiry ON plans(expires_at);

DROP TABLE web_request_dedup;
DROP TABLE web_admin_dedup;
DROP TABLE web_admin_preflights;
DROP TABLE web_admin_action_preflights;

-- 旧版未提交的导入与恢复预检无法在新流程里继续；批量传图草稿保留。
DELETE FROM maintenance_jobs WHERE kind='restore' OR (kind='import' AND expected_revision<>'batch_images');
