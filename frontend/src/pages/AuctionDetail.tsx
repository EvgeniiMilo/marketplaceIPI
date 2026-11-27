import { useRef, useState } from 'react';
import { Link, useParams } from 'react-router-dom';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, Clock3, Gavel, RefreshCw, Trophy, UserRound } from 'lucide-react';
import { auctionsApi } from '../api/endpoints';
import { ApiError, getErrorMessage } from '../api/client';
import { useAuth } from '../context/auth';
import { useToast } from '../context/toast';
import { SmartImage } from '../components/SmartImage';
import { Badge, Button, EmptyState, Field, Input, Skeleton } from '../components/ui';
import { useNow } from '../hooks/useNow';
import { auctionPhase, auctionPhaseLabels } from '../lib/auction';
import { formatCountdown, formatDate, formatMoney } from '../lib/format';
import { cn } from '../lib/cn';

export default function AuctionDetail() {
  const { id } = useParams();
  const now = useNow();
  const queryClient = useQueryClient();
  const { user, isAuthenticated, isModerator } = useAuth();
  const toast = useToast();
  const [draft, setDraft] = useState<{ auctionId: string; amount: string }>();
  const attempt = useRef<{ auctionId: number; amount: number; key: string }>(null);

  const auction = useQuery({
    queryKey: ['auction', id],
    queryFn: () => auctionsApi.get(id!),
    enabled: Boolean(id),
    refetchInterval: ({ state }) => (
      state.data?.status === 'finished' || state.data?.status === 'cancelled' ? false : 5_000
    ),
  });

  const minimumBid = auction.data?.minimum_bid ?? 0;
  const amount = draft && draft.auctionId === id ? draft.amount : String(minimumBid);
  const setAmount = (value: string) => {
    if (id) setDraft({ auctionId: id, amount: value });
  };

  const placeBid = useMutation({
    mutationFn: async () => {
      const value = Number(amount);
      if (!Number.isFinite(value) || value <= 0 || value !== Number(value.toFixed(2))) {
        throw new Error('Введите положительную сумму с точностью до копейки');
      }
      if (value < minimumBid) {
        throw new Error(`Минимальная ставка — ${formatMoney(minimumBid, true)}`);
      }
      const auctionId = Number(id);
      if (attempt.current?.auctionId !== auctionId || attempt.current.amount !== value) {
        const key = crypto.randomUUID?.() ?? `${Date.now()}-${Math.random().toString(16).slice(2)}`;
        attempt.current = { auctionId, amount: value, key };
      }
      await auctionsApi.placeBid(auctionId, value, attempt.current.key);
    },
    onSuccess: async () => {
      attempt.current = null;
      setDraft(undefined);
      toast.success('Ставка принята');
      await queryClient.invalidateQueries({ queryKey: ['auction', id] });
      await queryClient.invalidateQueries({ queryKey: ['auctions'] });
    },
    onError: async (error) => {
      toast.error(getErrorMessage(error, 'Не удалось сделать ставку'));
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) {
        attempt.current = null;
        if (error.status === 409) {
          await queryClient.invalidateQueries({ queryKey: ['auction', id] });
        }
      }
    },
  });

  if (auction.isLoading) {
    return (
      <div className="container-luxe grid gap-10 py-12 lg:grid-cols-[1fr_0.9fr]">
        <Skeleton className="aspect-[4/3] w-full" />
        <div className="space-y-4">
          <Skeleton className="h-3 w-28" />
          <Skeleton className="h-10 w-full" />
          <Skeleton className="h-16 w-48" />
          <Skeleton className="h-12 w-full" />
        </div>
      </div>
    );
  }

  if (!auction.data) {
    const missing = auction.error instanceof ApiError && auction.error.status === 404;
    return (
      <div className="container-luxe py-20">
        <EmptyState
          icon={RefreshCw}
          title={missing ? 'Аукцион не найден' : 'Не удалось загрузить аукцион'}
          description={missing ? 'Проверьте ссылку или выберите другой лот.' : 'Проверьте соединение и повторите попытку.'}
          action={missing ? (
            <Link to="/auctions" className="btn-ghost">
              Все аукционы
            </Link>
          ) : (
            <Button variant="ghost" onClick={() => auction.refetch()} loading={auction.isFetching}>
              Повторить
            </Button>
          )}
        />
      </div>
    );
  }

  const item = auction.data;
  const phase = auctionPhase(item, now);
  const isOpen = phase === 'active';
  const countdownTo = phase === 'pending' ? item.start_at : item.end_at;
  const remaining = new Date(countdownTo).getTime() - now;
  const isLeader = Boolean(user && item.leader_id === user.id);
  const isOwner = Boolean(user && item.seller_id === user.id);
  const isWinner = Boolean(user && item.winner_id === user.id);
  const wasOutbid = isOpen && !isLeader && Boolean(user && item.bids.some((bid) => bid.bidder_id === user.id));
  const showTimer = phase === 'pending' || isOpen;

  return (
    <div className="container-luxe py-8 md:py-12">
      <div className="mb-6 flex items-center gap-2 text-[10px] uppercase tracking-[0.16em] text-muted">
        <Link to="/auctions" className="transition hover:text-accent">
          Аукционы
        </Link>
        <span>/</span>
        <span className="text-cream">Лот #{item.id}</span>
      </div>

      <button
        type="button"
        onClick={() => window.history.back()}
        className="mb-8 flex items-center gap-2 text-xs text-muted transition hover:text-accent"
      >
        <ArrowLeft size={14} />
        Назад
      </button>

      <div className="grid gap-10 lg:grid-cols-[1fr_0.85fr] lg:gap-14">
        <div className="space-y-5">
          <SmartImage
            src={item.cover_image}
            alt={item.title}
            className="aspect-[4/3] w-full rounded-xl border border-night-600"
            eager
          />
          <div className="flex flex-wrap items-center gap-2">
            <Badge tone={isOpen || phase === 'pending' ? 'muted' : 'danger'}>
              <Gavel size={11} />
              {auctionPhaseLabels[phase]}
            </Badge>
            <Badge tone="muted">{item.bids_count} ставок</Badge>
            {(isOpen && isLeader) || isWinner ? (
              <Badge tone="success">
                <Trophy size={11} />
                {isWinner ? 'Вы победили' : 'Вы лидируете'}
              </Badge>
            ) : wasOutbid ? <Badge tone="danger">Вас перебили</Badge> : null}
          </div>
          <h1 className="font-display text-4xl leading-[1.02] text-cream sm:text-5xl">{item.title}</h1>
          <p className="text-sm leading-relaxed text-muted">
            Лот выставлен продавцом #{item.seller_id}. Ставка принимается до окончания таймера. Побеждает
            предложение с максимальной суммой.
          </p>
          <Link to={`/listing/${item.listing_id}`} className="btn-ghost">
            Посмотреть карточку вещи
          </Link>
        </div>

        <div className="space-y-6 lg:sticky lg:top-28 lg:self-start">
          <div className="border border-night-600 bg-night-900/60 rounded-xl p-6">
            <div className="flex items-center justify-between gap-4">
              <div>
                <p className="label">{item.bids_count > 0 ? 'Текущая ставка' : 'Стартовая цена'}</p>
                <p className="mt-2 font-display text-5xl text-cream">{formatMoney(item.current_price, true)}</p>
              </div>
              <div className="text-right">
                {showTimer ? <p className="label">{phase === 'pending' ? 'До начала' : 'До окончания'}</p> : null}
                <p className={cn('mt-2 flex items-center gap-2 font-display text-2xl', showTimer ? 'text-cream' : 'text-muted')}>
                  <Clock3 size={18} />
                  {showTimer ? formatCountdown(remaining) : auctionPhaseLabels[phase]}
                </p>
              </div>
            </div>
            <div className="mt-5 grid grid-cols-2 gap-4 border-t border-night-600 pt-4 text-xs">
              <div>
                <p className="text-muted">Стартовая цена</p>
                <p className="mt-1 text-cream">{formatMoney(item.start_price, true)}</p>
              </div>
              <div>
                <p className="text-muted">Шаг ставки</p>
                <p className="mt-1 text-cream">{formatMoney(item.minimum_bid_increment, true)}</p>
              </div>
              <div>
                <p className="text-muted">Начало</p>
                <p className="mt-1 text-cream">{formatDate(item.start_at)}</p>
              </div>
              <div>
                <p className="text-muted">Окончание</p>
                <p className="mt-1 text-cream">{formatDate(item.end_at)}</p>
              </div>
            </div>
          </div>

          <div className="border border-night-600 bg-night-900/60 rounded-xl p-6">
            <p className="font-display text-2xl text-cream">{isOpen ? 'Сделать ставку' : auctionPhaseLabels[phase]}</p>
            {isOpen ? (
              <p className="mt-1 text-xs text-muted">Минимальная ставка — {formatMoney(minimumBid, true)}</p>
            ) : null}

            {!isOpen ? (
              phase === 'finished' && isWinner ? (
                <Link to="/orders" className="btn-primary mt-4 w-full">Перейти к заказам</Link>
              ) : phase === 'finished' ? (
                <p className="mt-2 text-sm text-muted">
                  {item.winner_id ? `Победитель — участник #${item.winner_id}` : 'Лот завершён без ставок.'}
                </p>
              ) : null
            ) : !isAuthenticated ? (
              <Link to="/login" state={{ from: `/auctions/${item.id}` }} className="btn-primary mt-4 w-full">
                Войти, чтобы участвовать
              </Link>
            ) : isModerator ? (
              <p className="mt-4 rounded-lg border border-night-600 bg-night-850 px-4 py-3 text-xs text-muted">
                Модератор не участвует в торгах. Ставки и покупки доступны только покупателям и магазинам.
              </p>
            ) : isOwner ? (
              <p className="mt-4 rounded-lg border border-night-600 bg-night-850 px-4 py-3 text-xs text-muted">
                Нельзя делать ставки на собственный лот.
              </p>
            ) : isLeader ? (
              <p className="mt-4 text-xs text-muted">Ваша ставка сейчас самая высокая.</p>
            ) : (
              <form
                className="mt-4 space-y-3"
                onSubmit={(event) => {
                  event.preventDefault();
                  placeBid.mutate();
                }}
              >
                <Field label="Ваша ставка, ₽" htmlFor="bid-amount">
                  <Input
                    id="bid-amount"
                    type="number"
                    min={minimumBid}
                    step="0.01"
                    value={amount}
                    onChange={(event) => setAmount(event.target.value)}
                    disabled={placeBid.isPending}
                  />
                </Field>
                <Button
                  type="submit"
                  className="w-full"
                  icon={Gavel}
                  loading={placeBid.isPending}
                >
                  Поставить
                </Button>
                <div className="flex gap-2">
                  {[0, 1, 2].map((step) => {
                    const value = minimumBid + item.minimum_bid_increment * step;
                    return (
                      <button
                        key={step}
                        type="button"
                        onClick={() => setAmount(value.toFixed(2))}
                        disabled={placeBid.isPending}
                        className="flex-1 rounded-lg border border-night-600 py-2 text-[10px] uppercase tracking-[0.12em] text-muted transition hover:border-night-500 hover:text-night-500 disabled:opacity-40"
                      >
                        {formatMoney(value, true)}
                      </button>
                    );
                  })}
                </div>
              </form>
            )}
          </div>

          <div className="space-y-3">
            <p className="label">История ставок</p>
            {item.bids.length === 0 ? (
              <p className="rounded-xl border border-dashed border-night-600 px-4 py-6 text-center text-xs text-muted">
                {isOpen ? 'Пока нет ставок. Станьте первым.' : 'Ставок нет.'}
              </p>
            ) : (
              <div className="divide-y divide-night-700 overflow-hidden rounded-xl border border-night-600">
                {item.bids.map((bid, index) => (
                  <div key={bid.id} className="flex items-center justify-between gap-4 px-4 py-3">
                    <div className="flex items-center gap-3">
                      <UserRound size={15} className="text-muted" />
                      <div>
                        <p className="text-xs text-cream">
                          {user && bid.bidder_id === user.id ? 'Вы' : `Участник #${bid.bidder_id}`}
                        </p>
                        <p className="text-[10px] text-muted">{formatDate(bid.created_at)}</p>
                      </div>
                    </div>
                    <div className="text-right">
                      <p className="text-sm text-cream">{formatMoney(bid.amount, true)}</p>
                      {index === 0 && (isOpen || item.winner_id) ? (
                        <p className="text-[10px] uppercase tracking-[0.14em] text-muted">{item.winner_id ? 'победитель' : 'лидер'}</p>
                      ) : null}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
