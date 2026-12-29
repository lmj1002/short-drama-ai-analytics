-- ============================================================
-- 项目 A · 校验口径 SQL
-- 用途: 灌完 mock 数据后跑一遍,确认数据符合真实业务规律
-- 每个数字应当落在「业务常识区间」,否则生成逻辑有 bug
-- 运行: docker exec mysql57 mysql -uroot -proot123 -D mock_shortdrama -t < sql/verify.sql
-- ============================================================

-- ① 每日活跃(观看)量级 —— 应在 2 万+/天 量级,周末略高
SELECT DATE(event_dt) AS d, COUNT(DISTINCT user_id) AS dau, COUNT(*) AS watch_cnt
FROM watch_record
GROUP BY DATE(event_dt)
ORDER BY d
LIMIT 10;

-- ② 剧留存漏斗(选一部剧) —— 第1集人数 > 第2集 > … 单调衰减
SELECT e.sort_seq, COUNT(DISTINCT w.user_id) AS viewers
FROM watch_record w
JOIN episode e ON e.ep_id = w.ep_id AND e.drama_id = 5
WHERE w.drama_id = 5
GROUP BY e.sort_seq
ORDER BY e.sort_seq
LIMIT 12;

-- ③ 剧集留存率(相邻集,MySQL 5.7 兼容写法) —— 80%~99% 之间衰减
SELECT v.cur_seq, prev.viewers AS prev_viewers, v.viewers AS cur_viewers,
       v.viewers / NULLIF(prev.viewers,0) AS ep_retention
FROM (SELECT e.sort_seq AS cur_seq, COUNT(DISTINCT w.user_id) AS viewers
      FROM watch_record w JOIN episode e ON e.ep_id = w.ep_id AND e.drama_id = 5
      WHERE w.drama_id = 5 AND e.sort_seq IN (1,2,3,4,5)
      GROUP BY e.sort_seq) v
LEFT JOIN (SELECT e.sort_seq AS prev_seq, COUNT(DISTINCT w.user_id) AS viewers
           FROM watch_record w JOIN episode e ON e.ep_id = w.ep_id AND e.drama_id = 5
           WHERE w.drama_id = 5 AND e.sort_seq IN (1,2,3,4,5)
           GROUP BY e.sort_seq) prev ON prev.prev_seq = v.cur_seq - 1
ORDER BY v.cur_seq;

-- ④ 完播率(阈值 75%) —— 首集完播应在 30%-60%
SELECT
  COUNT(DISTINCT CASE WHEN w.watch_sec >= w.total_sec * 0.75 THEN w.user_id END) AS finisher,
  COUNT(DISTINCT w.user_id) AS viewers,
  COUNT(DISTINCT CASE WHEN w.watch_sec >= w.total_sec * 0.75 THEN w.user_id END)
    / COUNT(DISTINCT w.user_id) AS finish_rate
FROM watch_record w
JOIN episode e ON e.ep_id = w.ep_id AND e.drama_id = 5 AND e.sort_seq = 1;

-- ⑤ ROI(分渠道,近 7 天) —— 应落在 0.5~2.0
SELECT s.channel_id,
       s.cost, r.rev, p.pay,
       (IFNULL(r.rev,0) + IFNULL(p.pay,0)) / NULLIF(s.cost,0) AS roi
FROM (SELECT channel_id, SUM(cost_amt) AS cost FROM ad_spend
      WHERE report_dt BETWEEN DATE_SUB(CURDATE(), INTERVAL 8 DAY) AND CURDATE()
      GROUP BY channel_id) s
LEFT JOIN (SELECT channel_id, SUM(revenue_amt) AS rev FROM ad_revenue
           WHERE report_dt BETWEEN DATE_SUB(CURDATE(), INTERVAL 8 DAY) AND CURDATE()
           GROUP BY channel_id) r ON r.channel_id = s.channel_id
LEFT JOIN (SELECT u.first_source AS channel_id, SUM(p.amount) AS pay
           FROM payment_order p JOIN user u ON u.id = p.user_id
           WHERE p.status = 1 AND p.pay_time BETWEEN DATE_SUB(NOW(), INTERVAL 8 DAY) AND NOW()
           GROUP BY u.first_source) p ON p.channel_id = s.channel_id;

-- ⑥ 剧级点击率(全量) —— 应在 5%~15%
SELECT drama_id,
       SUM(event_type='exposure') AS expo,
       SUM(event_type='click')    AS click,
       SUM(event_type='click') / NULLIF(SUM(event_type='exposure'),0) AS ctr
