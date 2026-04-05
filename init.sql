-- ============================================================
--  Pharmacy Platform Database Schema
--  PostgreSQL 15
--  Schema isolation per service with shared enums
-- ============================================================

-- ─── Extensions ───────────────────────────────────────────────────
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";        -- for fuzzy product search
CREATE EXTENSION IF NOT EXISTS "btree_gin";       -- composite GIN indexes

-- ─── Schemas (service isolation) ──────────────────────────────────
CREATE SCHEMA IF NOT EXISTS auth;
CREATE SCHEMA IF NOT EXISTS inventory;
CREATE SCHEMA IF NOT EXISTS sales;
CREATE SCHEMA IF NOT EXISTS orders;
CREATE SCHEMA IF NOT EXISTS warehouse;
CREATE SCHEMA IF NOT EXISTS analytics;
CREATE SCHEMA IF NOT EXISTS ai_audit;

-- ─── Shared Enums ─────────────────────────────────────────────────
CREATE TYPE user_role AS ENUM ('admin', 'pharmacist', 'supervisor', 'warehouse_staff');
CREATE TYPE order_status AS ENUM ('pending', 'approved', 'dispatched', 'delivered', 'cancelled');
CREATE TYPE sale_type AS ENUM ('prescription', 'otc');
CREATE TYPE alert_type AS ENUM ('low_stock', 'near_expiry', 'expiry', 'anomaly');
CREATE TYPE alert_severity AS ENUM ('info', 'warning', 'critical');

-- ═══════════════════════════════════════════════════════════════════
--  AUTH SCHEMA
-- ═══════════════════════════════════════════════════════════════════

