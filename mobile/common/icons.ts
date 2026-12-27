const heart = '<path d="M12 21 4 13C-2 6 7 0 12 6 17 0 26 6 20 13Z"/>'
const shapes: Record<string, string> = {
  bot: '<rect x="4" y="6.5" width="16" height="14" rx="5"/><path d="M12 3v3M2 12v3m20-3v3M9 12v1m6-1v1m-5 3.5h4"/>',
  agents: '<rect x="3" y="3" width="7" height="7" rx="2"/><rect x="3" y="14" width="7" height="7" rx="2"/><rect x="14" y="14" width="7" height="7" rx="2"/><path d="M17.5 2v9M13 6.5h9"/>',
  chat: '<path d="M5 20.5l.5-4A8 8 0 0 1 3 11c0-4.6 4-8 9-8s9 3.4 9 8-4 8-9 8a10 10 0 0 1-3-.4zM8.5 10h7m-7 3.5h4"/>',
  tasks: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
  history: '<path d="M3 4v5h5M3.5 9a9 9 0 1 1 0 6M12 7v5l3.5 2"/>',
  me: '<circle cx="12" cy="7.5" r="4"/><path d="M4 21v-1a8 6 0 0 1 16 0v1"/>',
  team: '<circle cx="9" cy="8" r="3.5"/><path d="M2 20c0-8 14-8 14 0M16 5a3.5 3.5 0 0 1 0 7m2 3q4 1 4 5"/>',
  search: '<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/>',
  right: '<path d="m9 5 7 7-7 7"/>', back: '<path d="m15 5-7 7 7 7"/>',
  plus: '<path d="M5 12h14M12 5v14"/>', close: '<path d="m6 6 12 12M6 18 18 6"/>',
  send: '<path d="M12 20V4m-7 7 7-7 7 7"/>', stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
  more: '<path d="M5 12h.1M12 12h.1M19 12h.1" stroke-width="3.6"/>',
  heart, liked: heart,
  skill: '<path d="m10 4 2.4 6.6L19 13l-6.6 2.4L10 22l-2.4-6.6L1 13l6.6-2.4zM19 2v6m-3-3h6"/>',
  tenant: '<path d="M4 21V4l10-2v19M3 21h18V9h-7M8 8h2m-2 4h2m-2 4h2"/>',
  moon: '<path d="M20.5 15A9 9 0 0 1 9 3.5 9 9 0 1 0 20.5 15Z"/>',
  settings: '<path d="M9.5 3.8 10.2 2h3.6l.7 1.8 2.1 1.2 1.9-.3 1.8 3.1-1.2 1.5v2.4l1.2 1.5-1.8 3.1-1.9-.3-2.1 1.2-.7 1.8h-3.6l-.7-1.8L7.4 16l-1.9.3-1.8-3.1 1.2-1.5V9.3L3.7 7.8l1.8-3.1 1.9.3Z" transform="translate(0 1.5)"/><circle cx="12" cy="12" r="3"/>',
  image: '<rect x="3" y="3" width="18" height="18" rx="4"/><circle cx="9" cy="9" r="2"/><path d="m5 20 10-9 6 6"/>',
  copy: '<rect x="8" y="8" width="12" height="13" rx="3"/><path d="M5 16H4V5a2 2 0 0 1 2-2h9v2"/>',
  edit: '<path d="M14 5 4 15l-1 6 6-1L21 8l-5-5-2 2 5 5M14 21h7"/>',
  refresh: '<path d="M20 4v6h-6M4 20v-6h6M4 10a8.2 8.2 0 0 1 16-1M20 14a8.2 8.2 0 0 1-16 1"/>',
  check: '<path d="m4 12 5 5L20 6"/>', code: '<path d="m7 7-5 5 5 5m10-10 5 5-5 5M14 4l-4 16"/>',
  book: '<path d="M12 6C7 3 5 4 2 4v15q5-1 10 1 5-2 10-1V4q-5-1-10 2v14"/>',
  brain: '<path d="M12 6a3.5 3.5 0 0 0-7 0v1a4 4 0 0 0-1 7 4.5 4.5 0 0 0 8 4V6a3.5 3.5 0 0 1 7 0v1a4 4 0 0 1 1 7 4.5 4.5 0 0 1-8 4M8 11q4-1 4-5 0 4 4 5M4 14l2 1m14-1-2 1"/>',
  rocket: '<path d="M7 13Q11 3 21 3q0 10-10 14zM9 9H5l-3 4h5m8 2v4l-4 3v-5m-4 0q-4 0-4 4 4 0 4-4Z"/><circle cx="15.5" cy="8.5" r="1.5"/>',
  star: '<path d="m12 2 3 6.5 7 1-5 5 1.2 7L12 18l-6.2 3.5 1.2-7-5-5 7-1Z"/>',
  pen: '<path d="M4 16 17 3a2.8 2.8 0 0 1 4 4L8 20l-5 1zM15 5l4 4"/>',
  globe: '<circle cx="12" cy="12" r="9.5"/><ellipse cx="12" cy="12" rx="4" ry="9.5"/><path d="M3 12h18"/>',
  shield: '<path d="M12 2 4 5v6q0 7 8 11 8-4 8-11V5Z"/>',
  lightning: '<path d="M14 2 4 14h7l-1 8 10-12h-7z"/>',
  eye: '<path d="M2 12Q12-4 22 12 12 28 2 12Z"/><circle cx="12" cy="12" r="3"/>',
  hide: '<path d="M2 12Q12-4 22 12 12 28 2 12ZM4 4l16 16"/>',
}

// Cache once per symbol and palette. Repeated rows do not need another native
// arrayBufferToBase64 call or a new copy of the SVG path dictionary.
const encoded = new Map<string, string>()

export function iconUri(name: string, color: string, fill: string) {
  const symbol = Object.prototype.hasOwnProperty.call(shapes, name) ? name : 'bot'
  const shape = shapes[symbol]
  const key = symbol + ':' + color + ':' + fill
  const existing = encoded.get(key)
  if (existing) return existing
  const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24" fill="' + fill + '" stroke="' + color + '" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' + shape + '</svg>'
  const bytes = new Uint8Array(svg.length)
  for (let i = 0; i < svg.length; i++) bytes[i] = svg.charCodeAt(i)
  const uri = 'data:image/svg+xml;base64,' + uni.arrayBufferToBase64(bytes.buffer)
  encoded.set(key, uri)
  return uri
}
