export function normalizeBackendOrigin(address: unknown): string | null {
  if (typeof address !== 'string') return null;

  const value = address.trim();
  if (!/^https?:\/\/[^/?#\\\s@]+\/?$/i.test(value)) return null;
  const url = URL.parse(value);
  // The canonical host is interpolated as a literal CSP source.
  if (!url || !/^(?:[a-z0-9._-]+|\[[0-9a-f:]+\])$/.test(url.hostname)) return null;

  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  return url.protocol === 'https:' || (loopback && url.protocol === 'http:') ? url.origin : null;
}
