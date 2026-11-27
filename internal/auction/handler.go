package auction

import (
	"encoding/json"
	"errors"
	"net/http"
	"strconv"

	"github.com/falsefeelings/internal/auth"
	"github.com/go-chi/chi/v5"
)

type Handler struct {
	svc Service
}

func NewHandler(svc Service) *Handler {
	return &Handler{svc: svc}
}

func (h *Handler) Create(w http.ResponseWriter, r *http.Request) {
	user, ok := auth.UserFromContext(r.Context())
	if !ok {
		writeError(w, http.StatusUnauthorized, "unauthorized")
		return
	}

	var req CreateAuctionRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid json")
		return
	}
	id, err := h.svc.Create(r.Context(), user.ID, req)
	if err != nil {
		writeAuctionError(w, err)
		return
	}
	writeJSON(w, http.StatusCreated, map[string]int64{"id": id})
}

func (h *Handler) GetAll(w http.ResponseWriter, r *http.Request) {
	auctions, err := h.svc.GetAll(r.Context())
	if err != nil {
		writeError(w, http.StatusInternalServerError, "failed to load auctions")
		return
	}
	if auctions == nil {
		auctions = []AuctionResponse{}
	}
	writeJSON(w, http.StatusOK, auctions)
}

func (h *Handler) GetByID(w http.ResponseWriter, r *http.Request) {
	id, _ := strconv.ParseInt(chi.URLParam(r, "id"), 10, 64)
	auction, err := h.svc.GetByID(r.Context(), id)
	if err != nil {
		writeAuctionError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, auction)
}

func (h *Handler) PlaceBid(w http.ResponseWriter, r *http.Request) {
	user, ok := auth.UserFromContext(r.Context())
	if !ok {
		writeError(w, http.StatusUnauthorized, "unauthorized")
		return
	}

	id, _ := strconv.ParseInt(chi.URLParam(r, "id"), 10, 64)

	var req PlaceBidRequest
	if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
		writeError(w, http.StatusBadRequest, "invalid json")
		return
	}

	if err := h.svc.PlaceBid(r.Context(), id, user.ID, req); err != nil {
		writeAuctionError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]string{"status": "bid placed"})
}

func writeAuctionError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, errAuctionNotFound), errors.Is(err, errListingNotFound):
		writeError(w, http.StatusNotFound, err.Error())
	case errors.Is(err, errOwnAuction), errors.Is(err, errNotOwner):
		writeError(w, http.StatusForbidden, err.Error())
	case errors.Is(err, errListingUnavailable), errors.Is(err, errAlreadyExists), errors.Is(err, errAlreadyLeading),
		errors.Is(err, errNotStarted), errors.Is(err, errEnded), errors.Is(err, errNotActive),
		errors.Is(err, errBidTooLow), errors.Is(err, errIdempotencyConflict):
		writeError(w, http.StatusConflict, err.Error())
	case errors.Is(err, errInvalidListingID), errors.Is(err, errInvalidStartPrice), errors.Is(err, errInvalidIncrement),
		errors.Is(err, errInvalidSchedule), errors.Is(err, errStartInPast), errors.Is(err, errInvalidAmount), errors.Is(err, errInvalidIdempotencyKey):
		writeError(w, http.StatusBadRequest, err.Error())
	default:
		writeError(w, http.StatusInternalServerError, "auction operation failed")
	}
}

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(v)
}

func writeError(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}
