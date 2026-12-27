interface Uni {
  setAppTheme(options: { theme: 'auto' | 'dark' | 'light' }): void
  request(options: Omit<UniNamespace.RequestOptions, 'method'> & {
    method: 'GET' | 'POST' | 'PUT' | 'PATCH' | 'DELETE'
  }): UniNamespace.RequestTask
}

declare namespace UniNamespace {
  interface RequestTask {
    onChunkReceived(listener: (chunk: { data: ArrayBuffer }) => void): number
    onHeadersReceived(listener: (response: { statusCode: number }) => void): number
  }
}
