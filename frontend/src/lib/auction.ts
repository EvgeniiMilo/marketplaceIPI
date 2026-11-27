import type { Auction } from '../api/types';

export function auctionPhase(auction: Auction, now: number) {
  if (auction.status === 'finished' || auction.status === 'cancelled') return auction.status;
  if (now >= new Date(auction.end_at).getTime()) return 'closing';
  if (now < new Date(auction.start_at).getTime()) return 'pending';
  return 'active';
}

export const auctionPhaseLabels = {
  pending: 'Ожидает начала',
  active: 'Идут торги',
  closing: 'Подводим итоги',
  finished: 'Торги завершены',
  cancelled: 'Торги отменены',
};
