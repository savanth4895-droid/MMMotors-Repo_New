import { useState } from 'react';
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { loyaltyApi, errMsg } from '../api/client';
import { useSortable, Btn, GhostBtn, Field, Skeleton, Empty, ApiError } from '../components/ui';
import { useAuth } from '../context/AuthContext';
import { useConfirm } from '../components/ConfirmModal';
import toast from 'react-hot-toast';

const RS = '₹';
const fmt = n => Number(n || 0).toLocaleString('en-IN', { maximumFractionDigits: 0 });

// ── Redeem dialog ─────────────────────────────────────────────────────────────
function RedeemModal({ row, year, pointValue, isOwner, onClose }) {
  const qc = useQueryClient();
  const confirm = useConfirm();
  const [points, setPoints] = useState(String(row.balance));
  const [notes,  setNotes]  = useState('');

  const { data: history } = useQuery({
    queryKey: ['loyalty-redemptions', row.customer_id, year],
    queryFn: () => loyaltyApi.redemptions({ customer_id: row.customer_id, year }).then(r => r.data),
  });
  const past = Array.isArray(history) ? history : [];

  const done = () => { qc.invalidateQueries(['loyalty']); qc.invalidateQueries(['loyalty-redemptions']); };

  const redeemMut = useMutation({
    mutationFn: d => loyaltyApi.redeem(d),
    onSuccess: () => { done(); toast.success('Points redeemed'); onClose(); },
    onError:   e => toast.error(errMsg(e, 'Could not redeem')),
  });
  const undoMut = useMutation({
    mutationFn: id => loyaltyApi.deleteRedemption(id),
    onSuccess: () => { done(); toast.success('Redemption removed'); },
    onError:   e => toast.error(errMsg(e, 'Could not remove')),
  });

  const n = parseInt(points, 10) || 0;
  const tooMany = n > row.balance;

  return (
    <div className="dialog-backdrop" onClick={onClose}>
      <div className="dialog" role="dialog" aria-modal="true" aria-labelledby="redeem-title"
        style={{ maxWidth: 480 }} onClick={e => e.stopPropagation()}>
        <h2 id="redeem-title" className="dialog-title" style={{ marginBottom: 0 }}>Redeem points</h2>
        <p className="dialog-sub" style={{ marginBottom: 'var(--space-md)' }}>
          {row.name} · {row.mobile || 'no mobile'} · {row.balance} point{row.balance === 1 ? '' : 's'} left
          {' '}({RS}{fmt(row.balance * pointValue)}) for {year}
        </p>

        <div className="form-grid form-grid-2col">
          <Field label="Points to redeem *">
            <input type="number" min="1" max={row.balance} value={points}
              onChange={e => setPoints(e.target.value)} />
          </Field>
          <Field label="Worth">
            <input value={`${RS}${fmt(n * pointValue)}`} readOnly />
          </Field>
        </div>
        <Field label="Note">
          <input value={notes} onChange={e => setNotes(e.target.value)} maxLength={200}
            placeholder="Free labour on SRV-000123, cash given, oil free…" />
        </Field>
        {tooMany && (
          <p style={{ color: 'var(--color-error)', fontSize: 'var(--text-sm)', margin: 0 }}>
            Only {row.balance} available.
          </p>
        )}

        {past.length > 0 && (
          <div style={{ marginTop: 'var(--space-md)' }}>
            <p className="dialog-sub">Already redeemed in {year}</p>
            <dl className="record-list">
              {past.map(p => (
                <div key={p.id} className="record-row">
                  <dt>{p.redeemed_on}</dt>
                  <dd style={{ display: 'flex', justifyContent: 'space-between', gap: 'var(--space-sm)' }}>
                    <span>{p.points} pt ({RS}{fmt(p.value)}){p.notes ? ` · ${p.notes}` : ''}</span>
                    {isOwner && (
                      <GhostBtn disabled={undoMut.isPending}
                        onClick={async () => {
                          if (await confirm(`Remove this redemption?\n\n${p.points} points (${RS}${fmt(p.value)}) on ${p.redeemed_on}.\n\nThe points go back to the customer's balance.`)) {
                            undoMut.mutate(p.id);
                          }
                        }}>Remove</GhostBtn>
                    )}
                  </dd>
                </div>
              ))}
            </dl>
          </div>
        )}

        <div className="form-actions" style={{ justifyContent: 'flex-end' }}>
          <GhostBtn onClick={onClose}>Cancel</GhostBtn>
          <Btn disabled={n < 1 || tooMany || redeemMut.isPending}
            onClick={() => redeemMut.mutate({ customer_id: row.customer_id, year, points: n, notes })}>
            {redeemMut.isPending ? 'Saving…' : `Redeem ${n} point${n === 1 ? '' : 's'}`}
          </Btn>
        </div>
      </div>
    </div>
  );
}

