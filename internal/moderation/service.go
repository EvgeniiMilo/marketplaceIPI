package moderation

import (
	"context"
	"errors"
)

type Service interface {
	GetPending(ctx context.Context) ([]PendingListingResponse, error)
	Approve(ctx context.Context, listingID, moderatorID int64) error
	Reject(ctx context.Context, listingID, moderatorID int64, req RejectRequest) error
}

type service struct {
	repo              Repository
	invalidateCatalog func(context.Context)
}

func NewService(repo Repository, invalidateCatalog func(context.Context)) Service {
	return &service{repo: repo, invalidateCatalog: invalidateCatalog}
}

func (s *service) GetPending(ctx context.Context) ([]PendingListingResponse, error) {
	return s.repo.GetPending(ctx)
}

func (s *service) Approve(ctx context.Context, listingID, moderatorID int64) error {
	if err := s.repo.Approve(ctx, listingID, moderatorID); err != nil {
		return err
	}
	s.invalidateCatalog(ctx)
	return nil
}

func (s *service) Reject(ctx context.Context, listingID, moderatorID int64, req RejectRequest) error {
	if req.Comment == "" {
		return errors.New("comment is required for rejection")
	}
	if err := s.repo.Reject(ctx, listingID, moderatorID, req.Comment); err != nil {
		return err
	}
	s.invalidateCatalog(ctx)
	return nil
}
