export type StreamEvent = Record<string, unknown> & { type: string }

// Buffer bytes up to a line boundary before decoding. A chunk can split a Chinese
// character, a CRLF pair, or a JSON document. No browser TextDecoder is required.
export function eventDecoder(receive: (event: StreamEvent) => void) {
  let bytes: number[] = []
  const lines: string[] = []
  let name = ''
  function dispatch() {
    if (lines.length) {
      const value = JSON.parse(lines.join('\n'))
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        receive({ type: name, ...value })
      }
    }
    lines.length = 0
    name = ''
  }
  function line() {
    if (!bytes.length) return dispatch()
    let raw = ''
    for (const byte of bytes) {
      raw += byte < 128 && byte !== 37 ? String.fromCharCode(byte) : '%' + byte.toString(16).padStart(2, '0')
    }
    bytes = []
    const text = decodeURIComponent(raw)
    if (text.startsWith('data:')) lines.push(text.slice(5).replace(/^ /, ''))
    if (text.startsWith('event:')) name = text.slice(6).trim()
  }
  let cr = false
  return {
    push(chunk: Uint8Array) {
      for (const byte of chunk) {
        if (byte === 13 || byte === 10) {
          if (byte !== 10 || !cr) line()
          cr = byte === 13
        } else {
          cr = false
          bytes.push(byte)
        }
      }
    },
    finish() {
      if (bytes.length) line()
      dispatch()
    },
  }
}
