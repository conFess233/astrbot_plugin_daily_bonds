-- 群名只用于显示；收到带群名的消息或刷新成员列表时更新。
ALTER TABLE scopes ADD COLUMN group_name TEXT NOT NULL DEFAULT '';

-- 群配置预设：保存一份群级覆盖，可套用到其他群。
CREATE TABLE config_presets (
  name TEXT PRIMARY KEY,
  value_json TEXT NOT NULL CHECK(json_valid(value_json)),
  updated_at INTEGER NOT NULL,
  updated_by TEXT NOT NULL
);

-- 成员列表与历史筛选按操作人查找。
CREATE INDEX ix_operation_actor ON operation_log(scope_id,actor_id,created_at DESC);
