-- Looks harmless, but blocks every write to orders until the index is built.
CREATE INDEX orders_customer_idx ON orders (customer_id);
