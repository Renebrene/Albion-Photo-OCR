/**
 * Очередь изменений на время потери сети (мобильное PWA).
 *
 * GET-запросы обслуживает service worker из кэша; изменения (POST/PUT/PATCH/
 * DELETE) раньше просто падали — избранное и подборки «пропадали». Теперь при
 * сетевой ошибке мутация сохраняется в localStorage и отправляется при
 * событии `online` (или по кнопке в баннере).
 *
 * В очередь НЕ попадают:
 *   - авторизация (логин должен провалиться явно, а не откладываться);
 *   - архив (POST возвращает blob — его нельзя воспроизвести как JSON);
 *   - любые ответы с HTTP-статусом: 4xx/5xx — это ошибка сервера, а не офлайн.
 */

const STORAGE_KEY = 'photobase_offline_mutations_v1';
const MAX_ITEMS = 200;
export const QUEUE_EVENT = 'photobase:offline-queue';

const QUEUEABLE_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

// Аутентификация и тяжёлые выгрузки не воспроизводим.
function isQueueable(url, method) {
  if (!QUEUEABLE_METHODS.has(String(method || 'GET').toUpperCase())) return false;

  const path = String(url || '');

  if (path.startsWith('/auth/')) return false;
  if (path.startsWith('/photos/archive')) return false;

  return true;
}

export function readQueue() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : [];

    return Array.isArray(parsed) ? parsed : [];
  } catch (error) {
    console.warn('Offline queue is damaged, starting fresh:', error);
    return [];
  }
}

function saveQueue(items) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(items.slice(0, MAX_ITEMS)));
  } catch (error) {
    console.warn('Offline queue save failed:', error);
  }

  notify();
}

function notify() {
  if (typeof window === 'undefined' || !window.dispatchEvent) return;

  window.dispatchEvent(new CustomEvent(QUEUE_EVENT, {
    detail: { count: readQueue().length },
  }));
}

export function pendingCount() {
  return readQueue().length;
}

export function clearQueue() {
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch (error) {
    console.warn('Offline queue clear failed:', error);
  }

  notify();
}

/** Сетевая ошибка: нет ответа сервера, в отличие от HTTP 4xx/5xx. */
export function isNetworkError(error) {
  if (!error || error.offlineQueued) return false;
  if (error.status) return false;

  const message = String(error.message || '').toLowerCase();

  return error instanceof TypeError
    || message.includes('failed to fetch')
    || message.includes('network')
    || message.includes('offline');
}

/**
 * Сохранить мутацию. Возвращает true, если она попала в очередь.
 */
export function enqueueMutation({ url, method, body }) {
  if (!isQueueable(url, method)) return false;

  const items = readQueue();

  items.push({
    id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    url: String(url),
    method: String(method || 'POST').toUpperCase(),
    body: body === undefined ? null : String(body),
    created_at: new Date().toISOString(),
  });

  saveQueue(items);

  return true;
}

/**
 * Отправить накопленные изменения. Вызывается на `online` и по кнопке.
 * Ошибки 4xx считаются окончательными (запрос больше никогда не пройдёт)
 * и удаляются из очереди; сетевые ошибки — временными, очереди остаются.
 */
export async function replayQueue(api) {
  let sent = 0;
  let failed = 0;

  for (const item of readQueue()) {
    try {
      await api.request(item.url, {
        method: item.method,
        body: item.body === null ? undefined : item.body,
        _offlineReplay: true,
      });
      sent += 1;
      removeItem(item.id);
    } catch (error) {
      const permanent = error.status
        && error.status >= 400
        && error.status < 500
        && error.status !== 408
        && error.status !== 429;

      if (permanent) {
        removeItem(item.id);
      }

      failed += 1;
      break; // сервер/сеть всё ещё недоступны — не засыпаем запросами
    }
  }

  return { sent, failed };
}

function removeItem(id) {
  saveQueue(readQueue().filter((item) => item.id !== id));
}
