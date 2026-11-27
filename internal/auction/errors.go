package auction

import "errors"

var (
	errInvalidListingID      = errors.New("invalid listing id")
	errInvalidStartPrice     = errors.New("invalid auction start price")
	errInvalidIncrement      = errors.New("invalid auction bid increment")
	errInvalidSchedule       = errors.New("auction end must be after start")
	errStartInPast           = errors.New("start_at must be in the future")
	errListingNotFound       = errors.New("listing not found")
	errNotOwner              = errors.New("not your listing")
	errListingUnavailable    = errors.New("listing is not available for auction")
	errAlreadyExists         = errors.New("listing already has an auction")
	errAuctionNotFound       = errors.New("auction not found")
	errInvalidAmount         = errors.New("invalid bid amount")
	errInvalidIdempotencyKey = errors.New("invalid bid idempotency key")
	errOwnAuction            = errors.New("cannot bid on your own auction")
	errAlreadyLeading        = errors.New("you already lead this auction")
	errNotStarted            = errors.New("auction has not started")
	errEnded                 = errors.New("auction has ended")
	errNotActive             = errors.New("auction is not active")
	errBidTooLow             = errors.New("bid too low")
	errIdempotencyConflict   = errors.New("idempotency key was used for a different bid")
)
