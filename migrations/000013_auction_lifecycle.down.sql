BEGIN;

DROP INDEX idx_orders_auction;

DROP INDEX idx_auctions_end;
CREATE INDEX idx_auctions_end ON auctions (end_at) WHERE status = 'active';

DROP INDEX idx_bids_auction_amount;
ALTER TABLE bids DROP CONSTRAINT bids_auction_bidder_key;

-- Keep every bid when restoring the original global key constraint.
WITH repeated_keys AS (
    SELECT id, row_number() OVER (PARTITION BY idempotency_key ORDER BY id) AS position
    FROM bids
    WHERE idempotency_key IS NOT NULL
)
UPDATE bids SET idempotency_key = NULL
FROM repeated_keys WHERE bids.id = repeated_keys.id AND repeated_keys.position > 1;

ALTER TABLE bids ADD CONSTRAINT bids_idempotency_key_key UNIQUE (idempotency_key);

COMMIT;
