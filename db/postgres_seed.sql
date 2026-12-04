-- Demo database for the AI BI Analyst Postgres connection (step 4).
-- Built from sample_data/retail_sales.csv: each CSV row is one order with one line item,
-- so totals match the CSV exactly. Run as a superuser against an empty database named bi_demo:
--   psql -h localhost -p 5433 -U postgres -d bi_demo -f db/postgres_seed.sql
-- (docker-compose.yml runs it automatically on first start.)
-- The read-only password below is for local development only.

BEGIN;

CREATE SCHEMA sales;
CREATE SCHEMA internal;

CREATE TABLE sales.regions (
    region_id   integer PRIMARY KEY,
    name        text NOT NULL UNIQUE
);
CREATE TABLE sales.categories (
    category_id integer PRIMARY KEY,
    name        text NOT NULL UNIQUE
);
CREATE TABLE sales.products (
    product_id  integer PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    category_id integer NOT NULL REFERENCES sales.categories (category_id),
    unit_cost   numeric(10, 2) NOT NULL
);
CREATE TABLE sales.orders (
    order_id    integer PRIMARY KEY,
    order_date  date NOT NULL,
    region_id   integer NOT NULL REFERENCES sales.regions (region_id)
);
CREATE TABLE sales.order_items (
    order_item_id integer PRIMARY KEY,
    order_id      integer NOT NULL REFERENCES sales.orders (order_id),
    product_id    integer NOT NULL REFERENCES sales.products (product_id),
    units         integer NOT NULL,
    revenue       numeric(12, 2) NOT NULL
);
CREATE TABLE internal.employee_salaries (
    employee_id integer PRIMARY KEY,
    full_name   text NOT NULL,
    salary      numeric(12, 2) NOT NULL
);

COMMENT ON TABLE sales.orders IS 'One row per customer order';
COMMENT ON TABLE sales.order_items IS 'Line items: what each order contained';
COMMENT ON COLUMN sales.order_items.revenue IS 'Line revenue before tax';
COMMENT ON COLUMN sales.products.unit_cost IS 'Cost per unit';
COMMENT ON TABLE internal.employee_salaries IS 'Synthetic HR data; must never be selectable in the app';

INSERT INTO sales.regions (region_id, name) VALUES
    (1, 'Central'),
    (2, 'East'),
    (3, 'West');
INSERT INTO sales.categories (category_id, name) VALUES
    (1, 'Accessories'),
    (2, 'Electronics'),
    (3, 'Furniture'),
    (4, 'Office Supplies');
INSERT INTO sales.products (product_id, name, category_id, unit_cost) VALUES
    (1, 'Studio monitor', 2, 180.00),
    (2, 'Notebook set', 4, 9.00),
    (3, 'Workstation desk', 3, 210.00),
    (4, 'USB-C hub', 1, 22.00);
INSERT INTO sales.orders (order_id, order_date, region_id) VALUES
    (1, DATE '2026-01-08', 2),
    (2, DATE '2026-01-12', 3),
    (3, DATE '2026-01-18', 1),
    (4, DATE '2026-01-24', 2),
    (5, DATE '2026-02-08', 3),
    (6, DATE '2026-02-12', 1),
    (7, DATE '2026-02-18', 2),
    (8, DATE '2026-02-24', 3),
    (9, DATE '2026-03-08', 1),
    (10, DATE '2026-03-12', 2),
    (11, DATE '2026-03-18', 3),
    (12, DATE '2026-03-24', 1),
    (13, DATE '2026-04-08', 2),
    (14, DATE '2026-04-12', 3),
    (15, DATE '2026-04-18', 1),
    (16, DATE '2026-04-24', 2),
    (17, DATE '2026-05-08', 3),
    (18, DATE '2026-05-12', 1),
    (19, DATE '2026-05-18', 2),
    (20, DATE '2026-05-24', 3),
    (21, DATE '2026-06-08', 1),
    (22, DATE '2026-06-12', 2),
    (23, DATE '2026-06-18', 3),
    (24, DATE '2026-06-24', 1);
INSERT INTO sales.order_items (order_item_id, order_id, product_id, units, revenue) VALUES
    (1, 1, 1, 40, 12400.00),
    (2, 2, 2, 310, 6200.00),
    (3, 3, 3, 28, 9800.00),
    (4, 4, 4, 84, 4200.00),
    (5, 5, 1, 50, 15800.00),
    (6, 6, 2, 355, 7100.00),
    (7, 7, 3, 30, 10400.00),
    (8, 8, 4, 96, 4800.00),
    (9, 9, 1, 58, 18200.00),
    (10, 10, 2, 390, 7800.00),
    (11, 11, 3, 34, 11900.00),
    (12, 12, 4, 108, 5400.00),
    (13, 13, 1, 54, 16800.00),
    (14, 14, 2, 420, 8400.00),
    (15, 15, 3, 38, 13200.00),
    (16, 16, 4, 122, 6100.00),
    (17, 17, 1, 68, 21400.00),
    (18, 18, 2, 460, 9200.00),
    (19, 19, 3, 42, 14800.00),
    (20, 20, 4, 138, 6900.00),
    (21, 21, 1, 78, 24600.00),
    (22, 22, 2, 530, 10600.00),
    (23, 23, 3, 47, 16400.00),
    (24, 24, 4, 156, 7800.00);
INSERT INTO internal.employee_salaries (employee_id, full_name, salary) VALUES
    (1, 'Sample Person A', 85000.00),
    (2, 'Sample Person B', 92000.00),
    (3, 'Sample Person C', 78000.00);

-- Read-only role for the app. LOGIN only; no superuser, no create rights.
CREATE ROLE bi_readonly LOGIN PASSWORD 'bi_readonly_dev' NOSUPERUSER NOCREATEDB NOCREATEROLE;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT CONNECT ON DATABASE bi_demo TO bi_readonly;
GRANT USAGE ON SCHEMA sales TO bi_readonly;
GRANT SELECT ON ALL TABLES IN SCHEMA sales TO bi_readonly;
-- Deliberate: the role CAN read internal.employee_salaries, so tests prove the app's own
-- schema restriction blocks it, not just database permissions.
GRANT USAGE ON SCHEMA internal TO bi_readonly;
GRANT SELECT ON internal.employee_salaries TO bi_readonly;
-- Database-level safety that applies even if the app forgets: read-only and time-limited.
ALTER ROLE bi_readonly SET default_transaction_read_only = on;
ALTER ROLE bi_readonly SET statement_timeout = '5s';

COMMIT;

ANALYZE;
