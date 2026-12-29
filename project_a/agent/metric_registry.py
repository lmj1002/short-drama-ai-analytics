"""项目 A · 受控指标注册表

设计要点（来自 `01-state-and-node-design.md` §八）：

- 指标口径**不由 LLM 现编**，只从这里取。LLM 的作用是把用户的话映射到 `metric_key`，
  以及按注册表给的骨架写 SQL；公式本身是常量。
- `formula_id` 长期稳定；`formula_version` 在口径变化时递增，并进入 `calculation_plan`，
  这样 eval 报告才能说清「这批分数是按哪一版口径测的」。

每条口径都带 `caliber_notes`——这些正是最容易产生口径歧义的地方，比如
弹框转化率的分母必须是 `open`，不是 `stay_3s`（把秒充用户当无效曝光会虚高十几个点）。
"""

from __future__ import annotations

from typing import Any

METRIC_REGISTRY: dict[str, dict[str, Any]] = {
    # ---------------- 投放 ----------------
    "roi": {
        "metric_name": "投放 ROI",
        "formula_id": "roi",
        "formula_version": "1.1",
        "formula": "(payment_amount + ad_revenue) / ad_spend，按渠道分组",
        "unit": "ratio",
        "required_fields": ["payment_amount", "ad_revenue", "ad_spend", "channel"],
        "required_tables": ["payment_order", "user", "ad_spend", "ad_revenue"],
        "caliber_notes": [
            "★ 默认按渠道（channel_id）分组展示全部，而不是只给一个总数",
            "  —— 老板看总盘子、投放看分渠道，一次查询同时满足两种诉求，别让他跑两次",
            "充值按 user.first_source 归因到渠道（推广链接首次来源），不拆投流前后",
            "只统计 payment_order.status = 1 的成功单",
            "分母是广告消耗，分子是「充值 + 广告收入」两路收入之和",
            "★ first_source 为 NULL 的是自然流量：有充值但没有投放消耗，ROI 无定义（分母为 0），"
            "必须单列为 NULL 并说明，不能算成 0，也不能混进投放渠道的排名",
            "分渠道的 ad_spend / ad_revenue 必须先各自聚合再关联，"
            "否则多行 join 会把金额重复累加（ad_spend 每渠道每天有多行）",
        ],
        "aliases": ["ROI", "投产比", "回报率", "回本"],
    },
    "ad_spend": {
        "metric_name": "广告消耗",
        "formula_id": "ad_spend",
        "formula_version": "1.0",
        "formula": "SUM(ad_spend.cost_amt)",
        "unit": "money",
        "required_fields": ["ad_spend"],
        "required_tables": ["ad_spend"],
        "caliber_notes": ["按 report_dt 汇总，渠道来自 channel_id"],
        "aliases": ["消耗", "花费", "投流花了多少"],
    },
    # ---------------- 用户 ----------------
    "new_users": {
        "metric_name": "新增用户",
        "formula_id": "new_users",
        "formula_version": "1.0",
        "formula": "COUNT(DISTINCT user.id) WHERE user.register_time IN 窗口",
        "unit": "count",
        "required_fields": ["register_time"],
        "required_tables": ["user"],
        "caliber_notes": [
            "投流新增：窗口内注册且 first_source 非空",
            "剧级新增：窗口内注册且首看该剧（watch_record 首次记录归剧），需要区分两种问法",
        ],
        "aliases": ["新增", "新注册", "拉新", "注册数"],
    },
    # ---------------- 付费 ----------------
    "revenue": {
        "metric_name": "充值金额",
        "formula_id": "revenue",
        "formula_version": "1.0",
        "formula": "SUM(payment_order.amount) WHERE status = 1",
        "unit": "money",
        "required_fields": ["amount", "status"],
        "required_tables": ["payment_order"],
        "caliber_notes": [
            "七种 payment_type：single_ep / vip_3d / vip_7d / vip_month / vip_quarter / vip_year / kb_buy",
            "金额与笔数要分开报，不能只报金额",
            "★ 问「单集和会员各占多少」时，会员是 vip_* 五种档位的**合计**（3天/7天/月/季/年），",
            "  不能只取 vip_month 一个档——只算一档会把会员收入低估 70% 以上",
            "kb_buy（充 K币）是单独的第三类，既不属单集也不属会员，要单列",
        ],
        "aliases": ["充值", "流水", "收入", "付费金额", "营收"],
    },
    "pay_rate": {
        "metric_name": "付费率",
        "formula_id": "pay_rate",
        "formula_version": "1.0",
        "formula": "COUNT(DISTINCT 付费用户) / COUNT(DISTINCT 窗口内活跃用户)",
        "unit": "ratio",
        "required_fields": ["user_id", "pay_time"],
        "required_tables": ["payment_order", "watch_record"],
        "caliber_notes": ["分母是活跃用户，不是注册用户——两者结果差很多，问清再算"],
        "aliases": ["付费率", "付费转化"],
    },
    # ---------------- 内容 ----------------
    "completion_rate": {
        "metric_name": "完播率",
        "formula_id": "completion_rate",
        "formula_version": "1.0",
        "formula": "COUNT(DISTINCT 观看时长 >= 总时长*0.75 的用户) / COUNT(DISTINCT 观看用户)",
        "unit": "ratio",
        "required_fields": ["watch_sec", "total_sec"],
        "required_tables": ["watch_record", "episode"],
        "caliber_notes": [
            "完播阈值是 75%，不是 100%——这是运营口径",
            "watch_sec = 0 是脏数据，作为分母会拉低完播率，需排除或单独告警",
        ],
        "aliases": ["完播率", "看完", "完整观看"],
    },
    "drama_retention": {
        "metric_name": "剧留存",
        "formula_id": "drama_retention",
        "formula_version": "1.0",
        "formula": "第 N 集观看人数 / 第 1 集观看人数",
        "unit": "ratio",
        "required_fields": ["sort_seq", "user_id"],
        "required_tables": ["watch_record", "episode"],
        "caliber_notes": [
            "★ 运营取数以【剧】为最小单位，不是单集——单集留存是内部指标",
            "剧集留存（相邻集续看率）与剧留存（漏斗到第 N 集）是两个口径，会被混用",
            "★ 必须排除 watch_sec = 0：那是脏数据（约 2%，用户根本没播），不该进分母",
            "  —— 不排除会让第 1 集基数虚高，剧留存被系统性低估",
        ],
        "aliases": ["留存", "追剧", "看到第几集", "流失"],
    },
    "ctr": {
        "metric_name": "剧级点击率",
        "formula_id": "ctr",
        "formula_version": "1.0",
        "formula": "click / exposure",
        "unit": "ratio",
        "required_fields": ["event_type"],
        "required_tables": ["exposure_click_event"],
        "caliber_notes": [
            "分母口径有分歧：去重曝光 vs 总曝光次数。默认总曝光次数，问清再改",
            "埋点存在约 2% 重复上报，统计前需要去重",
        ],
        "aliases": ["点击率", "CTR", "曝光点击"],
    },
    # ---------------- 弹框 ----------------
    "popup_cvr": {
        "metric_name": "弹框转化率",
        "formula_id": "popup_cvr",
        "formula_version": "1.0",
        "formula": "COUNT(DISTINCT popup_id WHERE charge) / COUNT(DISTINCT popup_id WHERE open)",
        "unit": "ratio",
        "required_fields": ["popup_id", "event_type"],
        "required_tables": ["unlock_popup_event"],
        "caliber_notes": [
            "★ 分母必须是 open，不能是 stay_3s",
            "stay_3s 是过程观察指标，与 charge 是并列关系而非递进关系",
            "用 stay_3s 做分母会把「秒充」这批高意向用户当成无效曝光，转化率虚高十几个百分点",
            "充值归因窗口：打开且未退出弹窗 5 分钟内",
        ],
        "aliases": ["弹框转化", "弹窗转化率", "充值弹窗"],
    },
    "instant_charge_share": {
        "metric_name": "秒充占比",
        "formula_id": "instant_charge_share",
        "formula_version": "1.0",
        "formula": "未停留3秒即充值的弹窗数 / 全部充值弹窗数",
        "unit": "ratio",
        "required_fields": ["popup_id", "event_type"],
        "required_tables": ["unlock_popup_event"],
        "caliber_notes": [
            "秒充 = charge 且无 stay_3s 事件，是有效转化不是无效曝光",
            "★ 口径以【弹窗实例 popup_id】为单位，不是按【用户】去重",
            "  —— 一次弹窗是运营策略的一次曝光，同一个用户被弹两次要算两次",
            "分母 = 全部产生 charge 的 popup 数",
        ],
        "aliases": ["秒充", "看都不看就充", "直接充值"],
    },
}


def get_metric(metric_key: str) -> dict[str, Any] | None:
    return METRIC_REGISTRY.get(metric_key)


def list_metrics() -> list[dict[str, str]]:
    """给 LLM 的指标清单（只给 key + 中文名 + 别名，不给完整口径，省 token）。"""
    return [
        {
            "key": k,
            "name": v["metric_name"],
            "aliases": "、".join(v["aliases"]),
        }
        for k, v in METRIC_REGISTRY.items()
    ]


def build_calculation_plan(metric_keys: list[str]) -> list[dict[str, Any]]:
    """把 metric_keys 展开成下游 CalcNode 与输出节点使用的确定性计划。"""
    plan = []
    for key in metric_keys:
        m = get_metric(key)
        if not m:
            continue
        plan.append(
            {
                "metric_key": key,
                "metric_name": m["metric_name"],
                "formula_id": m["formula_id"],
                "formula_version": m["formula_version"],
                "formula": m["formula"],
                "unit": m["unit"],
                "caliber_notes": m["caliber_notes"],
            }
        )
    return plan
