import { marked, type Token } from 'marked'

type Span = { text: string; style: string; link?: string }
type Block = {
  kind: string; spans?: Span[]; code?: string; lang?: string; rows?: string[][]
}

// Only emit text nodes. Model HTML, external images and scriptable URL schemes
// must never become executable markup or trigger background requests.
function inline(tokens: Token[], style = ''): Span[] {
  return tokens.flatMap((token): Span[] => {
    if (token.type === 'link' || token.type === 'image') {
      const link = /^https?:\/\//i.test(token.href) ? token.href : undefined
      return [{ text: token.text, style: link ? 'url' : '', link }]
    }
    if (token.type === 'br') return [{ text: '\n', style }]
    if (token.type === 'codespan') return [{ text: token.text, style: 'mono' }]
    if ('tokens' in token && token.tokens) return inline(token.tokens, token.type === 'text' ? style : token.type)
    return [{ text: 'text' in token ? token.text : token.raw, style }]
  })
}
export function blocks(content: string): Block[] {
  try {
    return marked.lexer(content, { gfm: true, breaks: true }).flatMap((token): Block[] => {
      if (token.type === 'space') return []
      if (token.type === 'code') return [{ kind: 'code', code: token.text, lang: token.lang || '代码' }]
      if (token.type === 'table') {
        const rows = [token.header, ...token.rows].map(row => row.map((cell: { text: string }) => cell.text))
        return [{ kind: 'table', rows }]
      }
      if (token.type === 'list') {
        return token.items.map((item: { text: string }, i: number) => ({
          kind: 'bullet', spans: [{ text: token.ordered ? (Number(token.start) + i) + '.  ' : '•  ', style: 'strong' },
            ...inline(marked.Lexer.lexInline(item.text))],
        }))
      }
      if (token.type === 'hr') return [{ kind: 'rule' }]
      if (token.type === 'blockquote') return [{ kind: 'quote', spans: inline(marked.Lexer.lexInline(token.text)) }]
      return [{ kind: token.type === 'heading' ? 'head' : 'paragraph',
        spans: 'tokens' in token && token.tokens ? inline(token.tokens) : [{ text: token.raw, style: '' }] }]
    })
  } catch { return [{ kind: 'paragraph', spans: [{ text: content, style: '' }] }] }
}
