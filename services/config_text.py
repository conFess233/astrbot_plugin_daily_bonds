"""配置项在管理页上的文字：名称、说明、可选值名称、单位、分组与显示条件。

与 ``config_schema`` 的字段声明按路径一一对应；缺少名称时测试会失败。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, slots=True)
class When:
    """前置条件：``path`` 的值满足时才显示；``note`` 是收起时的说明。"""

    path: str
    test: Literal["equals", "not_equals", "above"]
    value: Any
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "test": self.test,
            "value": self.value,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class FieldText:
    label: str
    hint: str = ""
    unit: str = ""
    advanced: bool = False
    options: tuple[tuple[str, str], ...] = ()
    when: tuple[When, ...] = ()


SECTIONS: dict[str, str] = {
    "modes": "玩法",
    "basic": "基础与准入",
    "commands": "指令",
    "stats": "统计与权重",
    "display": "展示与回复形式",
    "ai": "AI",
    "system": "运行与存储",
    "messages": "回复文案",
}
_SECTION_OF_ROOT = {
    "modes": "modes",
    "commands": "commands",
    "statistics": "stats",
    "weights": "stats",
    "display": "display",
    "render": "display",
    "llm": "ai",
    "llm_replies": "ai",
    "sentiment": "ai",
    "llm_tool": "ai",
    "members": "system",
    "history": "system",
    "resources": "system",
    "batch_import": "system",
    "messages": "messages",
}

MODE_LABELS = {"wife": "今日老婆", "husband": "今日老公", "member": "娶群友"}

ACTION_LABELS: dict[str, str] = {
    "draw_wife": "抽老婆",
    "draw_husband": "抽老公",
    "draw_member": "娶群友",
    "steal_wife": "抢老婆",
    "steal_husband": "抢老公",
    "steal_member": "抢群友",
    "force_member": "强娶",
    "gift_wife": "送老婆",
    "gift_husband": "送老公",
    "gift_member": "送群友",
    "divorce_character": "离婚",
    "divorce_wife": "离婚老婆",
    "divorce_husband": "离婚老公",
    "divorce_member": "踹群友",
    "list_characters": "老婆列表",
    "list_husband": "老公列表",
    "list_members": "群友列表",
    "rank_intimacy": "亲密度排行（全群）",
    "rank_my_intimacy": "我的亲密度排行",
    "rank_activity": "活跃度排行",
    "rank_force": "被强娶排行",
    "gift_accept": "接受赠送",
    "gift_reject": "拒绝赠送",
    "gift_cancel": "取消赠送",
    "query_affection": "亲密度查询",
    "my_status": "我的姻缘",
    "help": "姻缘帮助",
    "my_collection": "我的图鉴",
    "character_info": "角色信息",
    "group_stats": "本群统计",
    "character_list": "角色列表",
    "group_rules": "本群规则",
    "my_settings": "姻缘设置",
}

_ACCESS_OPTIONS = (
    ("unrestricted", "不限制"),
    ("blacklist", "黑名单"),
    ("whitelist", "白名单"),
)
_RENDER_OPTIONS = (("inherit", "跟随默认形式"), ("card", "卡片"), ("text", "纯文本"))
_T = FieldText


def _mode_texts() -> dict[str, FieldText]:
    """三种玩法共用的文字；``@`` 在展开时换成当前玩法的路径。"""

    steal = When("@steal_enabled", "equals", True, "抢夺已关闭")
    gift = When("@gift_enabled", "equals", True, "赠送已关闭")
    force = When("@force_limit", "above", 0, "强娶次数为 0，已关闭强娶")
    return {
        "enabled": _T("启用玩法", "关闭玩法不会清空已配置的数值。"),
        "capacity": _T(
            "持有上限",
            "所有来源（抽取、指定、抢夺、赠送）共用，同时是每周期普通抽取次数。",
            "个",
        ),
        "steal_enabled": _T("允许抢夺"),
        "steal_probability": _T("抢夺成功率", "单次抢夺的基础成功率。", "%"),
        "steal_attempt_limit": _T("抢夺次数", "每周期尝试次数，0 表示不限。", "次"),
        "steal_cooldown_seconds": _T("抢夺冷却", "", "秒", when=(steal,)),
        "stolen_limit": _T(
            "被抢次数上限",
            "每人每周期最多被抢走几次，0 表示不限。",
            "次",
            when=(steal,),
        ),
        "steal_intimacy_bonus": _T(
            "每点亲密度增加成功率",
            "0～1；成功率 = 基础成功率 + 抢夺者对持有者的亲密度 × 此值。0 关闭加成。",
            advanced=True,
            when=(steal,),
        ),
        "steal_probability_max": _T(
            "加成后的成功率上限",
            "只限制加成后的成功率，基础成功率更高时以基础成功率为准。",
            "%",
            advanced=True,
            when=(
                steal,
                When("@steal_intimacy_bonus", "above", 0, "未开启亲密度加成"),
            ),
        ),
        "gift_enabled": _T("允许赠送"),
        "gift_mode": _T(
            "赠送方式",
            options=(("direct", "直接赠送"), ("confirm", "等待确认")),
            when=(gift,),
        ),
        "gift_timeout_seconds": _T(
            "赠送确认超时",
            "",
            "秒",
            when=(
                gift,
                When("@gift_mode", "equals", "confirm", "直接赠送，无需确认"),
            ),
        ),
        "divorce_enabled": _T("允许离婚或踹群友"),
        "divorce_limit": _T(
            "离婚次数上限",
            "每周期次数，0 表示不限。",
            "次",
            when=(When("@divorce_enabled", "equals", True, "离婚已关闭"),),
        ),
        "pool_ids": _T(
            "启用的角色池", "全部不选时没有可抽取的角色；只影响之后的抽取。"
        ),
        "designated_limit": _T(
            "每周期指定次数",
            "0 关闭指定。失败不扣次数；指定得到的关系占用持有上限，当天受保护。",
            "次",
        ),
        "designated_unique": _T(
            "指定角色只能拥有一段关系",
            "开启时，已有有效关系的角色不能再次指定；只影响之后的指定。",
            when=(When("@designated_limit", "above", 0, "指定次数为 0，已关闭指定"),),
        ),
        "force_limit": _T(
            "每周期强娶次数", "0 关闭强娶。失败也消耗次数，不占普通抽取次数。", "次"
        ),
        "force_probability": _T(
            "强娶成功率", "单次强娶的基础成功率。", "%", when=(force,)
        ),
        "force_intimacy_bonus": _T(
            "每点亲密度增加成功率",
            "0～1；成功率 = 基础成功率 + 你对对方的亲密度 × 此值。0.001 表示 100 点亲密度加 10%，0 关闭加成。",
            advanced=True,
            when=(force,),
        ),
        "force_probability_max": _T(
            "加成后的成功率上限",
            "同时限制亲密度加成与失败保底；基础成功率更高时以基础成功率为准。",
            "%",
            advanced=True,
            when=(force,),
        ),
        "force_pity_step": _T(
            "失败保底每次增加成功率",
            "对同一个人每连续失败一次，下次成功率增加此值；成功后清零，跨天累计。0 关闭。文案可用 {pity_bonus} 显示本次加成。",
            "%",
            advanced=True,
            when=(force,),
        ),
    }


_MEMBER_ONLY = ("force_",)
_CHARACTER_ONLY = ("pool_ids", "designated_")


def _statistics_texts() -> dict[str, FieldText]:
    intimacy = When("statistics.intimacy_enabled", "equals", True, "未记录亲密度")
    return {
        "statistics.intimacy_enabled": _T("记录亲密度"),
        "statistics.activity_enabled": _T("记录活跃度"),
        "statistics.mention_active_points": _T("主动 @ 加分", when=(intimacy,)),
        "statistics.mention_passive_points": _T("被 @ 加分", when=(intimacy,)),
        "statistics.reply_active_points": _T(
            "回复别人加分",
            "同一条消息里也 @ 了对方时只按 @ 计。0 关闭。",
            when=(intimacy,),
        ),
        "statistics.reply_passive_points": _T(
            "被回复加分",
            "依赖 AstrBot 取回被回复的原消息，取不到时不计分。",
            when=(intimacy,),
        ),
        "statistics.poke_active_points": _T("主动戳一戳加分", when=(intimacy,)),
        "statistics.poke_passive_points": _T("被戳一戳加分", when=(intimacy,)),
        "statistics.activity_window_days": _T(
            "活跃度窗口",
            "排行与抽取权重统计最近多少天。",
            "天",
            when=(When("statistics.activity_enabled", "equals", True, "未记录活跃度"),),
        ),
        "statistics.intimacy_decay_percent": _T(
            "亲密度每日衰减",
            "每天一次按比例扣减（至少减 1 分），减到 0 的记录删除。影响排行、成功率加成和抽取权重。0 关闭。",
            "%",
            advanced=True,
            when=(intimacy,),
        ),
        "statistics.intimacy_decay_idle_days": _T(
            "多少天无互动后开始衰减",
            "只衰减这么多天内没有新互动的记录，0 表示全部衰减。",
            "天",
            advanced=True,
            when=(
                When("statistics.intimacy_decay_percent", "above", 0, "未开启每日衰减"),
            ),
        ),
        "weights.base": _T(
            "基础权重",
            "娶群友时每位候选人的权重由你对 ta 的亲密度算出（在基础与最大权重之间），再乘活跃系数；亲密度为 0 时等于此值。",
            advanced=True,
        ),
        "weights.maximum": _T("最大权重", advanced=True),
        "weights.curve": _T(
            "亲密度权重曲线",
            "对数：亲密度低时涨得快，越高越平缓；线性：每点亲密度增加固定权重。",
            advanced=True,
            options=(("log", "对数（推荐）"), ("linear", "线性")),
        ),
        "weights.per_intimacy_point": _T(
            "每点亲密度增加权重",
            "权重 = min(最大权重, 基础权重 + 亲密度 × 此值)。",
            advanced=True,
            when=(When("weights.curve", "equals", "linear", "对数曲线下不使用"),),
        ),
        "weights.log_full_points": _T(
            "达到最大权重的亲密度",
            "亲密度到这个值时权重达到最大。",
            advanced=True,
            when=(When("weights.curve", "equals", "log", "线性曲线下不使用"),),
        ),
        "weights.activity_floor": _T(
            "零活跃成员的权重系数",
            "大于 0、不超过 1；窗口内每天都活跃的成员系数为 1，完全不活跃的为此值。",
            advanced=True,
        ),
    }


def _ai_texts() -> dict[str, FieldText]:
    allowed = When("llm_tool.enabled", "equals", True, "没有开放给聊天模型")

    def tool(label: str, hint: str = "", *, advanced: bool = True) -> FieldText:
        return _T(label, hint, advanced=advanced, when=(allowed,))

    on = When("sentiment.enabled", "equals", True, "好感度评估未开启")

    def sentiment(
        label: str,
        hint: str = "",
        unit: str = "",
        *,
        advanced: bool = True,
        **extra: Any,
    ) -> FieldText:
        return _T(label, hint, unit, advanced=advanced, when=(on,), **extra)

    return {
        "llm.provider_mode": _T(
            "模型来源",
            "跟随当前会话：使用该群正在用的聊天模型；指定模型：按勾选顺序依次尝试，前一个失败或超时再用下一个。",
            options=(("follow", "跟随当前会话"), ("custom", "指定模型")),
        ),
        "llm.provider_ids": _T(
            "指定的模型",
            "勾选的顺序就是回退顺序，最多 5 个。",
            when=(When("llm.provider_mode", "equals", "custom", "跟随当前会话"),),
        ),
        "llm.persona_mode": _T(
            "人格来源",
            "人格只作为文风参考；跟随时读取该群配置文件的默认人格，不含对话中临时切换的人格。",
            options=(
                ("follow", "跟随当前会话"),
                ("custom", "指定人格"),
                ("none", "不加载人格"),
            ),
        ),
        "llm.persona_id": _T(
            "指定的人格",
            when=(When("llm.persona_mode", "equals", "custom", "未指定人格"),),
        ),
        "llm.group_calls_per_minute": _T(
            "每群每分钟调用上限",
            "AI 文案与好感度评估合计；超出时文案改发预设，评估顺延到下一轮。",
            "次",
        ),
        "llm.total_timeout_seconds": _T(
            "每条回复最多等待", "超时改发预设文案。", "秒", advanced=True
        ),
        "llm.call_timeout_seconds": _T(
            "单个模型超时",
            "不大于总等待时间；超时后换下一个模型。",
            "秒",
            advanced=True,
        ),
        "llm.max_concurrency": _T(
            "同时调用上限",
            "已满时直接发预设文案，不排队；好感度评估不占这些名额。",
            "个",
            advanced=True,
        ),
        "llm_replies.system_prompt": _T(
            "文案系统提示词",
            "留空使用内置提示词。可用变量 {max_chars}，字面大括号写 {{ 或 }}。无论怎么改，输出都会清理 @、链接和 QQ 号。",
            advanced=True,
        ),
        "llm_replies.style_prompt": _T(
            "文风要求", "可选，追加给模型，例如“像相声捧哏一样夸张”。"
        ),
        "llm_replies.use_examples": _T(
            "把预设文案作为示例发给模型",
            "预设里的数字和情节容易被照搬；建议改用每条回复自己的 AI 提示词描述风格。",
            advanced=True,
        ),
        "llm_replies.max_chars": _T("文案字数上限", "超出视为失败并改发预设。", "字"),
        "llm_tool.enabled": _T(
            "允许聊天模型查询姻缘数据",
            "用户直接问机器人“我今天老婆是谁”“本群 CP 榜”时，模型可以查询本插件的数据来回答。只能查询，不能抽取或修改；每次对话会多占约 300 个 token。",
        ),
        "llm_tool.others_intimacy": tool(
            "允许查询别人之间的亲密度",
            "关闭时只能查提问者自己和别人的亲密度。",
            advanced=False,
        ),
        "llm_tool.actions.status": tool("查询：某人的关系与剩余次数"),
        "llm_tool.actions.lookup": tool("查询：谁持有某个角色或群友"),
        "llm_tool.actions.pair": tool("查询：两人的亲密度"),
        "llm_tool.actions.ranking": tool("查询：本群排行"),
        "llm_tool.actions.recent": tool("查询：最近发生的事"),
        "llm_tool.actions.catalog": tool("查询：角色与角色池"),
        "llm_tool.actions.collection": tool("查询：图鉴进度"),
        "llm_tool.actions.rules": tool("查询：玩法规则"),
        "sentiment.enabled": _T(
            "AI 好感度评估",
            "开启后，本群聊天原文会发送给所选模型的提供方，用于判断谁在对谁说话及态度，并据此加减亲密度；原文只在内存中暂存，不写入磁盘；磁盘上只保留每次评估的加减分，可在“成员 → AI 评估”中按人查看和撤回。关闭本开关后立即停止收集并清空暂存，已有的分数不变。",
        ),
        "sentiment.mode": sentiment(
            "加减方式",
            "只加不减适合互损、玩梗多的群。",
            advanced=False,
            options=(("bidirectional", "可加可减"), ("positive_only", "只加不减")),
        ),
        "sentiment.extra_prompt": sentiment(
            "本群语境说明",
            "可选，告诉模型本群的说话习惯，例如“群里互称‘老婆’是玩笑”。只作为补充，不改变判断规则。",
            advanced=False,
        ),
        "sentiment.daily_cap": sentiment(
            "每对每天加减上限",
            "加分、扣分各自的上限，0 表示不限。",
            "分",
            advanced=False,
        ),
        "sentiment.send_names": sentiment(
            "发送群名片和昵称",
            "关闭后只发送 P1、P2 这样的代号；QQ 号始终不发送。",
            advanced=False,
        ),
        "sentiment.base_points": sentiment(
            "隐式对话底分",
            "没有 @ 或回复、由模型判断出的对话的互动底分；有 @ 或回复的对话已有固定分。",
            "分",
        ),
        "sentiment.attitude_factor": sentiment(
            "态度分系数", "态度分（-3～3）乘以此值后计入。"
        ),
        "sentiment.passive_ratio": sentiment(
            "被说话方加分比例", "0～1；加分时被说话的人对说话人也按比例加分，0 不加。"
        ),
        "sentiment.min_confidence": sentiment(
            "最低对象把握", "0～1；模型对“说话对象”的把握低于此值的隐式对话不计分。"
        ),
        "sentiment.diminish_after": sentiment(
            "当天累计多少分后减半", "0 不递减。", "分"
        ),
        "sentiment.name_min_chars": sentiment(
            "点名的最短名称长度",
            "消息里出现这么长以上的群名片或昵称时，作为“点名”提示交给模型。",
            "字",
        ),
        "sentiment.adjacency_seconds": sentiment(
            "接话判断时间",
            "某人刚说完话、这么多秒内只有两人在聊时，把接话的人当作可能在回应他；0 关闭。",
            "秒",
        ),
        "sentiment.min_chars": sentiment(
            "参与态度评分的最短字数", "更短的消息（如“嗯”“1”）不参与态度评分。", "字"
        ),
        "sentiment.batch_interval_seconds": sentiment(
            "评估间隔", "最早的未评估消息等待这么久后发起一次评估。", "秒"
        ),
        "sentiment.batch_max_messages": sentiment(
            "积累多少条立即评估", "条数越多，模型越慢、越容易超时。", "条"
        ),
        "sentiment.call_timeout_seconds": sentiment(
            "每批评估超时",
            "与聊天回复的超时分开计算；全部模型超时则本批不计分。",
            "秒",
        ),
        "sentiment.buffer_max_messages": sentiment(
            "每群暂存上限", "超出时丢弃最旧的消息。", "条"
        ),
        "sentiment.global_buffer_max_messages": sentiment(
            "全部群暂存上限", "超出时先删最久没有新消息的群。", "条"
        ),
        "sentiment.context_messages": sentiment(
            "附带上下文条数", "上一批末尾的消息，只作上下文，不重复计分。", "条"
        ),
        "sentiment.message_max_chars": sentiment("每条消息最多字数", "", "字"),
    }


def _system_texts() -> dict[str, FieldText]:
    def advanced(label: str, hint: str = "", unit: str = "") -> FieldText:
        return _T(label, hint, unit, advanced=True)

    return {
        "members.cache_ttl_seconds": advanced(
            "群成员缓存", "过期后的下一条消息会重新拉取成员列表。", "秒"
        ),
        "history.retention_days": _T(
            "历史保留天数", "操作历史、已结束的关系与周期的保留时间。", "天"
        ),
        "resources.backup_keep_count": _T(
            "完整备份保留数量", "超出时删除最旧的完整备份。", "个"
        ),
        "resources.http_timeout_seconds": advanced("HTTP 超时", "", "秒"),
        "resources.image_max_bytes": advanced("单图大小上限", "", "字节"),
        "resources.image_max_pixels": advanced("单图像素上限", "", "像素"),
        "resources.import_max_bytes": advanced(
            "角色包大小上限", "只限制角色包导入，不影响备份恢复。", "字节"
        ),
        "resources.import_max_entries": advanced("角色包条目上限", "", "项"),
        "resources.import_max_expanded_bytes": advanced(
            "角色包解压上限", "不小于角色包大小上限。", "字节"
        ),
        "resources.restore_max_bytes": advanced(
            "备份恢复大小上限", "只限制恢复完整备份，与角色包导入无关。", "字节"
        ),
        "resources.restore_max_entries": advanced("备份恢复文件数上限", "", "项"),
        "resources.restore_max_expanded_bytes": advanced(
            "备份恢复解压上限", "不小于备份恢复大小上限。", "字节"
        ),
        "resources.text_chunk_chars": advanced("长文本分片字符数", "", "字"),
        "resources.pending_invites_per_user": advanced("每人待处理赠送上限", "", "条"),
        "resources.avatar_cache_ttl_seconds": advanced("头像缓存时间", "", "秒"),
        "resources.avatar_cache_max_entries": advanced("头像缓存人数上限", "", "人"),
        "resources.dedupe_retention_days": advanced("消息去重记录保留天数", "", "天"),
        "resources.download_concurrency": advanced("并发下载数", "", "个"),
        "batch_import.male_keywords": advanced(
            "男性角色关键词", "批量传图时用来判断新角色的性别。"
        ),
        "batch_import.female_keywords": advanced(
            "女性角色关键词", "批量传图时用来判断新角色的性别。"
        ),
        "batch_import.male_pool_id": advanced("新男性角色默认加入的角色池"),
        "batch_import.female_pool_id": advanced("新女性角色默认加入的角色池"),
    }


def _texts() -> dict[str, FieldText]:
    result = {
        "schema_version": _T("配置格式版本"),
        "enabled": _T("启用插件", "群里单独关闭时，只有该群停用。"),
        "access.groups.mode": _T("群准入", options=_ACCESS_OPTIONS),
        "access.groups.ids": _T(
            "群名单",
            "同一个群有多个机器人时分别添加。",
            when=(
                When("access.groups.mode", "not_equals", "unrestricted", "不限制群"),
            ),
        ),
        "access.users.mode": _T("用户准入", options=_ACCESS_OPTIONS),
        "access.users.ids": _T(
            "用户名单",
            "每行一个 QQ 号；白名单为空时会拒绝所有人。",
            when=(
                When("access.users.mode", "not_equals", "unrestricted", "不限制用户"),
            ),
        ),
        "access.extra_bot_ids": _T(
            "其他机器人 QQ 号", "每行一个；这些账号不参与玩法和统计。"
        ),
        "access.extra_admin_ids": _T(
            "额外的指令管理员",
            "每行一个 QQ 号，可使用“/设置老婆”指令；不影响管理页权限。",
        ),
        "reset.timezone": _T("时区"),
        "reset.time": _T("每日重置时间", "当前周期结束后生效。"),
        "commands.allow_bare": _T("直接发送关键词", "例如“今日老婆”。"),
        "commands.allow_leading_bot_mention": _T("消息开头 @机器人"),
        "commands.allow_host_prefix": _T("AstrBot 唤醒前缀", "例如“/今日老婆”。"),
        "commands.extra_prefixes": _T("额外前缀", "每行一个。"),
        "commands.cooldown_seconds": _T(
            "指令冷却", "每人两次指令之间的最短间隔，0 关闭。", "秒"
        ),
        "commands.keywords": _T("指令关键词", "每行一个别名，至少一项。"),
        "display.pagination_enabled": _T("列表分页"),
        "display.page_size": _T(
            "每页条数",
            "",
            "条",
            when=(When("display.pagination_enabled", "equals", True, "未开启分页"),),
        ),
        "display.intimacy_rank_enabled": _T("亲密度排行"),
        "display.activity_rank_enabled": _T("活跃度排行"),
        "display.force_rank_enabled": _T("被强娶排行"),
        "display.rank_merge_rows": _T(
            "每张卡片最多行数",
            "超出时分成多张；排行每张最多 50 行。",
            "行",
            advanced=True,
        ),
        "messages": _T("回复文案"),
        "render.mode": _T(
            "默认回复形式",
            "卡片由 AstrBot 的 t2i 服务渲染，会把群名片、头像和角色图发送到该服务；渲染失败时自动改发文字。",
            options=(("card", "卡片"), ("text", "纯文本")),
        ),
        "render.quote_default": _T(
            "默认引用触发消息", "单条回复可以单独改成引用或不引用。"
        ),
    }
    for kind, label in (
        ("draw", "抽取结果"),
        ("status", "我的姻缘"),
        ("help", "姻缘帮助"),
        ("list", "关系列表"),
        ("rank", "排行"),
        ("affection", "亲密度查询"),
        ("collection", "我的图鉴"),
    ):
        result[f"render.types.{kind}"] = _T(
            label, advanced=True, options=_RENDER_OPTIONS
        )
    for mode in MODE_LABELS:
        for key, text in _mode_texts().items():
            if key.startswith(_MEMBER_ONLY if mode != "member" else _CHARACTER_ONLY):
                continue
            result[f"modes.{mode}.{key}"] = FieldText(
                text.label,
                text.hint,
                text.unit,
                text.advanced,
                text.options,
                tuple(
                    When(
                        item.path.replace("@", f"modes.{mode}."),
                        item.test,
                        item.value,
                        item.note,
                    )
                    for item in text.when
                ),
            )
    return result | _statistics_texts() | _ai_texts() | _system_texts()


FIELD_TEXTS: dict[str, FieldText] = _texts()


def section_of(path: str) -> str:
    return _SECTION_OF_ROOT.get(path.split(".")[0], "basic")