FROM exposure_click_event
GROUP BY drama_id
ORDER BY ctr DESC
LIMIT 10;

-- ⑦ 充值类型分布 —— single_ep / vip_month 应为主
SELECT payment_type, COUNT(*) AS cnt, ROUND(SUM(amount),2) AS amt
FROM payment_order WHERE status = 1
GROUP BY payment_type ORDER BY amt DESC;

-- ⑧ 各地区充值(客单价) —— 中东/欧美客单价高,印尼低
SELECT u.region, COUNT(*) AS orders, ROUND(SUM(p.amount),0) AS amt
FROM payment_order p JOIN user u ON u.id = p.user_id
WHERE p.status = 1
GROUP BY u.region ORDER BY amt DESC
LIMIT 10;

-- ============================================================
-- ⑨ 弹框漏斗(★ 2026-09-20 加入,验证「stay_3s 不是转化门槛」的口径)
-- ============================================================
-- ⑨-1 漏斗各节点 + 两种分母的转化率对照
SELECT
  COUNT(DISTINCT CASE WHEN event_type='trigger' THEN popup_id END) AS trigger_cnt,
  COUNT(DISTINCT CASE WHEN event_type='open'    THEN popup_id END) AS open_cnt,
  COUNT(DISTINCT CASE WHEN event_type='stay_3s' THEN popup_id END) AS stay3s_cnt,
  COUNT(DISTINCT CASE WHEN event_type='charge'  THEN popup_id END) AS charge_cnt,
  ROUND(COUNT(DISTINCT CASE WHEN event_type='charge' THEN popup_id END)
      / COUNT(DISTINCT CASE WHEN event_type='open'    THEN popup_id END) * 100, 1) AS cvr_open_pct,
  ROUND(COUNT(DISTINCT CASE WHEN event_type='charge' THEN popup_id END)
      / COUNT(DISTINCT CASE WHEN event_type='stay_3s' THEN popup_id END) * 100, 1) AS cvr_stay_pct
FROM unlock_popup_event;
-- 预期: cvr_open_pct 约 25%,cvr_stay_pct 约 42% —— 后者虚高,因为它丢掉了秒充那批人

-- ⑨-2 秒充 vs 停留后充(★ 秒充是转化,不是「无效曝光」)
SELECT
  CASE WHEN s.popup_id IS NULL THEN '秒充(未停留3s)' ELSE '停留3s后充' END AS kind,
  COUNT(*) AS charged_popups,
  ROUND(SUM(c.charge_amount),0) AS amt
FROM unlock_popup_event c
LEFT JOIN (SELECT DISTINCT popup_id FROM unlock_popup_event WHERE event_type='stay_3s') s
       ON s.popup_id = c.popup_id
WHERE c.event_type = 'charge'
GROUP BY kind;
-- 预期: 两条路径都非零。秒充约占 15%~20% —— 用 stay_3s 做分母会整批丢掉

-- ⑨-3 策略维度转化率(运营策略变了 → 指标波动 的追溯)
SELECT
  strategy_id, config_owner, options,
  COUNT(DISTINCT CASE WHEN event_type='open'   THEN popup_id END) AS open_cnt,
  COUNT(DISTINCT CASE WHEN event_type='charge' THEN popup_id END) AS charge_cnt,
  ROUND(COUNT(DISTINCT CASE WHEN event_type='charge' THEN popup_id END)
      / COUNT(DISTINCT CASE WHEN event_type='open'   THEN popup_id END) * 100, 1) AS cvr_pct,
  ROUND(SUM(CASE WHEN event_type='charge' THEN charge_amount ELSE 0 END),0) AS amt
FROM unlock_popup_event
GROUP BY strategy_id, config_owner, options
ORDER BY cvr_pct DESC;

-- ⑨-4 归因窗口校验 —— 充值是否都落在「打开后 5 分钟内」(应为 0 行)
SELECT c.popup_id, o.event_dt AS open_dt, c.event_dt AS charge_dt,
       TIMESTAMPDIFF(SECOND, o.event_dt, c.event_dt) AS gap_sec
FROM unlock_popup_event c
JOIN unlock_popup_event o ON o.popup_id = c.popup_id AND o.event_type = 'open'
WHERE c.event_type = 'charge'
  AND TIMESTAMPDIFF(SECOND, o.event_dt, c.event_dt) NOT BETWEEN 0 AND 300;