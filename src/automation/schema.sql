-- Milestone 1: 新增自動化資料管線與風險評分 schema（絕不動 public / recovery 既有表）
CREATE SCHEMA IF NOT EXISTS automation;
CREATE SCHEMA IF NOT EXISTS risk;

CREATE TABLE IF NOT EXISTS automation.bao2_reservoir_daily (
    obs_date DATE PRIMARY KEY,
    station_no TEXT,
    reservoir_name TEXT,
    water_level DOUBLE PRECISION,
    effective_storage DOUBLE PRECISION,
    effective_capacity DOUBLE PRECISION,
    storage_rate DOUBLE PRECISION,
    inflow DOUBLE PRECISION,
    outflow DOUBLE PRECISION,
    rainfall DOUBLE PRECISION,
    raw_obs_time TEXT,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS automation.weather_daily (
    stno TEXT NOT NULL,
    obs_date DATE NOT NULL,
    pp01 DOUBLE PRECISION,
    tx01 DOUBLE PRECISION,
    tx02 DOUBLE PRECISION,
    rh01 DOUBLE PRECISION,
    wd01 DOUBLE PRECISION,
    ps01 DOUBLE PRECISION,
    raw_tokens JSONB NOT NULL DEFAULT '{}'::jsonb,
    quality_flags JSONB NOT NULL DEFAULT '{}'::jsonb,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (stno, obs_date)
);

CREATE TABLE IF NOT EXISTS automation.wra_drought_warnings (
    id SERIAL PRIMARY KEY,
    warning_date DATE NOT NULL,
    level TEXT NOT NULL,
    reservoir_name TEXT NOT NULL,
    region TEXT,
    title TEXT NOT NULL,
    is_hsinchu_bao2 BOOLEAN NOT NULL DEFAULT FALSE,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (warning_date, reservoir_name, region, level, title)
);

CREATE TABLE IF NOT EXISTS automation.noaa_oni_monthly (
    year INT NOT NULL,
    season TEXT NOT NULL,
    oni_value DOUBLE PRECISION,
    enso_phase TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (year, season)
);

CREATE TABLE IF NOT EXISTS automation.crawl_runs (
    run_id SERIAL PRIMARY KEY,
    job_name TEXT NOT NULL,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    status TEXT NOT NULL,
    rows_upserted INT NOT NULL DEFAULT 0,
    details JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS risk.daily_scores (
    score_date DATE PRIMARY KEY,
    storage_rate DOUBLE PRECISION,
    storage_risk DOUBLE PRECISION,
    llm_text_risk DOUBLE PRECISION,
    enso_phase TEXT,
    enso_multiplier DOUBLE PRECISION,
    composite_risk DOUBLE PRECISION,
    alert_level TEXT,
    model_version TEXT NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 新聞稿（公告/預報/新聞）事實來源；published_at 必須為真實發布時戳，不得以抓取時間冒充
CREATE TABLE IF NOT EXISTS automation.news_bulletins (
    id SERIAL PRIMARY KEY,
    park_id TEXT NOT NULL CHECK (park_id IN ('hsinchu','central','southern','national')),
    source_type TEXT NOT NULL CHECK (source_type IN ('wra_drought_warning','wra_bulletin','cwa_outlook','park_news')),
    source_name TEXT NOT NULL,
    published_at TIMESTAMPTZ NOT NULL,
    published_date DATE NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    url TEXT NOT NULL,
    content_sha256 TEXT NOT NULL UNIQUE,
    is_provisional BOOLEAN NOT NULL DEFAULT FALSE,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_news_bulletins_park_pub ON automation.news_bulletins (park_id, published_at DESC);

-- 模型守門表：每晚過 6 道閘門重訓，且須不退步才可接班為 champion
CREATE TABLE IF NOT EXISTS risk.model_registry (
    model_id SERIAL PRIMARY KEY,
    park_id TEXT NOT NULL CHECK (park_id IN ('hsinchu','central','southern')),
    horizon INT NOT NULL CHECK (horizon IN (7, 14)),
    model_version TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('champion','challenger','retired','frozen_baseline')),
    last_trained_at TIMESTAMPTZ NOT NULL,
    train_data_latest DATE NOT NULL,
    inference_data_latest DATE,
    val_rmse DOUBLE PRECISION,
    val_mae DOUBLE PRECISION,
    qc_passed BOOLEAN NOT NULL DEFAULT FALSE,
    promoted_reason TEXT,
    artifact_path TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (park_id, horizon, model_version)
);

-- 5x5 風險矩陣每日評分（含證據引文與來源追蹤）
CREATE TABLE IF NOT EXISTS risk.matrix_5x5_daily (
    score_date DATE NOT NULL,
    park_id TEXT NOT NULL CHECK (park_id IN ('hsinchu','central','southern')),
    horizon INT NOT NULL DEFAULT 14 CHECK (horizon IN (7, 14)),
    prob_scarcity_pct DOUBLE PRECISION NOT NULL CHECK (prob_scarcity_pct >= 0 AND prob_scarcity_pct <= 100),
    likelihood_level INT NOT NULL CHECK (likelihood_level BETWEEN 1 AND 5),
    impact_level INT NOT NULL CHECK (impact_level BETWEEN 1 AND 5),
    risk_score INT NOT NULL CHECK (risk_score BETWEEN 1 AND 25),
    alert_light TEXT NOT NULL CHECK (alert_light IN ('藍燈','綠燈','黃燈','橘燈','紅燈')),
    evidence_quote TEXT,
    source_url TEXT,
    source_published_at TIMESTAMPTZ,
    bulletin_id INT REFERENCES automation.news_bulletins(id),
    scorer_model TEXT NOT NULL,
    prob_model_version TEXT NOT NULL,
    computed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (score_date, park_id, horizon)
);

CREATE TABLE IF NOT EXISTS automation.wra_reservoir_official_backfill (
    obs_date DATE NOT NULL,
    station_no TEXT NOT NULL,
    reservoir_id INT NOT NULL,
    reservoir_name TEXT NOT NULL,
    raw_obs_time TEXT,
    water_level_m DOUBLE PRECISION,
    effective_storage DOUBLE PRECISION,
    storage_rate_pct DOUBLE PRECISION,
    basin_rainfall_mm DOUBLE PRECISION,
    inflow_total DOUBLE PRECISION,
    outflow_total DOUBLE PRECISION,
    qc_flag TEXT,
    backfill_reason TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'fhy_wra_GetComparision',
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (obs_date, station_no)
);
CREATE INDEX IF NOT EXISTS idx_wra_backfill_res_date ON automation.wra_reservoir_official_backfill (reservoir_id, obs_date);

CREATE TABLE IF NOT EXISTS automation.nstc_park_water_usage (
    park_id TEXT NOT NULL CHECK (park_id IN ('hsinchu','central','southern')),
    park_group TEXT NOT NULL,
    sub_park_name TEXT NOT NULL,
    is_main_site BOOLEAN NOT NULL DEFAULT FALSE,
    roc_year INT NOT NULL,
    ad_year INT NOT NULL,
    month INT NOT NULL CHECK (month BETWEEN 1 AND 12),
    period_month DATE NOT NULL,
    usage_cmd DOUBLE PRECISION,
    reclaimed_cmd DOUBLE PRECISION,
    reclaimed_note TEXT,
    release_date DATE,
    source_url TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (park_id, sub_park_name, period_month)
);
CREATE INDEX IF NOT EXISTS idx_nstc_water_park_period ON automation.nstc_park_water_usage (park_id, period_month DESC);
