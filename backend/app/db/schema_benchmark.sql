-- =========================================================
-- 街巷时尚度评价平台 —— 专家标杆校准扩展表
-- 依赖 schema.sql（需先执行，本文件引用 street_type 表外键）。
--
-- 职责分层：
--   标杆名单  benchmark_street      —— 每类型 2 条专家满分标杆，换标杆改表即可
--   校准参数  benchmark_calibration —— 类型级原始综合分 S_b 与归一化系数 k
--   锚点分明细 benchmark_anchor     —— 逐指标原始分与归一化分，摊平行存
--
-- 设计要点：
--   1. 锚点摊平存（一指标一行），不塞 JSON —— 需要按指标 code 反查与逐项维护，
--      与 annotation_attribute 的取舍一致。
--   2. 数据由 scripts/calibrate_benchmarks.py 校准生成（upsert 幂等）；
--      无锚点记录时评分链路整体降级为原有逻辑。
--   3. 推导权重落在 metric_template 各类型分组（克隆模板），历史评价按
--      metric_id 隔离不受影响。
-- 引擎/字符集：InnoDB + utf8mb4
-- =========================================================

SET NAMES utf8mb4;

-- =========================================================
-- 一、标杆街巷名单（一街一行）
-- =========================================================

CREATE TABLE benchmark_street (
    id             BIGINT       NOT NULL AUTO_INCREMENT,
    street_type_id BIGINT       NOT NULL,
    name           VARCHAR(100) NOT NULL COMMENT '标杆街巷名，如 山塘街',
    city           VARCHAR(50)  NOT NULL COMMENT '所在城市（不含「市」后缀亦可，匹配时归一化）',
    district       VARCHAR(50)  NULL COMMENT '行政区，仅作辅助消歧（如张园限定上海静安）',
    create_time    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_benchmark_street (street_type_id, name),
    CONSTRAINT fk_benchmark_street_type FOREIGN KEY (street_type_id) REFERENCES street_type (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='专家标杆街巷名单';

-- =========================================================
-- 二、类型级校准参数（一类型一行）
-- =========================================================

CREATE TABLE benchmark_calibration (
    id             BIGINT        NOT NULL AUTO_INCREMENT,
    street_type_id BIGINT        NOT NULL,
    raw_total      DECIMAL(4,2)  NOT NULL COMMENT '标杆原始锚点在新权重下的加权综合分 S_b',
    scale_k        DECIMAL(6,4)  NOT NULL COMMENT '满分归一化系数 k = 4/(S_b-1)',
    update_time    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_benchmark_calibration_type (street_type_id),
    CONSTRAINT fk_benchmark_calibration_type FOREIGN KEY (street_type_id) REFERENCES street_type (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='标杆校准参数（类型级）';

-- =========================================================
-- 三、指标级锚点分（一指标一行）
-- =========================================================

CREATE TABLE benchmark_anchor (
    id             BIGINT        NOT NULL AUTO_INCREMENT,
    street_type_id BIGINT        NOT NULL,
    metric_code    VARCHAR(50)   NOT NULL COMMENT '三级指标 code，与 fashion_metric.code 对齐',
    raw_score      DECIMAL(3,1)  NOT NULL COMMENT '原始锚点分（两条标杆逐指标均值，1~5）',
    anchor_score   DECIMAL(3,1)  NOT NULL COMMENT '归一化锚点分 a''=min(5,1+(a-1)·k)，运行时软参照与数值校准用',
    create_time    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    update_time    DATETIME      NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    UNIQUE KEY uk_benchmark_anchor (street_type_id, metric_code),
    CONSTRAINT fk_benchmark_anchor_type FOREIGN KEY (street_type_id) REFERENCES street_type (id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='标杆锚点分（指标级）';