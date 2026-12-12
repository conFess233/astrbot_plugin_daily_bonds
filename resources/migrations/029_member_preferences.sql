-- 玩家自己的选择，独立于管理员名单。只保存改过的人；没有记录表示全部开启。
CREATE TABLE member_preferences (
  scope_id INTEGER NOT NULL REFERENCES scopes(id),
  user_id TEXT NOT NULL,
  join_member INTEGER NOT NULL DEFAULT 1 CHECK(join_member IN (0,1)),
  allow_force INTEGER NOT NULL DEFAULT 1 CHECK(allow_force IN (0,1)),
  show_rank INTEGER NOT NULL DEFAULT 1 CHECK(show_rank IN (0,1)),
  updated_at INTEGER NOT NULL,
  PRIMARY KEY(scope_id,user_id)
);
