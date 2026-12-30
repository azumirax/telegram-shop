import type { Order, Product, SalesReport } from '../src/sales'

export const id = '11111111-1111-4111-8111-111111111111'
export const waiting = '22222222-2222-4222-8222-222222222222'
export const complete = '33333333-3333-4333-8333-333333333333'
const at = '2026-12-27T10:15:30Z'
const base: Product = {
  enabled: true, min_units: '50', max_units: '500', markup_bps: '500', markup_toman: '0',
  max_fee_toman: '1500', min_profit_toman: '100', quote_seconds: '180',
}
const order: Order = {
  id, at, recipient: '@example', kind: 'giveaway_stars', amount: '1500', winners: '5',
  total: '179000', nano: '1123456789', fee_estimate: '2000000', state: 'unknown', needs_approval: false,
  reason: 'transfer', cost: null, fee: null, fee_units: null, profit: null, extras: null, breakdown: null,
}
export function report(): SalesReport {
  return {
    completed: ['limits', 'drift', 'circuit', 'stars', 'premium', 'giveaway_stars', 'giveaway_premium'], ready: true,
    at, revision: '7', trial: true, connected: false, paused: false, cause: '',
    stock: { nano: '9007199254740993', held: '2456789123', cost: '30000000000' },
    used: { minute_nano: '2456789123', hour_nano: '2456789123', day_nano: '2456789123' },
    supplies: [], history: [],
    value: {
      order_nano: '3000000000', auto_nano: '1111111111', minute_nano: '5000000000', hour_nano: '6000000000',
      day_nano: '9007199254740993', drift_bps: '100', warn_bps: '9000', failures: '3', window_seconds: '120',
      direct: {
        refresh_minutes: '5', reserve_nano: '0', low_nano: '0',
        stars: { profit_bps: '300', floor_toman: '10000', buffer_bps: '50' },
        premium_3: { profit_bps: '400', floor_toman: '30000', buffer_bps: '50' },
        premium_6: { profit_bps: '350', floor_toman: '40000', buffer_bps: '50' },
        premium_12: { profit_bps: '300', floor_toman: '50000', buffer_bps: '50' },
      },
      products: {
        stars: { ...base }, premium: { ...base, min_units: '3', max_units: '12' },
        giveaway_stars: { ...base, min_units: '1' }, giveaway_premium: { ...base, min_units: '2' },
      },
    },
    orders: [
      { ...order },
      { ...order, id: waiting, needs_approval: true, state: 'reserved', reason: 'wait' },
      { ...order, id: complete, receipt: '0123456789abcdef'.repeat(6), amount: '6', kind: 'giveaway_premium', state: 'delivered', reason: 'delivered',
        cost: '158000', fee: '180', fee_units: '1700000', profit: '20820', extras: '8000',
        breakdown: { purchase_toman: '150000', trade_toman: '1000', withdrawal_toman: '2000',
          conversion_toman: '4000', other_toman: '1000' } },
    ],
  }
}
