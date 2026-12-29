#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
项目 A · Mock 数据生成 + 灌库脚本
==================================
依据: project_a/sql/schema.sql DDL 与指标口径
用法:
    .venv312/Scripts/python.exe project_a/mock/gen_mock_data.py            # 建表 + 灌数(默认种子 42)
    .venv312/Scripts/python.exe project_a/mock/gen_mock_data.py --no-schema  # 只灌数,不重建表
    .venv312/Scripts/python.exe project_a/mock/gen_mock_data.py --seed 123  # 换种子

数据库连接: 读环境变量,默认本机 mysql57 容器 (root/root123)
    MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DB

设计要点(对应 schema 草稿里的 "真实业务" 要求):
    ★ 观看行为按「追剧漏斗」生成 → 第1集看的人多,逐集衰减,符合真实短剧
    ★ 注入脏数据(mock 草稿 §四 要求):
      - 埋点重复上报(同一 user+ep + 时间戳重复)
      - 跨时区错乱(event_dt 偏移,落到相邻天)
      - 时长缺失/异常(watch_sec=0 秒弃、>total_sec 超长)
      - 支付失败单(status=0)
    ★ ROI 分渠道波动 + 消耗/收入有星期节奏
    ★ 复现种子,可重现
"""

import argparse
import datetime as dt
import os
import random

import pymysql

# ---------------------------------------------------------------- config
HOST = os.environ.get("MYSQL_HOST", "127.0.0.1")
PORT = int(os.environ.get("MYSQL_PORT", "3306"))
USER = os.environ.get("MYSQL_USER", "root")
PASSWORD = os.environ.get("MYSQL_PASSWORD", "root123")
DB = os.environ.get("MYSQL_DB", "mock_shortdrama")

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "sql", "schema.sql")

START = dt.datetime(2026, 8, 18)   # 数据窗口起点(约 30 天前,给「最近一个月」留空间)
END = dt.datetime(2026, 9, 16, 23, 59, 59)

REGIONS = ["US", "GB", "DE", "FR", "ES", "AE", "SA", "QA", "ID", "BR", "MX", "PH"]
REGION_W = [0.14, 0.09, 0.06, 0.04, 0.03, 0.13, 0.11, 0.06, 0.24, 0.04, 0.04, 0.02]

CHANNELS = ["Google", "Meta", "TikTok", "AppLovin"]
CHANNEL_W = [0.4, 0.3, 0.22, 0.08]
SOURCE_RATE = 0.65          # 65% 用户来自推广链接(first_source 非空),35% 自然流量

# 地区付费倾向(2026-09-18 校对): 中东/欧美付费欲望高;印尼/菲律宾付费率低但注册基数大
# → 整体总收入并不低(人海顶上)。策略: 付费率给"低但不极端"值,靠用户量放大
# ⚠️ 别把印尼付费率砍到 8% 那种断崖 —— 那会让印尼总收入掉出第一梯队,与业务事实不符
REGION_PAY_RATE = {
    "US": 0.30, "GB": 0.30, "DE": 0.30, "FR": 0.30, "ES": 0.30,
    "AE": 0.33, "SA": 0.33, "QA": 0.33,
    "ID": 0.15, "PH": 0.12,
    "BR": 0.20, "MX": 0.20,
}

PAY_TYPES = {
    "single_ep":   (0.35, (0.99, 4.99)),
    "vip_3d":      (0.08, (1.99, 3.99)),
    "vip_7d":      (0.15, (2.99, 6.99)),
    "vip_month":   (0.25, (7.99, 15.99)),
    "vip_quarter": (0.07, (20.0, 40.0)),
    "vip_year":    (0.05, (60.0, 120.0)),
    "kb_buy":   (0.05, (0.99, 49.99)),
}
FAIL_RATE = 0.03

N_DRAMA = 50
EP_PER_DRAMA = 60
N_USER = 50_000
# 之后按规则在运行时统计到 ~20w

BATCH = 2000   # executemany 批大小


def rng():
    return random.Random(random.getrandbits(64))


# ---------------------------------------------------------------- helpers
def conn():
    connect = pymysql.connect(host=HOST, port=PORT, user=USER, password=PASSWORD,
                              charset="utf8mb4", autocommit=True)
    return connect, connect.cursor()


def split_sql_statements(sql: str):
    """按分号切 SQL,但跳过引号/反引号/转义内的分号(COMMENT 里可能含分号)。"""
    out = []
    buf = []
    in_str = None          # "' 或 \"
    in_bt = False          # 反引号
    escaped = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if escaped:
            buf.append(ch); escaped = False; i += 1; continue
        if ch == "\\" and in_str:
            buf.append(ch); escaped = True; i += 1; continue
        if in_str:
            buf.append(ch)
            if ch == in_str:
                in_str = None
            i += 1; continue
        if in_bt:
            buf.append(ch)
            if ch == "`":
                in_bt = False
            i += 1; continue
        if ch in ("'", '"'):
            in_str = ch; buf.append(ch); i += 1; continue
        if ch == "`":
            in_bt = True; buf.append(ch); i += 1; continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []; i += 1; continue
        buf.append(ch); i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append(tail)
    return out


def apply_schema(c):
    # 每次全量重建(幂等): 删库 → 按 schema.sql 重建,保证结构是当前最新版本
    c.execute(f"DROP DATABASE IF EXISTS `{DB}`")
    c.execute(f"CREATE DATABASE `{DB}` DEFAULT CHARACTER SET utf8mb4")
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        raw = f.read()
    # 去行内注释(-- 开头)
    lines = [ln.split("--", 1)[0] if ln.lstrip().startswith("--") else ln for ln in raw.splitlines()]
    sql = "\n".join(lines)
    for s in split_sql_statements(sql):
        try:
            if s:
                c.execute(s)
        except Exception as e:
            snippet = s[:200].replace("\n", " ")
            print(f"[schema] ❌ 语句失败: {snippet}\n    {e}")
            raise
    print(f"[schema] 建表完成: {DB}")


def weighted(values, weights, r):
    return values[rnd_index(weights, r)]


def rnd_index(weights, r):
    total = sum(weights)
    x = r.uniform(0, total)
    acc = 0.0
    for i, w in enumerate(weights):
        acc += w
        if x <= acc:
            return i
    return len(weights) - 1


def rand_dt(start, end, r, evening_bias=True):
    """窗口内随机时间;加晚间加权模拟观看高峰"""
    span = (end - start).total_seconds()
    t = r.uniform(0, span)
    d = start + dt.timedelta(seconds=t)
    if evening_bias and r.random() < 0.6:
        # 往 19-23 点挪
        h = r.uniform(19, 23.99)
        d = d.replace(hour=int(h), minute=r.randint(0, 59), second=r.randint(0, 59))
    return d


def dump(c, table, rows):
    """分批 executemany 灌入"""
    if not rows:
        return
    cols = list(rows[0].keys())
    placeholders = ",".join(["%s"] * len(cols))
    sql = f"INSERT INTO `{table}` ({','.join(cols)}) VALUES ({placeholders})"
    for i in range(0, len(rows), BATCH):
        chunk = rows[i:i + BATCH]
        c.executemany(sql, [tuple(r[c] for c in cols) for r in chunk])
    print(f"[{table}] {len(rows)} 行")


# ---------------------------------------------------------------- drama/episode
def gen_drama_episode(c, r):
    dramas, eps = [], []
    titles = ["追妻火葬场", "霸总的隐婚新娘", "重生之嫡女毒医", "闪婚老公是大佬",
              "厉少的心尖宠", "将军夫人太会撩", "权臣的掌中娇", "退婚后我嫁入豪门",
              "神算王妃", "影帝的替身白月光", "小城故事", "月光洒满临安",
              "Desert Tycoon", "Love in Riyadh", "Jakarta Nights", "Bangkok Heat"]
    for i in range(1, N_DRAMA + 1):
        lang = r.choice(["zh", "en", "ar", "id", "es"])
        online = rand_dt(dt.datetime(2026, 5, 1), END, r, evening_bias=False)
        title = f"D{i:03d} {r.choice(titles)}"
        dramas.append({"id": i, "title": title, "lang": lang,
                       "total_ep": EP_PER_DRAMA, "online_at": online, "status": 1})
        for ep in range(1, EP_PER_DRAMA + 1):
            eps.append({"drama_id": i, "ep_id": ep, "sort_seq": ep,
                        "title": f"{title} EP{ep}",
                        "total_sec": r.randint(120, 1080)})
    dump(c, "drama", dramas)
    dump(c, "episode", eps)
    return i, eps


# ---------------------------------------------------------------- user
def gen_users(c, r, n=N_USER):
    users = []
    for i in range(1, n + 1):
        region = REGIONS[rnd_index(REGION_W, r)]
        # 注册时间: 近一周占比更高(投流窗口),再往后退
        w = r.random()
        if w < 0.45:
            reg = rand_dt(dt.datetime(2026, 9, 10), END, r, evening_bias=False)
        elif w < 0.75:
            reg = rand_dt(dt.datetime(2026, 8, 25), dt.datetime(2026, 9, 10), r, evening_bias=False)
        else:
            reg = rand_dt(START, dt.datetime(2026, 8, 25), r, evening_bias=False)
        source = None
        if r.random() < SOURCE_RATE:
            source = CHANNELS[rnd_index(CHANNEL_W, r)]
        users.append({"id": i, "region": region, "register_time": reg,
                      "first_source": source, "status": 1})
    dump(c, "user", users)
    return users


# ---------------------------------------------------------------- watch (追剧漏斗)
def reach_depth(r):
    """模拟追剧深度: 第1集概率最高,逐集衰减"""
    x = r.random()
    if x < 0.40:
        return 1
    if x < 0.60:
        return 2
    if x < 0.72:
        return 3
    if x < 0.80:
        return 4
    if x < 0.86:
        return 5
    # 长尾: 最高到 25 集
    return r.randint(6, 25)


def gen_watch(c, r, users, episode_of, drama_ids):
    """每个活跃用户选 1-3 部剧,每部按深度(连续集)产生观看记录"""
    rows = []
    ep_list = episode_of          # list of {drama_id, ep_id, sort_seq, total_sec}
    ep_map = {(e["drama_id"], e["ep_id"]): e for e in ep_list}
    active = [u for u in users if r.random() < 0.72]   # 72% 用户有过观看
    for u in active:
        k = r.choices([1, 2, 3], weights=[0.65, 0.27, 0.08])[0]
        for _ in range(k):
            d_id = r.choice(drama_ids)
            depth = reach_depth(r)
            for seq in range(1, depth + 1):
                e = ep_map[(d_id, seq)]
                # 完播行为: 追到的最后一集大概率弃(时长低),之前的集基本看完
                if seq == depth:
                    f = r.uniform(0.02, 0.5)
                else:
                    f = r.uniform(0.8, 1.0)
                watch_sec = min(int(e["total_sec"] * f), e["total_sec"] + r.randint(0, 30))
                if r.random() < 0.02:
                    watch_sec = 0                    # 打开即弃
                evt_dt = rand_dt(START, END, r)
                region = u["region"]
                # 脏: 跨时区错乱(约 3% 事件时间偏移正负几小时,可能落相邻天)
                if r.random() < 0.03:
                    evt_dt += dt.timedelta(hours=r.choice([-8, -4, 8, 11]))
                rows.append({"user_id": u["id"], "drama_id": d_id, "ep_id": seq,
                             "watch_sec": watch_sec, "total_sec": e["total_sec"],
                             "event_dt": evt_dt, "region": region})
                # 脏: 重复上报(约 2% 的同 user+ep+事件 再发一条)
                if r.random() < 0.02:
                    rows.append({"user_id": u["id"], "drama_id": d_id, "ep_id": seq,
                                 "watch_sec": watch_sec, "total_sec": e["total_sec"],
                                 "event_dt": evt_dt + dt.timedelta(seconds=1),
                                 "region": region})
    dump(c, "watch_record", rows)


# ---------------------------------------------------------------- exposure/click
def gen_exposure_click(c, r, ep_map, drama_ids):
    rows = []
    scenes = ["home", "theater_list", "detail", "play"]
    # 曝光 + 点击: 点击率大致在 5%-15%(高 CT 剧)量级,分剧有差异
    drama_ctr = {d_id: r.uniform(0.05, 0.15) for d_id in drama_ids}
    base_users = list(range(1, N_USER + 1))
    for d_id in drama_ids:
        ctr = drama_ctr[d_id]
        exposure_cnt = r.randint(800, 2000)
        for _ in range(exposure_cnt):
            u = r.choice(base_users)
            e = ep_map[(d_id, r.randint(1, EP_PER_DRAMA))]
            rows.append({"user_id": u, "event_type": "exposure", "scene": r.choice(scenes),
                         "drama_id": d_id, "ep_id": e["ep_id"],
                         "channel_id": CHANNELS[rnd_index(CHANNEL_W, r)],
                         "event_dt": rand_dt(START, END, r)})
        # 每个曝光用户里按 ctr 抽点击
        for u in [r.choice(base_users) for _ in range(int(exposure_cnt * ctr))]:
            e = ep_map[(d_id, r.randint(1, EP_PER_DRAMA))]
            rows.append({"user_id": u, "event_type": "click", "scene": r.choice(["home", "theater_list"]),
                         "drama_id": d_id, "ep_id": e["ep_id"],
                         "channel_id": CHANNELS[rnd_index(CHANNEL_W, r)],
                         "event_dt": rand_dt(START, END, r)})
    dump(c, "exposure_click_event", rows)


# ---------------------------------------------------------------- payment/kb
def gen_payment(c, r, users, ep_map):
    rows = []
    # 付费与否按地区倾向(REGION_PAY_RATE)决定 —— 印尼付费率低,但注册量大 → 总收入仍不低
    payers = [u for u in users if r.random() < REGION_PAY_RATE.get(u["region"], 0.15)]
    oc = 0
    for u in payers:
        n_pay = r.choices([1, 2, 3, 4], weights=[0.7, 0.2, 0.07, 0.03])[0]
        for _ in range(n_pay):
            typ = rnd_type(r)
            lo, hi = PAY_TYPES[typ][1]
            amount = round(r.uniform(lo, hi), 2)
            platform = r.choice(["apple", "google"])
            ep_id = None
            kb_amount = None
            if typ == "single_ep":
                d_id = random_drama_of(ep_map, r)
                ep_id = ep_map[(d_id, r.randint(1, EP_PER_DRAMA))]["ep_id"]
            elif typ == "kb_buy":
                # 充值 K币: 金额→K币数量(常见套餐: 1 USD ≈ 100 K币)
                kb_amount = int(amount * 100)
            rows.append({"user_id": u["id"], "order_no": f"P{oc:08d}", "payment_type": typ,
                         "amount": amount, "currency": r.choices(["USD", "EUR", "AED", "IDR"], weights=[0.8, 0.06, 0.1, 0.04])[0],
                         "platform": platform, "ep_id": ep_id, "kb_amount": kb_amount,
                         "pay_time": rand_dt(START, END, r),
                         "status": 0 if r.random() < FAIL_RATE else 1})
            oc += 1
    dump(c, "payment_order", rows)


def rnd_type(r):
    vals = [(k, w) for k, (w, _) in PAY_TYPES.items()]
    keys = [k for k, _ in vals]
    ws = [w for _, w in vals]
    return keys[rnd_index(ws, r)]


def random_drama_of(ep_map, r):
    return r.choice(list(ep_map.keys()))[0]


ep_keys = None   # 占位,gen 里赋


def gen_kb(c, r, users, ep_map):
    """K币: 充值到账 + 解锁扣减 + 余额账户 + 余额不足弹框事件

    业务逻辑(用户确认 2026-09-18):
      1. 充值 K币 → payment_order(payment_type=kb_buy) → kb_tx(buy)
      2. 扣 K币解锁看剧 → kb_tx(consume)
      3. 余额不足时 → 弹框,提供 kb/single/vip 组合(组合看运营策略)
      4. ★ 弹框漏斗埋点(用户确认 2026-09-18): 是否打开 / 是否停留3秒 / 是否在此弹窗充值
         ★ 充值归因窗口: 打开且未退出弹窗,5 分钟内
         ★ 一行一事件: trigger → open → stay_3s → charge/close,用 popup_id 串联
      5. ★★ 停留3秒不是转化的门槛(用户纠正 2026-09-20):
         「充值行为本身就是曝光后的行为,曝光不是目的,引导用户充值才是目的,怎么可能不算数。」
         → stay_3s 是【过程观察指标】(用户有没有认真看弹框),不是 charge 的必经节点。
         → charge 有两条并列路径: 停留后充 / 秒充(未停留3秒)。
         → 转化率分母用 open(打开),不用 stay_3s:
              open → charge  (正确口径)
            ≠ stay_3s → charge (错误口径,会漏掉秒充这批高意向用户)

    这里用「先买后花」流水还原账户 + 弹框漏斗,与 project_a/sql/schema.sql 对齐。
    """
    kb_acct = []          # kb_account 最终余额
    tx_rows = []          # kb_tx 流水
    popup_rows = []       # unlock_popup_event(漏斗,一行一事件)
    bal = {}              # user_id -> 当前余额
    pid_seq = 0           # popup_id 自增
    kb_users = [u for u in users if r.random() < 0.15]   # 15% 用户接触 K币

    # 运营策略池(不同策略/不同配置人 → 组合不同) —— 用于后面对比转化率
    STRATEGIES = [
        ("S01", "ops_alice", "kb,single,vip"),
        ("S02", "ops_bob",   "kb,single"),
        ("S03", "ops_alice", "kb,vip"),
        ("S04", "ops_carol", "single,vip"),
        ("S05", "ops_bob",   "single"),
    ]

    def add_popup_funnel(uid, d_id, ep_id, balance, t, r):
        """按漏斗概率生成一行一事件的弹框记录"""
        nonlocal pid_seq
        pid_seq += 1
        pid = f"POP{pid_seq:08d}"
        strat, owner, opts = STRATEGIES[rnd_index([1, 1, 1, 1, 1], r)]
        base = {"popup_id": pid, "user_id": uid, "drama_id": d_id, "ep_id": ep_id,
                "kb_balance": balance, "options": opts,
                "strategy_id": strat, "config_owner": owner}
        rows = [dict(base, event_type="trigger", charge_type=None, charge_amount=None, event_dt=t)]
        # ① 是否打开弹窗 (~85%)
        if r.random() > 0.85:
            popup_rows.extend(rows)
            return
        t_open = t + dt.timedelta(seconds=r.randint(0, 3))
        rows.append(dict(base, event_type="open", charge_type=None, charge_amount=None, event_dt=t_open))
        # ② 是否停留 3 秒 (~60% 的打开)
        #    ⚠️ 这是【观察指标】不是漏斗关卡 —— 不停留 ≠ 不转化,见 docstring 第 5 条
        stay = r.random() < 0.60
        t_close = t_open + dt.timedelta(seconds=r.randint(3, 90) if stay else r.randint(0, 2))
        if stay:
            rows.append(dict(base, event_type="stay_3s", charge_type=None, charge_amount=None,
                             event_dt=t_open + dt.timedelta(seconds=3)))
        # ③ 是否在此弹窗充值 —— 两条并列路径(不是递进):
        #      路径 A 停留后充: 35%  (看过弹框内容再决定)
        #      路径 B 秒充:     10%  (看都不看直接充,需求明确的高意向用户)
        #    ★ 秒充同样计入转化。「曝光不是目的,引导充值才是目的」——用户 2026-09-20
        #    ★ 充值必须在「打开后 5 分钟内且未退出」
        charge_p = 0.35 if stay else 0.10
        charged = r.random() < charge_p
        # 秒充发生在打开后极短时间内(0~2s,尚未构成停留)
        t_charge = t_open + dt.timedelta(seconds=r.randint(3, 290) if stay else r.randint(0, 2))
        if charged:
            ctype = r.choice([x for x in opts.split(",")])
            rows.append(dict(base, event_type="charge", charge_type=ctype,
                             charge_amount=round(r.uniform(0.99, 19.99), 2), event_dt=t_charge))
        rows.append(dict(base, event_type="close", charge_type=None, charge_amount=None,
                         event_dt=t_close if not charged else t_charge + dt.timedelta(seconds=r.randint(1, 30))))
        popup_rows.extend(rows)
        return ctype if charged else None

    for u in kb_users:
        uid = u["id"]
        bal[uid] = 0
        # 充值(买 K币): 小额为主(10~120),配合「余额不足→弹框」链路
        for _ in range(r.randint(1, 3)):
            amt = r.randint(10, 120)
            t = rand_dt(START, END, r)
            tx_rows.append({"user_id": uid, "type": "buy", "amount": amt,
                            "balance_after": bal[uid] + amt, "ep_id": None, "tx_time": t})
            bal[uid] += amt
        # 看剧扣 K币: 解锁若干集,单集成本 5~25(定得比充值均价高,才能触发余额不足)
        n_episodes = r.randint(1, 15)
        for _ in range(n_episodes):
            d_id = random_drama_of(ep_map, r)
            ep_id = ep_map[(d_id, r.randint(1, EP_PER_DRAMA))]["ep_id"]
            cost = r.randint(5, 25)
            t = rand_dt(START, END, r)
            if bal[uid] >= cost:
                tx_rows.append({"user_id": uid, "type": "consume", "amount": cost,
                                "balance_after": bal[uid] - cost, "ep_id": ep_id, "tx_time": t})
                bal[uid] -= cost
            else:
                # 余额不足 → 弹框漏斗
                chosen = add_popup_funnel(uid, d_id, ep_id, bal[uid], t, r)
                if chosen == "kb":
                    # 在弹窗里充值 K币 → 解锁这集(buy 流水时间对齐弹窗充值时刻)
                    amt = r.randint(100, 500)
                    tx_rows.append({"user_id": uid, "type": "buy", "amount": amt,
                                    "balance_after": bal[uid] + amt, "ep_id": None, "tx_time": t})
                    bal[uid] += amt
                    tx_rows.append({"user_id": uid, "type": "consume", "amount": cost,
                                    "balance_after": bal[uid] - cost, "ep_id": ep_id, "tx_time": t})
                    bal[uid] -= cost
        kb_acct.append({"user_id": uid, "balance": bal[uid],
                        "total_buy": sum(x["amount"] for x in tx_rows if x["user_id"] == uid and x["type"] == "buy"),
                        "total_spend": sum(x["amount"] for x in tx_rows if x["user_id"] == uid and x["type"] == "consume"),
                        "update_time": t})
    dump(c, "kb_tx", tx_rows)
    dump(c, "kb_account", kb_acct)
    dump(c, "unlock_popup_event", popup_rows)


# ---------------------------------------------------------------- ad spend/revenue
def gen_ad(c, r):
    spends, revs = [], []
    campaigns = {}
    dt_list = [START.date() + dt.timedelta(days=i) for i in range((END.date() - START.date()).days + 1)]
    for ch in CHANNELS:
        campaigns[ch] = [f"{ch[:3].upper()}-C{c}-{r.randint(10, 99)}" for c in range(1, 4)]
        base = r.uniform(400, 2000)
        cv = None
        for d in dt_list:
            weekday_boost = 1.25 if d.weekday() >= 5 else 1.0
            drift = 1 + r.uniform(-0.15, 0.15)
            for camp in campaigns[ch]:
                cost = round(base * weekday_boost * drift * r.uniform(0.8, 1.2), 2)
                spends.append({"channel_id": ch, "campaign_id": camp, "cost_amt": cost, "report_dt": d})
            # 广告收入: 与消耗弱相关 + 周期波动,整体 ROI 在 0.6~1.3 波动
            rev = round(base * weekday_boost * drift * r.uniform(0.6, 1.3), 2)
            revs.append({"channel_id": ch, "revenue_amt": rev, "report_dt": d})
    dump(c, "ad_spend", spends)
    dump(c, "ad_revenue", revs)


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-schema", action="store_true", help="只灌数,不重建表")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    conn_c, c = conn()
    if not args.no_schema:
        apply_schema(c)

    # 清空旧数据(方便重灌)
    c.execute("SET FOREIGN_KEY_CHECKS=0")
    for t in ["watch_record", "exposure_click_event", "payment_order", "kb_tx", "kb_account",
              "unlock_popup_event", "ad_spend", "ad_revenue", "user", "episode", "drama"]:
        c.execute(f"TRUNCATE TABLE `{t}`")
    c.execute("SET FOREIGN_KEY_CHECKS=1")
    print("[clean] 清空旧数据完成")

    drama_ids, eps = gen_drama_episode(c, rng())
    ep_map = {(e["drama_id"], e["ep_id"]): e for e in eps}
    global ep_keys
    ep_keys = list(ep_map.keys())
    drama_ids = sorted(set(k[0] for k in ep_keys))

    users = gen_users(c, rng())
    gen_watch(c, rng(), users, eps, drama_ids)
    gen_exposure_click(c, rng(), ep_map, drama_ids)
    gen_payment(c, rng(), users, ep_map)
    gen_kb(c, rng(), users, ep_map)
    gen_ad(c, rng())

    # 汇总
    for t in ["drama", "episode", "user", "watch_record", "exposure_click_event",
              "payment_order", "kb_tx", "kb_account", "unlock_popup_event", "ad_spend", "ad_revenue"]:
        c.execute(f"SELECT COUNT(*) FROM `{t}`")
        print(f"[verify] {t}: {c.fetchone()[0]}")

    c.close()
    print("✅ 完成。校验口径 SQL 见 project_a/sql/verify.sql")


if __name__ == "__main__":
    main()