// ── Main page ─────────────────────────────────────────────────────────────────
export default function LoyaltyPage() {
  const { user } = useAuth();
  const isOwner = user?.role === 'owner';
  const thisYear = new Date().getFullYear();
  const [year,       setYear]       = useState(thisYear);
  const [search,     setSearch]     = useState('');
  const [onlyActive, setOnlyActive] = useState(true);
  const [redeeming,  setRedeeming]  = useState(null);

  const { data, isLoading, error } = useQuery({
    queryKey: ['loyalty', year],
    queryFn: () => loyaltyApi.list({ year }).then(r => r.data),
    refetchInterval: 60_000,
  });

  const rupeesPerPoint = data?.rupees_per_point ?? 100;
  const pointValue     = data?.point_value ?? 5;
  const all            = Array.isArray(data?.rows) ? data.rows : [];

  const q = search.trim().toLowerCase();
  const rows = all
    .filter(r => !onlyActive || r.balance > 0)
    .filter(r => !q || r.name.toLowerCase().includes(q) || (r.mobile || '').includes(q));
  const { sorted, Th } = useSortable(rows, 'balance', 'desc');

  const outstanding = all.reduce((s, r) => s + r.balance, 0);
  const withPoints  = all.filter(r => r.balance > 0).length;

  return (
    <div>
      <section className="stat-strip" aria-label="Loyalty summary">
        <div className="stat">
          <span className="stat-label">Points outstanding</span>
          <span className="stat-value">{fmt(outstanding)}</span>
        </div>
        <div className="stat">
          <span className="stat-label">Worth at year end</span>
          <span className="stat-value">{RS}{fmt(outstanding * pointValue)}</span>
        </div>
        <div className="stat">
          <span className="stat-label">Customers with points</span>
          <span className="stat-value">{withPoints}</span>
        </div>
        <div className="stat">
          <span className="stat-label">Earning rate</span>
          <span className="stat-value">{RS}{rupeesPerPoint} = 1 pt = {RS}{pointValue}</span>
        </div>
      </section>

      <div className="page-toolbar">
        <select aria-label="Year" value={year} onChange={e => setYear(Number(e.target.value))} style={{ width: 120 }}>
          {[0, 1, 2, 3].map(i => thisYear - i).map(y => <option key={y} value={y}>{y}</option>)}
        </select>
        <input type="search" className="page-search" aria-label="Search customers" value={search}
          onChange={e => setSearch(e.target.value)} placeholder="Search name or mobile…"
          style={{ width: 'min(240px, 100%)' }} />
        <button type="button" className="chip" aria-pressed={onlyActive} onClick={() => setOnlyActive(v => !v)}>
          With a balance <span className="chip-count">{withPoints}</span>
        </button>
        <span className="toolbar-count" role="status">{rows.length} customers</span>
      </div>

      {error ? (
        <div style={{ padding: 'var(--space-lg)' }}><ApiError error={error} /></div>
      ) : isLoading ? (
        <div className="table-skeleton">{[1, 2, 3].map(i => <Skeleton key={i} h={44} />)}</div>
      ) : sorted.length === 0 ? (
        <Empty message={`No points earned in ${year}`}
          sub={`Points come from service bills only — ${RS}${rupeesPerPoint} billed earns 1 point.`} />
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                {[['Customer','name'],['Mobile','mobile'],['Service billed','spend'],['Bills','bills'],
                  ['Earned','earned'],['Redeemed','redeemed'],['Balance','balance'],['Worth','value'],['']]
                  .map(([h, f]) => <Th key={h || 'act'} field={f}>{h}</Th>)}
              </tr>
            </thead>
            <tbody>
              {sorted.map(r => (
                <tr key={r.customer_id}>
                  <td className="cell-strong">{r.name}</td>
                  <td className="mono cell-nowrap">{r.mobile || '—'}</td>
                  <td className="cell-nowrap">{RS}{fmt(r.spend)}</td>
                  <td className="cell-muted">{r.bills}</td>
                  <td>{fmt(r.earned)}</td>
                  <td className="cell-muted">{r.redeemed ? fmt(r.redeemed) : '—'}</td>
                  <td className="cell-strong">{fmt(r.balance)}</td>
                  <td className="cell-nowrap">{RS}{fmt(r.value)}</td>
                  <td>
                    {/* Only last year's pot is spendable (same rule as the server and service bills) */}
                    <GhostBtn disabled={r.balance < 1 || year !== thisYear - 1}
                      title={year !== thisYear - 1 ? `Only ${thisYear - 1} points can be redeemed now` : undefined}
                      onClick={() => setRedeeming(r)}>Redeem</GhostBtn>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {redeeming && (
        <RedeemModal row={redeeming} year={year} pointValue={pointValue} isOwner={isOwner}
          onClose={() => setRedeeming(null)} />
      )}
    </div>
  );
}
