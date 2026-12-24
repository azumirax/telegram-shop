import type { Change, Entry, Session } from './model'

export class ApiError extends Error {
  constructor(readonly status: number, readonly retryAfter = 0) {
    super('Request failed')
  }
}

export function errorMessage(error: unknown) {
  if (error instanceof ApiError) {
    switch (error.status) {
      case 401: return 'نام کاربری یا رمز عبور درست نیست.'
      case 403: return 'اجازه این کار را ندارید. دسترسی خود را دوباره بررسی کنید.'
      case 409: return 'اطلاعات تغییر کرده است. نسخه جدید را بررسی و دوباره اقدام کنید.'
      case 422: return 'مقدار واردشده پذیرفته نشد. فیلدها را بررسی کنید.'
      case 503: return 'پنل مدیریت فعلاً در دسترس نیست. کمی بعد دوباره تلاش کنید.'
      case 429: return 'کمی صبر کنید و دوباره تلاش کنید.'
    }
  }
  return 'ارتباط با سرور برقرار نشد. دوباره تلاش کنید.'
}

async function request<T>(path: string, body?: object, csrf?: string, signal?: AbortSignal): Promise<T> {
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
    throw new ApiError(response.status, Number.isSafeInteger(seconds) && seconds > 0 ? seconds : 0)
  }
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
