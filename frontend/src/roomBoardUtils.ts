import { round2, type BoardRoom, type CalBlock, type Room } from './api'

/** 真实住期晚数（按日期算）：board 的 nights 是窗口内可见格数 */
export function stayNights(b: CalBlock): number {
  return Math.max(1, Math.round((Date.parse(b.check_out) - Date.parse(b.check_in)) / 86400000))
}

/** 连住合并：同一客人、同来源、同状态、同住法，且首尾相接的相邻预订合成一条长条 */
export function mergeChains(blocks: CalBlock[]): CalBlock[] {
  const out: CalBlock[] = []
  const groups = new Map<string, CalBlock[]>()
  blocks.forEach(b => {
    if (b.truncated || b.stay_type === 'hourly' || b.guest_id == null) { out.push(b); return }
    const k = `${b.guest_id}|${b.channel_id ?? 0}|${b.status}|${b.stay_type ?? 'normal'}`
    const arr = groups.get(k)
    if (arr) arr.push(b)
    else groups.set(k, [b])
  })
  groups.forEach(list => {
    list.sort((x, y) => x.check_in.localeCompare(y.check_in))
    let run: CalBlock[] = []
    const flush = () => {
      if (!run.length) return
      if (run.length === 1) { out.push(run[0]); run = []; return }
      const first = run[0]
      const last = run[run.length - 1]
      const mergedNotes = Array.from(new Set(run.map(x => (x.notes ?? '').trim()).filter(Boolean))).join('；')
      out.push({
        ...first,
        check_out: last.check_out,
        notes: mergedNotes,
        nights: last.col_start + last.nights - first.col_start,
        items_total: round2(run.reduce((s, x) => s + x.items_total, 0)),
        paid_total: round2(run.reduce((s, x) => s + x.paid_total, 0)),
        balance_due: Math.max(0, round2(run.reduce((s, x) => s + x.items_total - x.paid_total, 0))),
        chain: run.slice(),
      })
      run = []
    }
    list.forEach(b => {
      const prev = run[run.length - 1]
      if (prev && prev.check_out === b.check_in) run.push(b)
      else { flush(); run = [b] }
    })
    flush()
  })
  return out
}

/** 同房行内方块布局：桌面端与移动端共用同一算法 */
export function layoutRoomBlocks(blocks: CalBlock[]): {
  lanes: { b: CalBlock; span: number; track: number; lane: number }[]
  deps: { col: number; list: CalBlock[] }[]
} {
  const depMap = new Map<number, CalBlock[]>()
  const real: { b: CalBlock; span: number; track: number; lane: number }[] = []
  mergeChains(blocks).forEach(b => {
    if (b.truncated && b.stub_nights === 1 && b.status === 'checked_out') {
      const arr = depMap.get(b.col_start) ?? []
      arr.push(b)
      depMap.set(b.col_start, arr)
      return
    }
    const span = b.truncated ? (b.stub_nights ?? 0) : b.nights
    if (span <= 0) return
    real.push({ b, span, track: 0, lane: 0 })
  })
  const occupied: Array<Array<[number, number]>> = []
  real.sort((x, y) => x.b.col_start - y.b.col_start)
  real.forEach(item => {
    const s = item.b.col_start
    const e = s + item.span - 1
    let track = occupied.findIndex(tracks => tracks.every(([ls, le]) => e < ls || s > le))
    if (track < 0) {
      occupied.push([[s, e]])
      track = occupied.length - 1
    } else {
      occupied[track].push([s, e])
    }
    item.track = track
  })
  real.forEach(item => {
    const s = item.b.col_start
    const e = s + item.span - 1
    const paired = real.some(o =>
      o !== item && o.track !== item.track &&
      o.b.col_start <= e && s <= o.b.col_start + o.span - 1)
    item.lane = item.track > 0 ? Math.min(item.track + 1, 2) : paired ? 1 : 0
  })
  return {
    lanes: real,
    deps: [...depMap.entries()].sort((a, b) => a[0] - b[0]).map(([col, list]) => ({ col, list })),
  }
}

export function boardRoomToRoom(r: BoardRoom): Room {
  return {
    id: r.id,
    room_number: r.number,
    floor: r.floor,
    status: r.status,
    notes: r.notes,
    room_type_id: 0,
    room_type_name: r.room_type_name,
    base_price: r.base_price,
    hourly_price: r.hourly_price ?? 0,
    hourly_tiers: r.hourly_tiers ?? [],
  }
}

/** 房型名浓缩为 2–3 字，适配 58px 窄房号列副标 */
export function shortRoomType(name: string): string {
  const cleaned = name.replace(/^(豪华|舒适|精选|标准|雅致|行政|精品)/, '').replace(/房$/, '')
  return (cleaned || name).slice(0, 3)
}
