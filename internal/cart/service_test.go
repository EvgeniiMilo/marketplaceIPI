package cart_test

import (
	"context"
	"errors"
	"testing"

	"github.com/falsefeelings/internal/cart"
	"github.com/stretchr/testify/require"
)

type mockCartRepo struct {
	cartID        int64
	sellerID      int64
	listingStatus string
	saleType      string
	checkErr      error
	items         []cart.CartItemResponse
	added         bool
}

func (m *mockCartRepo) GetOrCreateCart(ctx context.Context, userID int64) (int64, error) {
	if m.cartID == 0 {
		return 1, nil
	}
	return m.cartID, nil
}

func (m *mockCartRepo) GetCartItems(ctx context.Context, cartID int64) ([]cart.CartItemResponse, error) {
	return m.items, nil
}

func (m *mockCartRepo) AddItem(ctx context.Context, cartID, listingID int64) error {
	m.added = true
	return nil
}

func (m *mockCartRepo) RemoveItem(ctx context.Context, cartID, listingID int64) error {
	return nil
}

func (m *mockCartRepo) ClearCart(ctx context.Context, cartID int64) error {
	m.items = nil
	return nil
}

func (m *mockCartRepo) CheckListing(ctx context.Context, listingID int64) (int64, string, string, error) {
	saleType := m.saleType
	if saleType == "" {
		saleType = "direct"
	}
	return m.sellerID, m.listingStatus, saleType, m.checkErr
}

func TestCartService_BusinessRules(t *testing.T) {
	ctx := context.Background()

	t.Run("calculates cart total accurately", func(t *testing.T) {
		repo := &mockCartRepo{
			items: []cart.CartItemResponse{
				{ListingID: 1, Price: 1500.0},
				{ListingID: 2, Price: 2500.5},
			},
		}
		svc := cart.NewService(repo)
		res, err := svc.GetCart(ctx, 10)
		require.NoError(t, err)
		require.InDelta(t, 4000.5, res.Total, 0.001)
		require.Len(t, res.Items, 2)
	})

	t.Run("rejects adding non-active or auction listing", func(t *testing.T) {
		repo := &mockCartRepo{sellerID: 1, listingStatus: "sold", saleType: "direct"}
		svc := cart.NewService(repo)
		err := svc.AddItem(ctx, 2, 100)
		require.Error(t, err)
	})

	t.Run("rejects seller adding their own listing", func(t *testing.T) {
		repo := &mockCartRepo{sellerID: 5, listingStatus: "active", saleType: "direct"}
		svc := cart.NewService(repo)
		err := svc.AddItem(ctx, 5, 100)
		require.Error(t, err)
	})

	t.Run("rejects missing listing", func(t *testing.T) {
		repo := &mockCartRepo{checkErr: errors.New("sql: no rows")}
		svc := cart.NewService(repo)
		err := svc.AddItem(ctx, 2, 999)
		require.Error(t, err)
	})

	t.Run("adds valid active listing from another seller", func(t *testing.T) {
		repo := &mockCartRepo{sellerID: 1, listingStatus: "active", saleType: "direct"}
		svc := cart.NewService(repo)
		err := svc.AddItem(ctx, 2, 100)
		require.NoError(t, err)
		require.True(t, repo.added)
	})
}
