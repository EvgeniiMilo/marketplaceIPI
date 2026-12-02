package auction

import (
	"context"
	"errors"
	"log/slog"
	"time"

	"github.com/jackc/pgx/v5"
)

func RunClosingWorker(ctx context.Context, repo Repository, log *slog.Logger, invalidateCatalog func(context.Context)) {
	ticker := time.NewTicker(5 * time.Second)
	defer ticker.Stop()

	for ctx.Err() == nil {
		count, err := repo.CloseExpired(ctx)
		if count > 0 {
			invalidateCatalog(ctx)
		}
		if err != nil && ctx.Err() == nil {
			log.Error("close expired auctions", "err", err)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (r *pgRepository) CloseExpired(ctx context.Context) (int, error) {
	const batchSize = 50
	for count := 0; count < batchSize; count++ {
		closed, err := r.closeNext(ctx)
		if err != nil || !closed {
			return count, err
		}
	}
	return batchSize, nil
}

func (r *pgRepository) closeNext(ctx context.Context) (bool, error) {
	tx, err := r.db.Begin(ctx)
	if err != nil {
		return false, err
	}
	defer tx.Rollback(ctx)

	var id, listingID int64
	var winnerID *int64
	err = tx.QueryRow(ctx, `
		SELECT id, listing_id, leader_id
		FROM auctions
		WHERE status IN ('pending', 'active') AND end_at <= statement_timestamp()
		ORDER BY end_at, id
		LIMIT 1 FOR UPDATE SKIP LOCKED
	`).Scan(&id, &listingID, &winnerID)
	if errors.Is(err, pgx.ErrNoRows) {
		return false, nil
	}
	if err != nil {
		return false, err
	}

	var sellerID int64
	var listingStatus string
	if err := tx.QueryRow(ctx, `SELECT seller_id, status FROM listings WHERE id = $1 FOR UPDATE`, listingID).
		Scan(&sellerID, &listingStatus); err != nil {
		return false, err
	}

	status := "finished"
	switch {
	case listingStatus == "active" && winnerID != nil:
		if err := createWinningOrder(ctx, tx, id, listingID, sellerID, *winnerID); err != nil {
			return false, err
		}
		if _, err := tx.Exec(ctx, "UPDATE listings SET status = 'sold', updated_at = now() WHERE id = $1", listingID); err != nil {
			return false, err
		}
	case listingStatus == "active" || listingStatus == "on_moderation":
		winnerID = nil
		if _, err := tx.Exec(ctx, "UPDATE listings SET status = 'archived', updated_at = now() WHERE id = $1", listingID); err != nil {
			return false, err
		}
	default:
		status = "cancelled"
		winnerID = nil
	}

	if _, err := tx.Exec(ctx, `UPDATE auctions SET status = $1, winner_id = $2, updated_at = now() WHERE id = $3`, status, winnerID, id); err != nil {
		return false, err
	}
	return true, tx.Commit(ctx)
}

func createWinningOrder(ctx context.Context, tx pgx.Tx, auctionID, listingID, sellerID, winnerID int64) error {
	_, err := tx.Exec(ctx, `
		WITH new_order AS (
			INSERT INTO orders (buyer_id, seller_id, auction_id, total, status)
			SELECT $1, $2, id, current_price, 'created' FROM auctions WHERE id = $3
			ON CONFLICT (auction_id) WHERE auction_id IS NOT NULL DO NOTHING
			RETURNING id, total, status
		), new_item AS (
			INSERT INTO order_items (order_id, listing_id, price)
			SELECT id, $4, total FROM new_order
		)
		INSERT INTO order_events (order_id, to_status)
		SELECT id, status FROM new_order
	`, winnerID, sellerID, auctionID, listingID)
	return err
}
