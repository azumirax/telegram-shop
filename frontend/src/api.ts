import type { Change, Entry, Session } from './model'

export class ApiError extends Error {
  constructor(readonly status: number, readonly retryAfter = 0,
    readonly code = '', readonly remaining?: number) {
    super('Request failed')
  }
}

export function errorMessage(error: unknown) {
  if (error instanceof ApiError) {
    if (error.code === 'duplicate_transfer') return 'این شناسه بانکی برای واریز دیگری ثبت شده است. موجودی تغییر نکرد.'
    if (error.code === 'limit_exceeded') return 'مبلغ از سقف امروز بیشتر است.' + (error.remaining == null
      ? '' : ' مانده مجاز ' + error.remaining.toLocaleString('fa-IR') + ' تومان است.')
    if (error.code === 'gateway_unavailable') return 'اتصال به درگاه تکمیل نشده است. درگاه را غیرفعال کنید.'
    switch (error.status) {
      case 401: return 'نام کاربری یا رمز عبور درست نیست.'
      case 403: return 'اجازه این کار را ندارید. دسترسی خود را دوباره بررسی کنید.'
      case 409: return 'اطلاعات تغییر کرده است. نسخه جدید را بررسی و دوباره اقدام کنید.'
      case 422: return 'مقدار واردشده پذیرفته نشد. فیلدها را بررسی کنید.'
      case 503: return 'پنل مدیریت در دسترس نیست. کمی بعد دوباره تلاش کنید.'
      case 429: return 'کمی صبر کنید و دوباره تلاش کنید.'
    }
  }
  return 'ارتباط با سرور برقرار نشد. دوباره تلاش کنید.'
}

async function send(path: string, body?: object, csrf?: string, signal?: AbortSignal) {
  const timeout = AbortSignal.timeout(20_000)
  const response = await fetch('/api/' + path, {
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    ...(body && {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(csrf && { 'X-CSRF-Token': csrf }),
      },
      body: JSON.stringify(body),
    }),
  })
  if (!response.ok) {
    const seconds = Number(response.headers.get('Retry-After'))
    const data = [409, 422].includes(response.status) ? await response.json().catch(() => null) : null
    const code = ['duplicate_transfer', 'limit_exceeded', 'gateway_unavailable'].includes(data?.detail)
      ? data.detail : ''
    throw new ApiError(response.status, Number.isSafeInteger(seconds) && seconds > 0 ? seconds : 0,
      code, Number.isSafeInteger(data?.remaining) ? data.remaining : undefined)
  }
  return response
}

export async function receiptImage(id: string, signal: AbortSignal) {
  const response = await send('deposits/' + encodeURIComponent(id) + '/receipt', undefined, undefined, signal)
  return response.blob()
}

export async function privateMedia(body: object, csrf: string, signal: AbortSignal) {
  const response = await send('identity/media', body, csrf, signal)
  return response.blob()
}

export async function request<T>(path: string, body?: object, csrf?: string, signal?: AbortSignal): Promise<T> {
  const response = await send(path, body, csrf, signal)
  if (response.status === 204) return undefined as T
  return response.json()
}

export const api = {
  session: () => request<Session>('session'),
  login: (username: string, password: string) => request<Session>('login', { username, password }),
  logout: (csrf: string) => request<void>('logout', {}, csrf),
  save: (state: Session, change: Change) => request<Session>(
    'grants' in change ? 'grants' : 'settings',
    { ...change, revision: state.revision },
    state.csrf,
  ),
  history: (params: URLSearchParams, signal: AbortSignal) =>
    request<{ total: number; items: Entry[] }>('history?' + params, undefined, undefined, signal),
}
