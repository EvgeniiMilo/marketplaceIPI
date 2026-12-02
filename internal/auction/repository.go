package auction

import (
	"context"
	"errors"
	"time"

	"github.com/falsefeelings/internal/media"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type Repository interface {
	Create(ctx context.Context, sellerID, listingID, startPrice, increment int64, startAt, endAt time.Time) (int64, error)
	GetAll(ctx context.Context) ([]AuctionResponse, error)
	GetByID(ctx context.Context, id int64) (*AuctionDetailResponse, error)
	PlaceBid(ctx context.Context, auctionID, bidderID, amount int64, idempotencyKey string) error
	CloseExpired(ctx context.Context) (int, error)
}

type pgRepository struct {
	db   *pgxpool.Pool
	base *media.Resolver
}

func NewRepository(db *pgxpool.Pool, base *media.Resolver) Repository {
	return &pgRepository{db: db, base: base}
}

func (r *pgRepository) Create(ctx context.Context, sellerID, listingID, startPrice, increment int64, startAt, endAt time.Time) (int64, error) {
	tx, err := r.db.Begin(ctx)
	if err != nil {
		return 0, err
	}
	defer tx.Rollback(ctx)

	var realSellerID int64
	var status string
	err = tx.QueryRow(ctx, "SELECT seller_id, status FROM listings WHERE id = $1 FOR UPDATE", listingID).Scan(&realSellerID, &status)
	if errors.Is(err, pgx.ErrNoRows) {
		return 0, errListingNotFound
	}
	if err != nil {
		return 0, err
	}
	if realSellerID != sellerID {
		return 0, errNotOwner
	}
	if status != "active" && status != "on_moderation" {
		return 0, errListingUnavailable
	}

	var startInFuture bool
	if err := tx.QueryRow(ctx, "SELECT $1::timestamptz > clock_timestamp()", startAt).Scan(&startInFuture); err != nil {
		return 0, err
	}
	if !startInFuture {
		return 0, errStartInPast
	}

	var id int64
	err = tx.QueryRow(ctx, `
		INSERT INTO auctions (listing_id, start_price, current_price, minimum_bid_increment, start_at, end_at)
		VALUES ($1, $2::bigint::numeric / 100, $2::bigint::numeric / 100, $3::bigint::numeric / 100, $4, $5)
		ON CONFLICT (listing_id) DO NOTHING
		RETURNING id
	`, listingID, startPrice, increment, startAt, endAt).Scan(&id)
	if errors.Is(err, pgx.ErrNoRows) {
		return 0, errAlreadyExists
	}
	if err != nil {
		return 0, err
	}

	if _, err := tx.Exec(ctx, "UPDATE listings SET sale_type = 'auction', updated_at = now() WHERE id = $1", listingID); err != nil {
		return 0, err
	}

	if err := tx.Commit(ctx); err != nil {
		return 0, err
	}
	return id, nil
}

const auctionSelect = `
	SELECT a.id, a.listing_id, a.start_price, a.current_price, a.minimum_bid_increment,
	       CASE WHEN a.bids_count = 0 THEN a.start_price ELSE a.current_price + a.minimum_bid_increment END,
	       a.leader_id, a.bids_count, a.start_at, a.end_at,
	       CASE
	           WHEN a.status IN ('pending', 'active') AND a.start_at > statement_timestamp() THEN 'pending'
	           WHEN a.status IN ('pending', 'active') THEN 'active'
	           ELSE a.status
	       END,
	       a.winner_id, l.title, COALESCE(img.storage_key, ''), l.seller_id
	FROM auctions a
	JOIN listings l ON a.listing_id = l.id
	LEFT JOIN LATERAL (
		SELECT storage_key FROM listing_images WHERE listing_id = l.id ORDER BY position ASC LIMIT 1
	) img ON true
`

func (r *pgRepository) scanAuction(row pgx.Row, a *AuctionResponse) error {
	if err := row.Scan(
		&a.ID, &a.ListingID, &a.StartPrice, &a.CurrentPrice, &a.MinimumBidIncrement, &a.MinimumBid,
		&a.LeaderID, &a.BidsCount, &a.StartAt, &a.EndAt, &a.Status, &a.WinnerID,
		&a.Title, &a.CoverImage, &a.SellerID,
	); err != nil {
		return err
	}
	a.CoverImage = r.base.URL(a.CoverImage)
	return nil
}

func (r *pgRepository) GetAll(ctx context.Context) ([]AuctionResponse, error) {
	rows, err := r.db.Query(ctx, auctionSelect+`
		WHERE l.status = 'active' AND a.status IN ('active', 'pending') AND a.end_at > statement_timestamp()
		ORDER BY a.end_at, a.id
	`)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var result []AuctionResponse
	for rows.Next() {
		var a AuctionResponse
		if err := r.scanAuction(rows, &a); err != nil {
			return nil, err
		}
		result = append(result, a)
	}
	return result, rows.Err()
}

func (r *pgRepository) GetByID(ctx context.Context, id int64) (*AuctionDetailResponse, error) {
	// The auction state and its bid history must come from the same snapshot.
	tx, err := r.db.BeginTx(ctx, pgx.TxOptions{IsoLevel: pgx.RepeatableRead, AccessMode: pgx.ReadOnly})
	if err != nil {
		return nil, err
	}
	defer tx.Rollback(ctx)

	var a AuctionDetailResponse
	row := tx.QueryRow(ctx, auctionSelect+`
		WHERE a.id = $1 AND (l.status = 'active' OR
		      (a.status IN ('finished', 'cancelled') AND (l.published_at IS NOT NULL OR l.status = 'sold')))
	`, id)
	if err := r.scanAuction(row, &a.AuctionResponse); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return nil, errAuctionNotFound
		}
		return nil, err
	}

	rows, err := tx.Query(ctx, `
		SELECT id, auction_id, bidder_id, amount, created_at
		FROM bids WHERE auction_id = $1 ORDER BY amount DESC, id DESC
	`, id)
	if err != nil {
		return nil, err
	}
	a.Bids, err = pgx.CollectRows(rows, pgx.RowToStructByPos[Bid])
	if err != nil {
		return nil, err
	}
	if err := tx.Commit(ctx); err != nil {
		return nil, err
	}
	return &a, nil
}

