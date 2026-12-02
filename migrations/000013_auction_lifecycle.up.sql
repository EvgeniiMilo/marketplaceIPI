BEGIN;

ALTER TABLE bids DROP CONSTRAINT bids_idempotency_key_key;
ALTER TABLE bids ADD CONSTRAINT bids_auction_bidder_key UNIQUE (auction_id, bidder_id, idempotency_key);
CREATE UNIQUE INDEX idx_bids_auction_amount ON bids (auction_id, amount);

DROP INDEX idx_auctions_end;
CREATE INDEX idx_auctions_end ON auctions (end_at, id) WHERE status IN ('pending', 'active');

CREATE UNIQUE INDEX idx_orders_auction ON orders (auction_id) WHERE auction_id IS NOT NULL;

COMMIT;
