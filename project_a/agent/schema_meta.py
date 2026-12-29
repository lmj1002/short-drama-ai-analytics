"""项目 A · Schema 元数据（喂给 LLM 的上下文）

只暴露白名单表 + 业务口径注释。刻意不读 information_schema 全量导出：
- 上下文可控，成本可算；
- 口径注释本身就来自真实业务（见 `海外短剧-mock-schema.sql`），是模型写对 SQL 的关键。

`SCHEMA_PROMPT` 与 `db.ALLOWED_TABLES` 必须保持一致，`test_schema_consistency()` 做校验。
"""

from __future__ import annotations

from datetime import date, timedelta

from .db import ALLOWED_TABLES

TABLE_DOCS: dict[str, str] = {
    "user": """user(id, region, register_time, first_source, status)
  -- region: 国家代码 AE/SA/QA(中东) ID/PH(东南亚) US/GB/DE/FR/ES/BR/MX
  -- first_source: 推广渠道 AppLovin/Google/Meta/TikTok，NULL=自然流量
  -- 新增用户口径：register_time 落在窗口内""",
    "drama": """drama(id, title, lang, total_ep, online_at, status)
  -- 剧主表，title 是剧名""",
    "episode": """episode(id, drama_id, ep_id, sort_seq, title, total_sec)
  -- sort_seq 是剧内集序(1,2,3...)，剧留存/剧集留存都靠它
  -- watch_record 里同时存了 ep_id 与 total_sec，JOIN episode 时注意用 drama_id+ep_id 两列""",
    "watch_record": """watch_record(id, user_id, drama_id, ep_id, watch_sec, total_sec, event_dt, region)
  -- 观看埋点，按天分区
  -- 完播：watch_sec >= total_sec * 0.75
  -- 脏数据：约 2% watch_sec = 0
  -- 剧留存 = 第N集去重观看人数 / 第1集去重观看人数
  -- 剧集留存 = 看过上一集(sort_seq-1)的人里续看本集的比例""",
    "exposure_click_event": """exposure_click_event(id, user_id, event_type, scene, drama_id, ep_id, channel_id, event_dt)
  -- event_type: exposure / click
  -- 剧级点击率 = click / exposure（按 drama_id 分组）
  -- 脏数据：约 2% 重复上报，必要时先去重""",
    "payment_order": """payment_order(id, user_id, order_no, payment_type, amount, currency, platform, ep_id, kb_amount, pay_time, status)
  -- payment_type: single_ep / vip_3d / vip_7d / vip_month / vip_quarter / vip_year / kb_buy
  -- ★ 只统计 status = 1 的成功单（3% 是失败单）
  -- 充值按 user.first_source 归因渠道""",
    "kb_account": """kb_account(user_id, balance, total_buy, total_spend, update_time)
  -- K币账户余额（状态，不是流水）""",
    "kb_tx": """kb_tx(id, user_id, type, amount, balance_after, ep_id, tx_time)
  -- type: buy(充值到账) / consume(解锁扣减)""",
    "unlock_popup_event": """unlock_popup_event(id, popup_id, user_id, drama_id, ep_id, event_type, kb_balance, options, strategy_id, config_owner, charge_type, charge_amount, event_dt)
  -- 一行一事件，popup_id 串联同一次弹框
  -- event_type: trigger(触发) / open(打开) / stay_3s(停留3秒) / charge(充值) / close(关闭)
  -- ★★ 弹框转化率 = charge / open（分母是 open）
  -- ★★ stay_3s 是【过程观察指标】，不是转化门槛：charge 有「停留后充」和「秒充」两条并列路径
  --    用 stay_3s 做分母会把秒充用户当无效曝光丢掉，导致转化率虚高
  -- 秒充占比 = 有 charge 但无 stay_3s 的 popup 数 / 全部 charge 的 popup 数
  -- 策略维度：strategy_id(S01~S05) / config_owner(ops_alice/ops_bob/ops_carol) / options(kb,single,vip)
  -- 归因窗口：open 后 5 分钟内且未 close""",
    "ad_spend": """ad_spend(id, channel_id, campaign_id, cost_amt, report_dt)
  -- 投放消耗，按 report_dt(日期) 汇总，channel_id 与 user.first_source 同一套取值""",
    "ad_revenue": """ad_revenue(id, channel_id, revenue_amt, report_dt)
  -- 广告收入""",
}

def data_directory(anchor: date) -> str:
    """数据目录窗口。日期由 anchor 动态生成，不写死。

    ⚠️ 这里曾经写死过 "今天 = 2026-09-17"，与 node 里传入的 anchor 冲突时，
    模型会采信写死的日期，导致「今天」查空——是最典型的 prompt 内部矛盾。
    """
    this_start = anchor - timedelta(days=6)
    last_end = this_start - timedelta(days=1)
    last_start = last_end - timedelta(days=6)
    month_start = anchor - timedelta(days=29)
    return (
        "数据目录（相对时间换算）：\n"
        f"- 「今天」= {anchor.isoformat()}\n"
        f"- 「这周」= {this_start.isoformat()} ~ {anchor.isoformat()}（滚动 7 天）\n"
        f"- 「上周」= {last_start.isoformat()} ~ {last_end.isoformat()}\n"
        f"- 「上个月」= {month_start.isoformat()} ~ {anchor.isoformat()}\n"
        "- ad_spend / ad_revenue 用 report_dt(DATE)；其余表用 event_dt / pay_time / register_time(DATETIME)"
    )


SCHEMA_PROMPT = "\n\n".join(TABLE_DOCS[t] for t in TABLE_DOCS)


def test_schema_consistency() -> None:
    assert set(TABLE_DOCS) == ALLOWED_TABLES, (
        f"schema 文档与白名单不一致: 文档多 {set(TABLE_DOCS) - ALLOWED_TABLES}, "
        f"白名单多 {ALLOWED_TABLES - set(TABLE_DOCS)}"
    )


def compact_schema() -> str:
    """ParseIntent 阶段用：只要表名和关键列，省 token。"""
    lines = []
    for t, doc in TABLE_DOCS.items():
        first = doc.split("\n")[0]
        lines.append(f"- {first}")
    return "\n".join(lines)
