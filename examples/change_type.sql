-- Rewrites the whole table and blocks every read and write while it does.
ALTER TABLE orders ALTER COLUMN customer_id TYPE bigint;
