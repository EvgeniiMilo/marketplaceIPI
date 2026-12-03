package order_test

import (
	"context"
	"errors"
	"testing"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"

	"github.com/falsefeelings/internal/order"
)

type mockOrderRepo struct {
	orderIDs []int64
	err      error
}

func (m *mockOrderRepo) Checkout(ctx context.Context, buyerID int64) ([]int64, error) {
	return m.orderIDs, m.err
}
func (m *mockOrderRepo) GetOrdersByBuyer(ctx context.Context, buyerID int64) ([]order.OrderResponse, error) {
	return []order.OrderResponse{{ID: 101, Total: 250, Status: "PAYMENT_RESERVED"}}, nil
}
func (m *mockOrderRepo) GetOrderByID(ctx context.Context, orderID, userID int64) (*order.OrderResponse, error) {
	return &order.OrderResponse{ID: orderID, Total: 250, Status: "PAYMENT_RESERVED"}, nil
}

func TestOrderService_Checkout(t *testing.T) {
	ctx := context.Background()
	noop := func(context.Context) {}

	t.Run("successful checkout returns created order IDs", func(t *testing.T) {
		svc := order.NewService(&mockOrderRepo{orderIDs: []int64{101, 102}}, noop)
		res, err := svc.Checkout(ctx, 5)
		require.NoError(t, err)
		assert.Equal(t, []int64{101, 102}, res.OrderIDs)
		assert.Equal(t, "success", res.Message)
	})

	t.Run("propagates error on empty cart or insufficient balance", func(t *testing.T) {
		svc := order.NewService(&mockOrderRepo{err: errors.New("insufficient balance")}, noop)
		res, err := svc.Checkout(ctx, 5)
		require.ErrorContains(t, err, "insufficient balance")
		assert.Nil(t, res)
	})
}
