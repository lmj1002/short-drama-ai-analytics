-- ============================================================
-- 项目 A · Mock 数据库 DDL
-- 海外短剧运营数据 Agent
-- ============================================================
-- 版本: v1 (2026-09-17)
-- 说明: 可执行的 MySQL DDL 版
-- 库: mock_shortdrama (UTF8MB4)
-- 设计要点:
--   ★ 埋点大表(watch_record / exposure_click_event)按天分区
--   ★ 外键不加——mock 数据场景下加外键反而拖慢灌库、限制造脏数据,保持与 schema 草稿一致
--   ★ episode 是唯一的"剧+集序"维表,剧留存/剧集留存都靠它
-- ============================================================

CREATE DATABASE IF NOT EXISTS `mock_shortdrama`
  DEFAULT CHARACTER SET utf8mb4
  DEFAULT COLLATE utf8mb4_unicode_ci;

USE `mock_shortdrama`;

-- ------------------------------------------------------------
-- 用户表
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `user` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `region`        VARCHAR(32)     NOT NULL COMMENT '国家/地区',
  `register_time` DATETIME        NOT NULL COMMENT '注册时间,投流窗口内=新增',
  `first_source`  VARCHAR(64)     NULL     COMMENT '推广链接/广告渠道归因;NULL=自然流量',
  `status`        TINYINT         NOT NULL DEFAULT 1 COMMENT '0封禁 1正常',
  PRIMARY KEY (`id`),
  KEY `idx_register_time` (`register_time`),
  KEY `idx_source` (`first_source`),
  KEY `idx_region` (`region`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='用户表';

-- ------------------------------------------------------------
-- 剧集维表(剧+集序)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `episode` (
  `id`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `drama_id`  BIGINT UNSIGNED NOT NULL,
  `ep_id`     BIGINT UNSIGNED NOT NULL,
  `sort_seq`  INT             NOT NULL COMMENT '剧内集序 1,2,3…,上一集判定依据',
  `title`     VARCHAR(128)    NULL,
  `total_sec` INT             NOT NULL COMMENT '该集总时长(秒)',
  UNIQUE KEY `uk_drama_ep` (`drama_id`,`ep_id`),
  PRIMARY KEY (`id`),
  KEY `idx_drama_sort` (`drama_id`,`sort_seq`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='剧集维表';

-- 剧信息(可选,集序表之外补剧名)
CREATE TABLE IF NOT EXISTS `drama` (
  `id`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `title`     VARCHAR(128) NOT NULL,
  `lang`      VARCHAR(16)  NULL COMMENT '语言/地区',
  `total_ep`  INT          NULL,
  `online_at` DATETIME     NULL,
  `status`    TINYINT      NOT NULL DEFAULT 1,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='剧主表';

-- ------------------------------------------------------------
-- 观看记录(埋点大表,按天分区)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `watch_record` (
  `id`        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`   BIGINT UNSIGNED NOT NULL,
  `drama_id`  BIGINT UNSIGNED NOT NULL,
  `ep_id`     BIGINT UNSIGNED NOT NULL,
  `watch_sec` INT             NOT NULL COMMENT '本次观看时长(秒)',
  `total_sec` INT             NOT NULL COMMENT '该集总时长(秒)',
  `event_dt`  DATETIME        NOT NULL,
  `region`    VARCHAR(32)     NULL,
  PRIMARY KEY (`id`,`event_dt`),
  KEY `idx_user` (`user_id`),
  KEY `idx_ep`  (`drama_id`,`ep_id`),
  KEY `idx_dt`  (`event_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
  PARTITION BY RANGE (TO_DAYS(`event_dt`)) (
    PARTITION p20260915 VALUES LESS THAN (TO_DAYS('2026-09-16')),
    PARTITION p20260916 VALUES LESS THAN (TO_DAYS('2026-09-17')),
    PARTITION p20260917 VALUES LESS THAN (TO_DAYS('2026-09-18')),
    PARTITION p20260918 VALUES LESS THAN (TO_DAYS('2026-09-19')),
    PARTITION p20260919 VALUES LESS THAN (TO_DAYS('2026-09-20')),
    PARTITION p20260920 VALUES LESS THAN (TO_DAYS('2026-09-21')),
    PARTITION p20260921 VALUES LESS THAN (TO_DAYS('2026-09-22')),
    PARTITION p20260922 VALUES LESS THAN (TO_DAYS('2026-09-23')),
    PARTITION p20260923 VALUES LESS THAN (TO_DAYS('2026-09-24')),
    PARTITION p20260924 VALUES LESS THAN (TO_DAYS('2026-09-25')),
    PARTITION p20260925 VALUES LESS THAN (TO_DAYS('2026-09-26')),
    PARTITION p20260926 VALUES LESS THAN (TO_DAYS('2026-09-27')),
    PARTITION p20260927 VALUES LESS THAN (TO_DAYS('2026-09-28')),
    PARTITION p20260928 VALUES LESS THAN (TO_DAYS('2026-09-29')),
    PARTITION p20260929 VALUES LESS THAN (TO_DAYS('2026-09-30')),
    PARTITION p20260930 VALUES LESS THAN (TO_DAYS('2026-10-01')),
    PARTITION p20261001 VALUES LESS THAN (TO_DAYS('2026-10-02')),
    PARTITION p20261002 VALUES LESS THAN (TO_DAYS('2026-10-03')),
    PARTITION p20261003 VALUES LESS THAN (TO_DAYS('2026-10-04')),
    PARTITION p_max VALUES LESS THAN MAXVALUE
  );

-- ------------------------------------------------------------
-- 曝光/点击事件(埋点,同样按天分区)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `exposure_click_event` (
  `id`         BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`    BIGINT UNSIGNED NOT NULL,
  `event_type` ENUM('exposure','click') NOT NULL,
  `scene`      VARCHAR(32)     NULL COMMENT '场景: 首页/剧场列表/详情页/播放页…',
  `drama_id`   BIGINT UNSIGNED NOT NULL,
  `ep_id`      BIGINT UNSIGNED NULL,
  `channel_id` VARCHAR(64)     NULL COMMENT '来源渠道,对齐 first_source',
  `event_dt`   DATETIME        NOT NULL,
  PRIMARY KEY (`id`,`event_dt`),
  KEY `idx_drama_dt` (`drama_id`,`event_dt`),
  KEY `idx_type` (`event_type`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
  PARTITION BY RANGE (TO_DAYS(`event_dt`)) (
    PARTITION p20260915 VALUES LESS THAN (TO_DAYS('2026-09-16')),
    PARTITION p20260916 VALUES LESS THAN (TO_DAYS('2026-09-17')),
    PARTITION p20260917 VALUES LESS THAN (TO_DAYS('2026-09-18')),
    PARTITION p20260918 VALUES LESS THAN (TO_DAYS('2026-09-19')),
    PARTITION p20260919 VALUES LESS THAN (TO_DAYS('2026-09-20')),
    PARTITION p20260920 VALUES LESS THAN (TO_DAYS('2026-09-21')),
    PARTITION p20260921 VALUES LESS THAN (TO_DAYS('2026-09-22')),
    PARTITION p20260922 VALUES LESS THAN (TO_DAYS('2026-09-23')),
    PARTITION p20260923 VALUES LESS THAN (TO_DAYS('2026-09-24')),
    PARTITION p20260924 VALUES LESS THAN (TO_DAYS('2026-09-25')),
    PARTITION p20260925 VALUES LESS THAN (TO_DAYS('2026-09-26')),
    PARTITION p20260926 VALUES LESS THAN (TO_DAYS('2026-09-27')),
    PARTITION p20260927 VALUES LESS THAN (TO_DAYS('2026-09-28')),
    PARTITION p20260928 VALUES LESS THAN (TO_DAYS('2026-09-29')),
    PARTITION p20260929 VALUES LESS THAN (TO_DAYS('2026-09-30')),
    PARTITION p20260930 VALUES LESS THAN (TO_DAYS('2026-10-01')),
    PARTITION p20261001 VALUES LESS THAN (TO_DAYS('2026-10-02')),
    PARTITION p20261002 VALUES LESS THAN (TO_DAYS('2026-10-03')),
    PARTITION p20261003 VALUES LESS THAN (TO_DAYS('2026-10-04')),
    PARTITION p_max VALUES LESS THAN MAXVALUE
  );

-- ------------------------------------------------------------
-- 支付订单/积分(业务库表,不用分区)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `payment_order` (
  `id`           BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id`      BIGINT UNSIGNED NOT NULL,
  `order_no`     VARCHAR(64)     NOT NULL,
  `payment_type` ENUM('single_ep','vip_3d','vip_7d','vip_month','vip_quarter','vip_year','kb_buy') NOT NULL COMMENT 'kb_buy=充值K币',
  `amount`       DECIMAL(10,2)   NOT NULL,
  `currency`     VARCHAR(8)      NOT NULL DEFAULT 'USD',
  `platform`     ENUM('apple','google') NOT NULL,
  `ep_id`        BIGINT UNSIGNED NULL COMMENT '单集解锁时关联的 ep',
  `kb_amount`    INT             NULL COMMENT '充值K币时到账的K币数',
  `pay_time`     DATETIME        NOT NULL,
  `status`       TINYINT         NOT NULL DEFAULT 1 COMMENT '0失败 1成功',
  PRIMARY KEY (`id`),
  KEY `idx_user_time` (`user_id`,`pay_time`),
  KEY `idx_type` (`payment_type`),
  KEY `idx_pay_time` (`pay_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='充值订单(业务库)';

-- ------------------------------------------------------------
-- K币(虚拟货币,2026-09-18 用户确认: 之前叫「积分/coin」,统一为 K币)
-- ------------------------------------------------------------
-- 业务逻辑(用户确认):
--   1. 用户可直接「单集解锁」看剧(payment_type=single_ep, 真钱)
--   2. 也可「充值 K币」(payment_type=kb_buy),用 K币解锁看剧
--   3. K币余额不足时 → 弹框,提供三种选择:
--        充值K币 / 购买单集 / 开通会员  (组合方式看运营侧策略)

-- K币账户(余额是状态,不是流水 —— 算「余额不足触发了多少次」需要它)
CREATE TABLE IF NOT EXISTS `kb_account` (
  `user_id`     BIGINT UNSIGNED NOT NULL,
  `balance`     INT             NOT NULL DEFAULT 0 COMMENT '当前K币余额',
  `total_buy`   INT             NOT NULL DEFAULT 0 COMMENT '累计充值K币数',
  `total_spend` INT             NOT NULL DEFAULT 0 COMMENT '累计消耗K币数',
  `update_time` DATETIME        NOT NULL,
  PRIMARY KEY (`user_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='K币账户';

-- K币流水
CREATE TABLE IF NOT EXISTS `kb_tx` (
  `id`      BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `user_id` BIGINT UNSIGNED NOT NULL,
  `type`    ENUM('buy','consume') NOT NULL COMMENT 'buy=充值到账 / consume=解锁扣减',
  `amount`  INT             NOT NULL COMMENT '正数;方向由 type 表达',
  `balance_after` INT       NULL     COMMENT '变动后余额(便于对账)',
  `ep_id`   BIGINT UNSIGNED NULL     COMMENT '扣K币解锁的是哪一集',
  `tx_time` DATETIME        NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_user` (`user_id`),
  KEY `idx_time` (`tx_time`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='K币流水';

-- 解锁弹框事件(⚠️ 运营策略 × 转化的漏斗 + 归因)
-- ✅ 2026-09-18 用户确认的完整逻辑:
--   1. 余额不足 → 弹框提供「充值K币 / 购买单集 / 开通会员」组合(组合看运营策略)
--   2. 相关埋点: 是否打开弹窗 / 是否停留 3 秒 / 是否在此弹窗充值
--   3. ★ 不同的弹窗对应不同的运营策略、不同的后台配置,配置人员也不一样 → 需要归因维度
--   4. ★ 充值归因窗口: 打开且未退出弹窗,5 分钟内 (用户确认 2026-09-18)
--
-- ★★ 2026-09-20 用户纠正 —— stay_3s 不是转化的门槛:
--   「充值行为本身就是曝光后的行为,曝光不是目的啊,引导用户充值才是目的,怎么可能不算数。」
--   → stay_3s 定位为【过程观察指标】(用户有没有认真看弹框内容)
--   → charge 有两条【并列】路径: 停留后充 / 秒充(未停留3秒)
--   → 转化率分母必须用 open,不能用 stay_3s
--        open → charge        ✅ 正确
--        stay_3s → charge     ❌ 会把秒充这批高意向用户当成「无效曝光」丢掉
--
-- 模型: 「一行一事件」—— 以 popup_id 串联同一次弹框的漏斗
--   trigger(触发) → open(打开) → stay_3s(停留3秒,旁路观察) → charge(充值) / close(关闭)
--   ⚠️ stay_3s 若客户端未单独埋点,可由 close.event_dt - open.event_dt >= 3 推导
CREATE TABLE IF NOT EXISTS `unlock_popup_event` (
  `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `popup_id`      VARCHAR(64)     NOT NULL COMMENT '弹框实例ID,串联同一次弹框的漏斗',
  `user_id`       BIGINT UNSIGNED NOT NULL,
  `drama_id`      BIGINT UNSIGNED NOT NULL,
  `ep_id`         BIGINT UNSIGNED NOT NULL COMMENT '想解锁但余额不足的那一集',
  `event_type`    ENUM('trigger','open','stay_3s','charge','close') NOT NULL COMMENT '弹框漏斗事件;stay_3s=观察指标非关卡',
  `kb_balance`    INT             NOT NULL COMMENT '弹框时的余额',
  `options`       VARCHAR(64)     NOT NULL COMMENT '弹框选项组合,如 kb,single,vip',
  `strategy_id`   VARCHAR(32)     NULL COMMENT '运营策略ID(不同策略对应不同后台配置)',
  `config_owner`  VARCHAR(32)     NULL COMMENT '配置人员/团队(不同人配不同策略)',
  `charge_type`   ENUM('kb','single','vip') NULL COMMENT 'event_type=charge 时:用户选了哪种',
  `charge_amount` DECIMAL(10,2)   NULL COMMENT 'event_type=charge 时:金额',
  `event_dt`      DATETIME        NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_popup` (`popup_id`),
  KEY `idx_dt` (`event_dt`),
  KEY `idx_user` (`user_id`),
  KEY `idx_strategy` (`strategy_id`),
  KEY `idx_type` (`event_type`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='解锁弹框事件(漏斗+策略归因)';

-- ------------------------------------------------------------
-- 投放/广告侧(示意结构,数据在 Hologres 报表)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS `ad_spend` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `channel_id`  VARCHAR(64) NOT NULL,
  `campaign_id` VARCHAR(64) NOT NULL,
  `cost_amt`    DECIMAL(14,2) NOT NULL,
  `report_dt`   DATE        NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_channel_dt` (`channel_id`,`report_dt`),
  KEY `idx_dt` (`report_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='投放消耗(广告平台报表→数仓)';

CREATE TABLE IF NOT EXISTS `ad_revenue` (
  `id`          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  `channel_id` VARCHAR(64) NOT NULL,
  `revenue_amt` DECIMAL(14,2) NOT NULL,
  `report_dt`  DATE        NOT NULL,
  PRIMARY KEY (`id`),
  KEY `idx_channel_dt` (`channel_id`,`report_dt`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='广告收入(回传报表→数仓)';

-- ============================================================
-- 校验口径 SQL
-- 灌数后可跑,每个数字应当落在业务常识区间
-- ============================================================
-- ① 完播率(75%): 看某剧全集趋势
-- ② 剧集留存: sort_seq 相邻集
-- ③ 剧留存漏斗: 第 1 集基 vs 各集
-- ④ ROI: 充值+广告收入 / 消耗
-- ⑤ 剧级点击率: click/exposure
-- (具体 SQL 见 project_a/sql/verify.sql)