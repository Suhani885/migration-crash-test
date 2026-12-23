CREATE TABLE orders (
  id          bigserial PRIMARY KEY,
  customer_id integer NOT NULL,
  status      varchar(20) NOT NULL,
  total       numeric(10, 2) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now()
);