func (r *pgRepository) PlaceBid(ctx context.Context, auctionID, bidderID, amount int64, idempotencyKey string) error {
	tx, err := r.db.Begin(ctx)
	if err != nil {
		return err
	}
	defer tx.Rollback(ctx)

	var minimumBid, sellerID int64
	var leaderID *int64
	var status, listingStatus string
	var startAt, endAt time.Time
	err = tx.QueryRow(ctx, `
		SELECT (100 * CASE WHEN a.bids_count = 0 THEN a.start_price
		                   ELSE a.current_price + a.minimum_bid_increment END)::bigint,
		       a.leader_id, a.status, a.start_at, a.end_at, l.seller_id, l.status
		FROM auctions a
		JOIN listings l ON a.listing_id = l.id
		WHERE a.id = $1
		FOR UPDATE OF a
	`, auctionID).Scan(&minimumBid, &leaderID, &status, &startAt, &endAt, &sellerID, &listingStatus)
	if errors.Is(err, pgx.ErrNoRows) {
		return errAuctionNotFound
	}
	if err != nil {
		return err
	}

	var previousAmount int64
	err = tx.QueryRow(ctx, `
		SELECT (amount * 100)::bigint FROM bids WHERE auction_id = $1 AND bidder_id = $2 AND idempotency_key = $3
	`, auctionID, bidderID, idempotencyKey).Scan(&previousAmount)
	switch {
	case err == nil && previousAmount == amount:
		return nil
	case err == nil:
		return errIdempotencyConflict
	case !errors.Is(err, pgx.ErrNoRows):
		return err
	}

	if sellerID == bidderID {
		return errOwnAuction
	}
	if status != "pending" && status != "active" {
		if status == "finished" {
			return errEnded
		}
		return errNotActive
	}

	// The transaction may have waited for another bid. Check the database clock after acquiring the lock.
	var now time.Time
	if err := tx.QueryRow(ctx, "SELECT clock_timestamp()").Scan(&now); err != nil {
		return err
	}
	if !now.Before(endAt) {
		return errEnded
	}
	if listingStatus != "active" {
		return errNotActive
	}
	if now.Before(startAt) {
		return errNotStarted
	}
	if leaderID != nil && *leaderID == bidderID {
		return errAlreadyLeading
	}
	if amount < minimumBid {
		return errBidTooLow
	}

	if _, err := tx.Exec(ctx, `
		INSERT INTO bids (auction_id, bidder_id, amount, idempotency_key, created_at)
		VALUES ($1, $2, $3::bigint::numeric / 100, $4, $5)
	`, auctionID, bidderID, amount, idempotencyKey, now); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `
		UPDATE auctions SET current_price = $1::bigint::numeric / 100, leader_id = $2,
		                    bids_count = bids_count + 1, status = 'active', updated_at = $3
		WHERE id = $4
	`, amount, bidderID, now, auctionID); err != nil {
		return err
	}
	return tx.Commit(ctx)
}
