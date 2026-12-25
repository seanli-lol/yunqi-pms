import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { ChevronRight } from 'lucide-react'
import { api, fmtMoney, md, moneyInputText, payMethodLabel, round2, usePayMethods, type BillingResponse, type Reservation } from '../api'
import { Badge, Dialog, Drawer, Field, PageHead, Pagination, Segmented, Spinner, useDebounce, useToast } from '../ui'

type StatModalKind = 'inhouse' | 'unpaid' | null
type BillingTab = 'active' | 'inhouse' | 'unpaid' | 'overpaid' | 'all'
const PAGE_SIZE = 50

export default function Billing() {
  const toast = useToast()
  const qc = useQueryClient()
  const [tab, setTab] = useState<BillingTab>('active')
  const [q, setQ] = useState('')
  const debouncedQ = useDebounce(q.trim(), 300)
  const [page, setPage] = useState(1)
  const [detail, setDetail] = useState<Reservation | null>(null)
  const [statModal, setStatModal] = useState<StatModalKind>(null)
  // 统一收款弹层目标：可从账单抽屉或「在住挂账 / 未结清账单」弹框内发起
  const [payTarget, setPayTarget] = useState<{ res: Reservation; defaultAmount: number } | null>(null)
  const [payAmount, setPayAmount] = useState('')
  const [payRemark, setPayRemark] = useState('')
  // 收款方式来自设置（各店可配置）；默认值同步进 state，不能只靠 select 渲染兜底
  const pms = usePayMethods()
  const [method, setMethod] = useState('')
  useEffect(() => {
    const codes = pms.data?.map(m => m.code) ?? []
    if (codes.length && !codes.includes(method)) setMethod(codes[0])
  }, [pms.data, method])

  useEffect(() => { setPage(1) }, [tab, debouncedQ])

  const openPayDialog = (res: Reservation, amount: number) => {
    setPayTarget({ res, defaultAmount: amount })
    setPayAmount(amount > 0 ? String(round2(amount)) : '')
    setPayRemark('')
  }

  const list = useQuery({
    queryKey: ['billing-list', tab, debouncedQ, page],
    queryFn: () => {
      const p = new URLSearchParams({
        tab,
        limit: String(PAGE_SIZE),
        offset: String((page - 1) * PAGE_SIZE),
      })
      if (debouncedQ) p.set('q', debouncedQ)
      return api.get<BillingResponse>(`/api/reservations/billing?${p.toString()}`)
    },
  })
  const modalQuery = useQuery({
    queryKey: ['billing-modal', statModal],
    enabled: statModal !== null,
    queryFn: () => api.get<BillingResponse>(`/api/reservations/billing?tab=${statModal}&limit=200&offset=0`),
  })
  const folio = useQuery({
    queryKey: ['folio', detail?.id],
    enabled: detail !== null,
    queryFn: () => api.get<any>(`/api/reservations/${detail!.id}/folio`),
  })

  const invalidate = () => {
    qc.invalidateQueries({ queryKey: ['billing-list'] })
    qc.invalidateQueries({ queryKey: ['billing-modal'] })
    qc.invalidateQueries({ queryKey: ['folio'] })
    qc.invalidateQueries({ queryKey: ['dashboard'] })
    qc.invalidateQueries({ queryKey: ['board'] })
    qc.invalidateQueries({ queryKey: ['reservations'] })
    qc.invalidateQueries({ queryKey: ['reservation-status-counts'] })
  }

  const payMut = useMutation({
    mutationFn: (p: { id: number; method: string; amount: number; remark: string }) =>
      api.post(`/api/reservations/${p.id}/payments`, { method: p.method, amount: p.amount, remark: p.remark }),
    onSuccess: () => { toast('收款成功'); setPayTarget(null); invalidate() },
    onError: (e: any) => toast(e.message ?? '收款失败'),
  })

  const rows = list.data?.items ?? []
  const total = list.data?.total ?? 0
  const sum = list.data?.summary
  const inhouseCount = sum?.inhouse_count ?? 0
  const inhouseUnpaidCount = sum?.inhouse_unpaid_count ?? 0
  const inhouseUnpaidAmount = sum?.inhouse_unpaid_amount ?? 0
  const unpaidCount = sum?.unpaid_count ?? 0
  const unpaidAmount = sum?.unpaid_amount ?? 0
  const overpaidCount = sum?.overpaid_count ?? 0
  const overpaidAmount = sum?.overpaid_amount ?? 0

  const modalRows = modalQuery.data?.items ?? []
  const modalDueTotal = statModal === 'inhouse' ? inhouseUnpaidAmount : unpaidAmount
  const payNum = round2(Number(payAmount) || 0)

  return (
    <>
      <PageHead
        title="账务"
        desc={`未结清 ${unpaidCount} 笔 · 应收 ${fmtMoney(unpaidAmount)}${overpaidCount > 0 ? ` · 待退款 ${overpaidCount} 笔（${fmtMoney(overpaidAmount)}）` : ''}`}
      />

      <div className="stats stats-2">
        <button type="button" className="card stat stat-btn" onClick={() => setStatModal('inhouse')}>
          <div className="stat-head">
            <span className="stat-label">在住挂账</span>
            <span className="stat-more">查看明细 <ChevronRight size={14} aria-hidden="true" /></span>
          </div>
          <div className="stat-value">{inhouseCount}<span className="unit">间</span></div>
          <div className="stat-sub">
            {inhouseUnpaidCount > 0
              ? <>待结 <b className="down">{fmtMoney(inhouseUnpaidAmount)}</b></>
              : '已全部结清'}
          </div>
        </button>
        <button type="button" className="card stat stat-btn" onClick={() => setStatModal('unpaid')}>
          <div className="stat-head">
            <span className="stat-label">未结清账单</span>
            <span className="stat-more">查看明细 <ChevronRight size={14} aria-hidden="true" /></span>
          </div>
          <div className="stat-value" style={{ color: unpaidCount ? 'var(--danger-deep)' : undefined }}>{unpaidCount}<span className="unit">笔</span></div>
          <div className="stat-sub">
            应收 <b className="down">{fmtMoney(unpaidAmount)}</b>
            {overpaidCount > 0 && <> · 待退款 <b style={{ color: 'var(--purple-deep, var(--accent))' }}>{overpaidCount} 笔 {fmtMoney(overpaidAmount)}</b></>}
          </div>
        </button>
      </div>

      <div className="filter-bar mt-24">
        <div className="search">
          <input
            className="input"
            type="search"
            placeholder="搜索客人、手机号、房号或预订号"
            value={q}
            onChange={e => setQ(e.target.value)}
          />
        </div>
        <Segmented<BillingTab>
          value={tab}
          options={[
            { key: 'active', label: '在住 / 未结' },
            { key: 'inhouse', label: `在住 · ${inhouseCount}` },
            { key: 'unpaid', label: `未结清 · ${unpaidCount}` },
            ...(overpaidCount > 0 ? [{ key: 'overpaid' as const, label: `待退款 · ${overpaidCount}` }] : []),
            { key: 'all', label: '全部历史' },
          ]}
          onChange={setTab}
        />
      </div>

      <div className="card">
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>预订号</th><th>客人</th><th>房型 / 房号</th><th>住期</th>
                <th className="num">状态</th><th className="num">未结</th><th>操作</th>
              </tr>
            </thead>
            <tbody>
              {rows.map(r => (
                <tr key={r.id}>
                  <td data-label="预订号" className="strong">{r.code}</td>
                  <td data-label="客人">
                    <div className="cell-main">{r.guest_name} {r.vip_level && <span className="badge badge-purple" style={{ marginLeft: 4 }}>{r.vip_level}</span>}</div>
                    <div className="cell-sub">{md(r.check_in)} – {md(r.check_out)} · {r.stay_type === 'hourly' ? `${r.hours} 小时` : `${r.nights} 晚`}</div>
                  </td>
                  <td data-label="房型 / 房号">{r.room_type_name} · {r.room_number ?? '未分配'}</td>
                  <td data-label="住期">{r.check_in.slice(5)} – {r.check_out.slice(5)}</td>
                  <td data-label="状态">
                    {r.status === 'checked_in'
                      ? <Badge color="blue">在住中</Badge>
                      : r.balance_due > 0
                        ? <Badge color="red">未结清</Badge>
                        : (r.refund_due ?? 0) > 0
                          ? <Badge color="purple">待退款</Badge>
                          : <Badge color="green">已结清</Badge>}
                  </td>
                  <td className="num" data-label="未结">
                    {r.balance_due > 0
                      ? <b style={{ color: 'var(--danger-deep)' }}>{fmtMoney(r.balance_due)}</b>
                      : (r.refund_due ?? 0) > 0
                        ? <b style={{ color: 'var(--purple-deep, var(--accent))' }}>应退 {fmtMoney(r.refund_due ?? 0)}</b>
                        : fmtMoney(0)}
                  </td>
                  <td className="no-label">
                    <button className="btn btn-primary btn-sm" onClick={() => setDetail(r)}>查看明细</button>
                  </td>
                </tr>
              ))}
              {rows.length === 0 && <tr><td colSpan={7} className="muted" style={{ textAlign: 'center', padding: 32 }}>暂无账单</td></tr>}
            </tbody>
          </table>
        </div>
        <Pagination page={page} pageSize={PAGE_SIZE} total={total} onChange={setPage} />
      </div>

      {/* 在住挂账 / 未结清账单 汇总弹框 */}
      <Dialog
        open={statModal !== null}
        onClose={() => { if (!payTarget) setStatModal(null) }}
        wide
        title={statModal === 'inhouse' ? '在住挂账明细' : '未结清账单明细'}
        sub={statModal === 'inhouse'
          ? `共 ${inhouseCount} 间在住 · 未结 ${inhouseUnpaidCount} 笔 · 待结合计 ${fmtMoney(inhouseUnpaidAmount)}`
          : `共 ${unpaidCount} 笔未结清 · 应收合计 ${fmtMoney(unpaidAmount)}`}
        foot={
          <>
            <span className="bill-modal-sum">
              {modalDueTotal > 0
                ? <>{statModal === 'inhouse' ? '待结合计' : '应收合计'} <b style={{ color: 'var(--danger-deep)' }}>{fmtMoney(modalDueTotal)}</b></>
                : <span style={{ color: 'var(--success-deep)' }}>全部已结清 ✓</span>}
            </span>
            <button className="btn btn-ghost" onClick={() => setStatModal(null)}>关闭</button>
          </>
        }
      >
        {modalQuery.isLoading ? <Spinner /> : modalRows.length === 0 ? (
          <div className="empty" style={{ padding: '28px 0' }}>
            {statModal === 'inhouse' ? '当前无在住挂账' : '所有账单均已结清 ✓'}
          </div>
        ) : (
          <div className="bill-modal-list">
            {modalRows.map(r => (
                <div className="bill-modal-row" key={r.id}>
                  <div className="bill-modal-main">
                    <div className="bill-modal-top">
                      <span className="bill-modal-name">{r.guest_name}</span>
                      {r.vip_level && <Badge color="purple">{r.vip_level}</Badge>}
                      <span className="bill-modal-room">{r.room_number ?? '未分配'} · {r.room_type_name}</span>
                      {statModal === 'inhouse'
                        ? (r.balance_due > 0 ? <Badge color="red">待结</Badge> : <Badge color="green">已结清</Badge>)
                        : (r.status === 'checked_in' ? <Badge color="blue">在住中</Badge> : <Badge color="orange">已离店</Badge>)}
                    </div>
                    <div className="bill-modal-sub">
                      <span>{r.code}</span>
                      <span>{md(r.check_in)} – {md(r.check_out)} · {r.stay_type === 'hourly' ? `${r.hours} 小时` : `${r.nights} 晚`}</span>
                      {r.channel_name && <span>{r.channel_name}</span>}
                    </div>
                  </div>
                  <div className="bill-modal-right">
                    <div className="bill-modal-amt">
                      <div className={r.balance_due > 0 ? 'due' : 'settled'}>
                        {r.balance_due > 0 ? `未结 ${fmtMoney(r.balance_due)}` : '已结清'}
                      </div>
                      <div className="meta">
                        房费 {fmtMoney(r.room_charge_total ?? 0)} · 已收 {fmtMoney(r.paid_total ?? 0)}
                      </div>
                    </div>
                    <div className="bill-modal-ops">
                      <button
                        type="button"
                        className="btn btn-ghost btn-sm"
                        onClick={() => { setStatModal(null); setDetail(r) }}
                      >明细</button>
                      {r.balance_due > 0 && (
                        <button
                          type="button"
                          className="btn btn-primary btn-sm"
                          onClick={() => openPayDialog(r, r.balance_due)}
                        >收款</button>
                      )}
                    </div>
                  </div>
                </div>
            ))}
          </div>
        )}
      </Dialog>

      {/* 账单抽屉 */}
      <Drawer
        open={detail !== null} onClose={() => { if (!payTarget) setDetail(null) }}
        title="账单明细"
        sub={detail ? `${detail.code} · ${detail.guest_name} · ${detail.room_number ?? '未分配'}` : ''}
        foot={
          detail && folio.data && folio.data.balance_due > 0 ? (
            <>
              <button className="btn btn-primary" onClick={() => openPayDialog(detail, folio.data.balance_due)}>
                立即收款 {fmtMoney(folio.data.balance_due)}
              </button>
            </>
          ) : null
        }
      >
        {folio.isLoading || !folio.data ? <Spinner /> : (
          <>
            <div className="section-sub" style={{ marginBottom: 6 }}>消费项目</div>
            <div className="list" style={{ border: '1px solid var(--hairline-soft)', borderRadius: 14, overflow: 'hidden' }}>
              {folio.data.items.map((x: any) => (
                <div className="list-row" style={{ padding: '12px 16px' }} key={x.id}>
                  <span className="list-main">
                    <span className="list-title" style={{ fontWeight: 500, fontSize: 14.5 }}>{x.description}</span>
                    <span className="list-sub">{x.created_at.slice(5, 16).replace('T', ' ')} · {x.operator}</span>
                  </span>
                  <span className="list-amount">{fmtMoney(x.amount)}</span>
                </div>
              ))}
            </div>
            <div className="flex-between mt-16" style={{ fontSize: 14.5 }}>
              <span style={{ color: 'var(--text-secondary)' }}>消费合计</span>
              <b style={{ fontVariantNumeric: 'tabular-nums' }}>{fmtMoney(folio.data.total_charge)}</b>
            </div>
            <div className="flex-between mt-8" style={{ fontSize: 14.5 }}>
              <span style={{ color: 'var(--text-secondary)' }}>已收（含押金）</span>
              <b style={{ fontVariantNumeric: 'tabular-nums' }}>− {fmtMoney(folio.data.total_paid)}</b>
            </div>
            <div className="flex-between mt-16" style={{ background: folio.data.balance_due > 0 ? 'var(--danger-tint)' : folio.data.balance_due < 0 ? 'var(--warning-tint)' : 'var(--success-tint)', borderRadius: 12, padding: '14px 16px', fontSize: 15 }}>
              <span style={{ color: folio.data.balance_due > 0 ? 'var(--danger-deep)' : folio.data.balance_due < 0 ? 'var(--warning-deep)' : 'var(--success-deep)' }}>
                {folio.data.balance_due > 0 ? '应收尾款' : folio.data.balance_due < 0 ? '多收应退' : '已结清'}
              </span>
              <b style={{ color: folio.data.balance_due > 0 ? 'var(--danger-deep)' : folio.data.balance_due < 0 ? 'var(--warning-deep)' : 'var(--success-deep)', fontVariantNumeric: 'tabular-nums', fontSize: 18 }}>
                {folio.data.balance_due > 0 ? fmtMoney(folio.data.balance_due) : folio.data.balance_due < 0 ? fmtMoney(-folio.data.balance_due) : '✓'}
              </b>
            </div>

            <div className="section-sub mt-24" style={{ marginBottom: 6 }}>收款记录</div>
            <div className="list" style={{ border: '1px solid var(--hairline-soft)', borderRadius: 14, overflow: 'hidden' }}>
              {folio.data.payments.map((x: any) => (
                <div className="list-row" style={{ padding: '12px 16px' }} key={x.id}>
                  <span className="list-main">
                    <span className="list-title" style={{ fontWeight: 500, fontSize: 14.5 }}>{payMethodLabel(pms.data, x.method)}</span>
                    <span className="list-sub">{x.created_at.slice(5, 16).replace('T', ' ')} · {x.operator}{x.remark ? ` · ${x.remark}` : ''}</span>
                  </span>
                  <span className="list-amount">{fmtMoney(x.amount)}</span>
                </div>
              ))}
              {folio.data.payments.length === 0 && <div className="empty">暂无收款记录</div>}
            </div>
          </>
        )}
      </Drawer>

      {/* 收款对话框 */}
      <Dialog
        open={payTarget !== null} onClose={() => setPayTarget(null)}
        title="立即收款"
        sub={payTarget ? `${payTarget.res.guest_name} · ${payTarget.res.room_number ?? '未分配'} · ${payTarget.res.code}` : ''}
        foot={
          <>
            <button className="btn btn-ghost" onClick={() => setPayTarget(null)}>取消</button>
            <button
              className="btn btn-primary"
              disabled={payMut.isPending || !payTarget || payNum <= 0 || !method}
              onClick={() => payMut.mutate({ id: payTarget!.res.id, method, amount: payNum, remark: payRemark.trim() })}
            >确认收款 {payNum > 0 ? fmtMoney(payNum) : ''}</button>
          </>
        }
      >
        <Field label="收款金额（元）" required>
          <input
            className="input"
            inputMode="decimal"
            value={payAmount}
            onChange={e => setPayAmount(moneyInputText(e.target.value))}
            placeholder={payTarget ? String(round2(payTarget.defaultAmount)) : '0.00'}
          />
        </Field>
        <Field label="收款方式">
          <select className="select" value={method} onChange={e => setMethod(e.target.value)}>
            {(pms.data ?? []).map(m => <option key={m.code} value={m.code}>{m.name}</option>)}
          </select>
        </Field>
        <Field label="备注">
          <input
            className="input"
            maxLength={120}
            value={payRemark}
            onChange={e => setPayRemark(e.target.value)}
            placeholder="如：退房补收、代收房费"
          />
        </Field>
      </Dialog>
    </>
  )
}
