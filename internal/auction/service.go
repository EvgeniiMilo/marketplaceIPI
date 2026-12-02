package auction

import (
	"context"
	"math"
	"strings"
	"time"
)

type Service interface {
	Create(ctx context.Context, sellerID int64, req CreateAuctionRequest) (int64, error)
	GetAll(ctx context.Context) ([]AuctionResponse, error)
	GetByID(ctx context.Context, id int64) (*AuctionDetailResponse, error)
	PlaceBid(ctx context.Context, auctionID, bidderID int64, req PlaceBidRequest) error
}

type service struct {
	repo              Repository
	invalidateCatalog func(context.Context)
}

func NewService(repo Repository, invalidateCatalog func(context.Context)) Service {
	return &service{repo: repo, invalidateCatalog: invalidateCatalog}
}

func (s *service) Create(ctx context.Context, sellerID int64, req CreateAuctionRequest) (int64, error) {
	if req.ListingID <= 0 {
		return 0, errInvalidListingID
	}
	startPrice, ok := cents(req.StartPrice)
	if !ok {
		return 0, errInvalidStartPrice
	}
	increment, ok := cents(req.MinimumBidIncrement)
	if !ok {
		return 0, errInvalidIncrement
	}
	startAt := req.StartAt.Truncate(time.Microsecond)
	endAt := req.EndAt.Truncate(time.Microsecond)
	if startAt.IsZero() || !endAt.After(startAt) {
		return 0, errInvalidSchedule
	}
	id, err := s.repo.Create(ctx, sellerID, req.ListingID, startPrice, increment, startAt, endAt)
	if err == nil {
		s.invalidateCatalog(ctx)
	}
	return id, err
}

func (s *service) GetAll(ctx context.Context) ([]AuctionResponse, error) {
	return s.repo.GetAll(ctx)
}

func (s *service) GetByID(ctx context.Context, id int64) (*AuctionDetailResponse, error) {
	if id <= 0 {
		return nil, errAuctionNotFound
	}
	return s.repo.GetByID(ctx, id)
}

func (s *service) PlaceBid(ctx context.Context, auctionID, bidderID int64, req PlaceBidRequest) error {
	if auctionID <= 0 {
		return errAuctionNotFound
	}
	amount, ok := cents(req.Amount)
	if !ok {
		return errInvalidAmount
	}
	if strings.TrimSpace(req.IdempotencyKey) == "" || len(req.IdempotencyKey) > 128 || strings.ContainsRune(req.IdempotencyKey, '\x00') {
		return errInvalidIdempotencyKey
	}
	return s.repo.PlaceBid(ctx, auctionID, bidderID, amount, req.IdempotencyKey)
}

// PostgreSQL stores amounts as NUMERIC(14,2). Work in whole kopecks when comparing bids.
func cents(amount float64) (int64, bool) {
	rounded := math.Round(amount * 100)
	if !(amount > 0 && amount <= 999999999999.99) || rounded/100 != amount {
		return 0, false
	}
	return int64(rounded), true
}
