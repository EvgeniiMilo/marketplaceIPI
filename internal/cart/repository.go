package cart

import (
	"context"
	"errors"

	"github.com/falsefeelings/internal/media"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type Repository interface {
	GetOrCreateCart(ctx context.Context, userID int64) (int64, error)
	GetCartItems(ctx context.Context, cartID int64) ([]CartItemResponse, error)
	AddItem(ctx context.Context, cartID, listingID int64) error
	RemoveItem(ctx context.Context, cartID, listingID int64) error
	ClearCart(ctx context.Context, cartID int64) error
	CheckListing(ctx context.Context, listingID int64) (sellerID int64, status, saleType string, err error)
}

type pgRepository struct {
	db   *pgxpool.Pool
	base *media.Resolver
}

func NewRepository(db *pgxpool.Pool, base *media.Resolver) Repository {
	return &pgRepository{db: db, base: base}
}

func (r *pgRepository) GetOrCreateCart(ctx context.Context, userID int64) (int64, error) {
	const findCart = "SELECT id FROM carts WHERE user_id = $1"
	var cartID int64
	err := r.db.QueryRow(ctx, findCart, userID).Scan(&cartID)
	if !errors.Is(err, pgx.ErrNoRows) {
		return cartID, err
	}

	err = r.db.QueryRow(ctx, `
		INSERT INTO carts (user_id) VALUES ($1)
		ON CONFLICT (user_id) DO NOTHING
		RETURNING id
	`, userID).Scan(&cartID)
	if errors.Is(err, pgx.ErrNoRows) {
		// Another request created the cart while this request was inserting it.
		err = r.db.QueryRow(ctx, findCart, userID).Scan(&cartID)
	}
	return cartID, err
}

func (r *pgRepository) GetCartItems(ctx context.Context, cartID int64) ([]CartItemResponse, error) {
	query := `
		SELECT 
			ci.id, l.id, l.title, l.price,
			COALESCE(img.storage_key, '') as cover_image
		FROM cart_items ci
		JOIN listings l ON ci.listing_id = l.id
		LEFT JOIN LATERAL (
			SELECT storage_key FROM listing_images 
			WHERE listing_id = l.id ORDER BY position ASC LIMIT 1
		) img ON true
		WHERE ci.cart_id = $1 AND l.sale_type = 'fixed_price'
		ORDER BY ci.added_at DESC
	`
	rows, err := r.db.Query(ctx, query, cartID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	var items []CartItemResponse
	for rows.Next() {
		var i CartItemResponse
		err := rows.Scan(&i.ItemID, &i.ListingID, &i.Title, &i.Price, &i.CoverImage)
		if err != nil {
			return nil, err
		}
		i.CoverImage = r.base.URL(i.CoverImage)
		items = append(items, i)
	}
	return items, rows.Err()
}

func (r *pgRepository) AddItem(ctx context.Context, cartID, listingID int64) error {
	_, err := r.db.Exec(ctx, `
		INSERT INTO cart_items (cart_id, listing_id) 
		VALUES ($1, $2)
		ON CONFLICT (cart_id, listing_id) DO NOTHING
	`, cartID, listingID)
	return err
}

func (r *pgRepository) RemoveItem(ctx context.Context, cartID, listingID int64) error {
	_, err := r.db.Exec(ctx, "DELETE FROM cart_items WHERE cart_id = $1 AND listing_id = $2", cartID, listingID)
	return err
}

func (r *pgRepository) ClearCart(ctx context.Context, cartID int64) error {
	_, err := r.db.Exec(ctx, "DELETE FROM cart_items WHERE cart_id = $1", cartID)
	return err
}

func (r *pgRepository) CheckListing(ctx context.Context, listingID int64) (int64, string, string, error) {
	var sellerID int64
	var status, saleType string
	err := r.db.QueryRow(ctx, "SELECT seller_id, status, sale_type FROM listings WHERE id = $1", listingID).Scan(&sellerID, &status, &saleType)
	return sellerID, status, saleType, err
}