CREATE TABLE auth.users (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    email           VARCHAR(255) UNIQUE NOT NULL,
    hashed_password VARCHAR(255) NOT NULL,
    role            user_role NOT NULL DEFAULT 'pharmacist',
    store_id        UUID,                               -- NULL = warehouse/admin
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    is_verified     BOOLEAN NOT NULL DEFAULT FALSE,
    last_login      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE auth.refresh_tokens (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id     UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    token_hash  VARCHAR(64) NOT NULL UNIQUE,
    expires_at  TIMESTAMPTZ NOT NULL,
    revoked     BOOLEAN NOT NULL DEFAULT FALSE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE auth.permissions (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    role        user_role NOT NULL,
    resource    VARCHAR(100) NOT NULL,   -- e.g. 'inventory', 'sales', 'reports'
    action      VARCHAR(50) NOT NULL,    -- e.g. 'read', 'write', 'delete', 'approve'
    UNIQUE (role, resource, action)
);

CREATE TABLE auth.audit_log (
    id          BIGSERIAL PRIMARY KEY,
    user_id     UUID REFERENCES auth.users(id),
    action      VARCHAR(100) NOT NULL,
    resource    VARCHAR(100),
    resource_id VARCHAR(100),
    ip_address  INET,
    user_agent  TEXT,
    success     BOOLEAN NOT NULL,
    details     JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── Auth Indexes ──────────────────────────────────────────────────
CREATE INDEX idx_users_email ON auth.users(email);
CREATE INDEX idx_users_role ON auth.users(role);
CREATE INDEX idx_users_store_id ON auth.users(store_id);
CREATE INDEX idx_refresh_tokens_user ON auth.refresh_tokens(user_id, revoked);
CREATE INDEX idx_audit_log_user ON auth.audit_log(user_id, created_at DESC);
CREATE INDEX idx_audit_log_resource ON auth.audit_log(resource, resource_id);

-- ═══════════════════════════════════════════════════════════════════
--  INVENTORY SCHEMA
-- ═══════════════════════════════════════════════════════════════════

CREATE TABLE inventory.stores (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    code        VARCHAR(10) UNIQUE NOT NULL,
    name        VARCHAR(255) NOT NULL,
    address     TEXT NOT NULL,
    city        VARCHAR(100) NOT NULL,
    phone       VARCHAR(20),
    manager_id  UUID,                                -- FK to auth.users
    is_active   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE inventory.categories (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name        VARCHAR(100) UNIQUE NOT NULL,
    parent_id   UUID REFERENCES inventory.categories(id),
    description TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE inventory.products (
    id                  UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    sku                 VARCHAR(50) UNIQUE NOT NULL,
    name                VARCHAR(255) NOT NULL,
    generic_name        VARCHAR(255),
    category_id         UUID REFERENCES inventory.categories(id),
    manufacturer        VARCHAR(255),
    requires_rx         BOOLEAN NOT NULL DEFAULT FALSE,
    unit                VARCHAR(20) NOT NULL DEFAULT 'units',
    unit_price          NUMERIC(10,2) NOT NULL,
    min_stock_level     INTEGER NOT NULL DEFAULT 10,
    reorder_quantity    INTEGER NOT NULL DEFAULT 50,
    description         TEXT,
    hsn_code            VARCHAR(20),               -- Indian tax harmonisation
    gst_rate            NUMERIC(5,2) NOT NULL DEFAULT 12.0,
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    search_vector       TSVECTOR,                  -- full-text search
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE inventory.product_batches (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    product_id      UUID NOT NULL REFERENCES inventory.products(id),
    batch_number    VARCHAR(100) NOT NULL,
    expiry_date     DATE NOT NULL,
    manufacture_date DATE,
    mrp             NUMERIC(10,2) NOT NULL,           -- max retail price
    cost_price      NUMERIC(10,2) NOT NULL,
    quantity_in     INTEGER NOT NULL,                  -- received qty
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(product_id, batch_number)
);

CREATE TABLE inventory.stock (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    store_id        UUID NOT NULL REFERENCES inventory.stores(id),
    product_id      UUID NOT NULL REFERENCES inventory.products(id),
    batch_id        UUID NOT NULL REFERENCES inventory.product_batches(id),
    quantity        INTEGER NOT NULL DEFAULT 0,
    reserved        INTEGER NOT NULL DEFAULT 0,        -- reserved for pending orders
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(store_id, product_id, batch_id),
    CONSTRAINT stock_non_negative CHECK (quantity >= 0),
    CONSTRAINT reserved_non_negative CHECK (reserved >= 0)
);

-- Aggregated view per store+product (across all batches)
CREATE TABLE inventory.stock_summary (
    store_id        UUID NOT NULL REFERENCES inventory.stores(id),
    product_id      UUID NOT NULL REFERENCES inventory.products(id),
    total_quantity  INTEGER NOT NULL DEFAULT 0,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (store_id, product_id)
);

CREATE TABLE inventory.stock_movements (
    id              BIGSERIAL PRIMARY KEY,
    store_id        UUID NOT NULL REFERENCES inventory.stores(id),
    product_id      UUID NOT NULL REFERENCES inventory.products(id),
    batch_id        UUID NOT NULL REFERENCES inventory.product_batches(id),
    quantity_delta  INTEGER NOT NULL,
    movement_type   VARCHAR(30) NOT NULL,              -- sale, receive, adjust, return, write_off
    reference_id    UUID,                              -- sale_id, order_id, etc.
    reason          TEXT,
    performed_by    UUID,                              -- user_id
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE inventory.expiry_alerts (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    product_id      UUID NOT NULL REFERENCES inventory.products(id),
    batch_id        UUID NOT NULL REFERENCES inventory.product_batches(id),
    store_id        UUID NOT NULL REFERENCES inventory.stores(id),
    alert_type      alert_type NOT NULL,
    severity        alert_severity NOT NULL,
    message         TEXT NOT NULL,
    acknowledged    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ─── Inventory Indexes ─────────────────────────────────────────────
CREATE INDEX idx_products_sku ON inventory.products(sku);
CREATE INDEX idx_products_name_trgm ON inventory.products USING GIN (name gin_trgm_ops);
CREATE INDEX idx_products_search ON inventory.products USING GIN (search_vector);
CREATE INDEX idx_products_category ON inventory.products(category_id);
CREATE INDEX idx_batches_expiry ON inventory.product_batches(expiry_date);
CREATE INDEX idx_batches_product ON inventory.product_batches(product_id);
CREATE INDEX idx_stock_store_product ON inventory.stock(store_id, product_id);
CREATE INDEX idx_stock_batch ON inventory.stock(batch_id);
CREATE INDEX idx_movements_store_date ON inventory.stock_movements(store_id, created_at DESC);
CREATE INDEX idx_movements_product_date ON inventory.stock_movements(product_id, created_at DESC);
CREATE INDEX idx_movements_type ON inventory.stock_movements(movement_type);
CREATE INDEX idx_expiry_alerts_store ON inventory.expiry_alerts(store_id, acknowledged);
CREATE INDEX idx_expiry_alerts_date ON inventory.expiry_alerts(created_at DESC);

-- Full-text search trigger
CREATE OR REPLACE FUNCTION inventory.products_search_vector_update() RETURNS TRIGGER AS $$
BEGIN
    NEW.search_vector := to_tsvector('english',
        coalesce(NEW.name, '') || ' ' ||
        coalesce(NEW.generic_name, '') || ' ' ||
        coalesce(NEW.manufacturer, '') || ' ' ||
        coalesce(NEW.sku, '')
    );
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER products_search_vector_trigger
BEFORE INSERT OR UPDATE ON inventory.products
FOR EACH ROW EXECUTE FUNCTION inventory.products_search_vector_update();

-- ═══════════════════════════════════════════════════════════════════
--  SALES SCHEMA
-- ═══════════════════════════════════════════════════════════════════

CREATE TABLE sales.transactions (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    invoice_number  VARCHAR(30) UNIQUE NOT NULL,
    store_id        UUID NOT NULL,
    pharmacist_id   UUID NOT NULL,
    customer_name   VARCHAR(255),
    customer_phone  VARCHAR(20),
    sale_type       sale_type NOT NULL DEFAULT 'otc',
    prescription_id UUID,
    subtotal        NUMERIC(12,2) NOT NULL,
    discount        NUMERIC(12,2) NOT NULL DEFAULT 0,
    gst_amount      NUMERIC(12,2) NOT NULL,
    total           NUMERIC(12,2) NOT NULL,
    payment_method  VARCHAR(30) NOT NULL DEFAULT 'cash',
    payment_ref     VARCHAR(100),
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE sales.transaction_items (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    transaction_id  UUID NOT NULL REFERENCES sales.transactions(id) ON DELETE CASCADE,
    product_id      UUID NOT NULL,
    batch_id        UUID NOT NULL,
    product_name    VARCHAR(255) NOT NULL,            -- snapshot at time of sale
    quantity        INTEGER NOT NULL,
    unit_price      NUMERIC(10,2) NOT NULL,
    discount_pct    NUMERIC(5,2) NOT NULL DEFAULT 0,
    gst_rate        NUMERIC(5,2) NOT NULL,
    line_total      NUMERIC(12,2) NOT NULL,
    CONSTRAINT qty_positive CHECK (quantity > 0)
);

CREATE TABLE sales.prescriptions (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    store_id        UUID NOT NULL,
    doctor_name     VARCHAR(255),
    doctor_reg      VARCHAR(100),
    patient_name    VARCHAR(255) NOT NULL,
    patient_age     INTEGER,
    prescription_date DATE NOT NULL,
    image_url       TEXT,                              -- S3/MinIO path
    verified_by     UUID,
    verified_at     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE sales.daily_sales_summary (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    store_id        UUID NOT NULL,
    sale_date       DATE NOT NULL,
    total_txns      INTEGER NOT NULL DEFAULT 0,
    total_revenue   NUMERIC(14,2) NOT NULL DEFAULT 0,
    total_gst       NUMERIC(14,2) NOT NULL DEFAULT 0,
    cash_sales      NUMERIC(14,2) NOT NULL DEFAULT 0,
    card_sales      NUMERIC(14,2) NOT NULL DEFAULT 0,
    upi_sales       NUMERIC(14,2) NOT NULL DEFAULT 0,
    rx_count        INTEGER NOT NULL DEFAULT 0,
    otc_count       INTEGER NOT NULL DEFAULT 0,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(store_id, sale_date)
);

-- ─── Sales Indexes ─────────────────────────────────────────────────
CREATE INDEX idx_transactions_store_date ON sales.transactions(store_id, created_at DESC);
CREATE INDEX idx_transactions_pharmacist ON sales.transactions(pharmacist_id);
CREATE INDEX idx_transactions_invoice ON sales.transactions(invoice_number);
CREATE INDEX idx_transactions_date ON sales.transactions(created_at DESC);
CREATE INDEX idx_txn_items_transaction ON sales.transaction_items(transaction_id);
CREATE INDEX idx_txn_items_product ON sales.transaction_items(product_id, created_at);
CREATE INDEX idx_daily_summary_store_date ON sales.daily_sales_summary(store_id, sale_date DESC);

-- ═══════════════════════════════════════════════════════════════════
--  ORDERS SCHEMA
-- ═══════════════════════════════════════════════════════════════════

CREATE TABLE orders.replenishment_orders (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    order_number    VARCHAR(30) UNIQUE NOT NULL,
    store_id        UUID NOT NULL,
    requested_by    UUID NOT NULL,
    approved_by     UUID,
    status          order_status NOT NULL DEFAULT 'pending',
    notes           TEXT,
    auto_generated  BOOLEAN NOT NULL DEFAULT FALSE,
    requested_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    approved_at     TIMESTAMPTZ,
    dispatched_at   TIMESTAMPTZ,
    delivered_at    TIMESTAMPTZ
);

CREATE TABLE orders.order_items (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    order_id        UUID NOT NULL REFERENCES orders.replenishment_orders(id) ON DELETE CASCADE,
    product_id      UUID NOT NULL,
    requested_qty   INTEGER NOT NULL,
    approved_qty    INTEGER,
    dispatched_qty  INTEGER,
    unit_cost       NUMERIC(10,2),
    CONSTRAINT req_qty_positive CHECK (requested_qty > 0)
);

-- ─── Orders Indexes ────────────────────────────────────────────────
CREATE INDEX idx_orders_store ON orders.replenishment_orders(store_id, status);
CREATE INDEX idx_orders_status ON orders.replenishment_orders(status, requested_at DESC);
CREATE INDEX idx_order_items_order ON orders.order_items(order_id);
CREATE INDEX idx_order_items_product ON orders.order_items(product_id);

-- ═══════════════════════════════════════════════════════════════════
--  AI AUDIT SCHEMA
-- ═══════════════════════════════════════════════════════════════════

CREATE TABLE ai_audit.prediction_log (
    id              BIGSERIAL PRIMARY KEY,
    service         VARCHAR(50) NOT NULL,             -- 'forecasting', 'anomaly', 'chat'
    input_data      JSONB NOT NULL,
    prediction      JSONB NOT NULL,
    confidence      NUMERIC(5,4),
    model_version   VARCHAR(50),
    explanation     TEXT,                             -- human-readable reasoning
    latency_ms      INTEGER,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE ai_audit.anomaly_events (
    id              BIGSERIAL PRIMARY KEY,
    store_id        UUID,
    product_id      UUID,
    anomaly_type    VARCHAR(50) NOT NULL,
    detected_value  NUMERIC,
    expected_range  JSONB,
    severity        alert_severity NOT NULL,
    explanation     TEXT NOT NULL,
    acknowledged    BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_prediction_log_service ON ai_audit.prediction_log(service, created_at DESC);
CREATE INDEX idx_anomaly_store ON ai_audit.anomaly_events(store_id, created_at DESC);

-- ─── Default permissions seed data ────────────────────────────────
INSERT INTO auth.permissions (role, resource, action) VALUES
  ('admin', '*', '*'),
  ('pharmacist', 'inventory', 'read'),
  ('pharmacist', 'sales', 'write'),
  ('pharmacist', 'sales', 'read'),
  ('pharmacist', 'prescriptions', 'write'),
  ('supervisor', 'inventory', 'read'),
  ('supervisor', 'inventory', 'write'),
  ('supervisor', 'sales', 'read'),
  ('supervisor', 'reports', 'read'),
  ('supervisor', 'orders', 'write'),
  ('warehouse_staff', 'orders', 'read'),
  ('warehouse_staff', 'warehouse', 'write'),
  ('warehouse_staff', 'inventory', 'read')
ON CONFLICT DO NOTHING;