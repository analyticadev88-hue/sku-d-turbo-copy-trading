'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { RefreshCw, Search } from 'lucide-react'
import { getBrowserSupabase } from '@/lib/supabase'

type LogResponse = {
  file?: string
  files?: string[]
  lines?: string[]
  truncated?: boolean
  error?: string
}

function lineTone(line: string) {
  if (line.includes(' ERROR ') || line.includes('CRITICAL')) return 'text-primary'
  if (line.includes(' WARNING ')) return 'text-amber-300'
  if (line.includes('Delivery ') || line.includes('now has funds') || line.includes('is ready to copy')) return 'text-[#4bb543]'
  return 'text-white/65'
}

export function AdminLogs() {
  const [file, setFile] = useState('current')
  const [files, setFiles] = useState<string[]>(['current'])
  const [query, setQuery] = useState('')
  const [lines, setLines] = useState<string[] | null>(null)
  const [truncated, setTruncated] = useState(false)
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const load = useCallback(async (selectedFile: string, contains: string) => {
    setLoading(true)
    setLoadError(null)
    try {
      const { data: sessionData } = await getBrowserSupabase().auth.getSession()
      const accessToken = sessionData.session?.access_token
      if (!accessToken) throw new Error('Sign in to continue.')
      const params = new URLSearchParams()
      params.set('file', selectedFile)
      if (contains) params.set('contains', contains)
      params.set('lines', '400')
      const response = await fetch(`/api/admin/logs?${params.toString()}`, {
        headers: { 'x-supabase-access-token': accessToken },
        cache: 'no-store',
      })
      const result = await response.json() as LogResponse
      if (!response.ok) throw new Error(result.error ?? 'Could not load the log.')
      setLines(Array.isArray(result.lines) ? result.lines : [])
      setFiles(Array.isArray(result.files) && result.files.length > 0 ? result.files : ['current'])
      setTruncated(Boolean(result.truncated))
      window.setTimeout(() => bottomRef.current?.scrollIntoView({ block: 'end' }), 50)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Could not load the log.')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load('current', '')
    return () => { if (debounceRef.current) clearTimeout(debounceRef.current) }
  }, [load])

  function handleFileChange(value: string) {
    setFile(value)
    void load(value, query.trim())
  }

  function handleQueryChange(value: string) {
    setQuery(value)
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => void load(file, value.trim()), 400)
  }

  return (
    <section className="mx-auto max-w-3xl">
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-[10px] font-extrabold uppercase tracking-[0.2em] text-muted-foreground">
            Bridge logs
          </p>
          <h1 className="mt-2 text-xl font-extrabold tracking-normal">Logs</h1>
          <p className="mt-1 text-sm text-white/55">
            The bridge log, readable from here. Search a login, &quot;Delivery&quot;, &quot;paused&quot;, or &quot;error&quot;.
          </p>
        </div>
        <button
          type="button"
          onClick={() => void load(file, query.trim())}
          disabled={loading}
          aria-label="Refresh log"
          className="inline-flex min-h-10 shrink-0 items-center gap-2 rounded-md border border-white/15 px-3 text-xs font-extrabold text-white transition-colors hover:border-primary/50 hover:text-primary disabled:cursor-wait disabled:opacity-50"
        >
          <RefreshCw className={`size-4 ${loading ? 'animate-spin' : ''}`} aria-hidden="true" />
          Refresh
        </button>
      </div>

      <div className="mt-5 flex flex-col gap-2 sm:flex-row">
        <select
          value={file}
          onChange={(event) => handleFileChange(event.target.value)}
          aria-label="Log file"
          className="min-h-11 rounded-md border border-white/15 bg-[#111114] px-3 text-sm text-white outline-none focus-visible:border-primary"
        >
          {files.map((item) => (
            <option key={item} value={item}>
              {item === 'current' ? 'Today (live)' : item}
            </option>
          ))}
        </select>
        <div className="relative flex-1">
          <Search className="pointer-events-none absolute left-3 top-1/2 size-4 -translate-y-1/2 text-white/40" aria-hidden="true" />
          <input
            type="search"
            value={query}
            onChange={(event) => handleQueryChange(event.target.value)}
            placeholder="Filter lines (login, Delivery, paused, error…)"
            aria-label="Filter log lines"
            className="min-h-11 w-full rounded-md border border-white/15 bg-[#111114] pl-9 pr-3 text-sm text-white outline-none placeholder:text-white/35 focus-visible:border-primary focus-visible:ring-3 focus-visible:ring-ring/50"
          />
        </div>
      </div>

      {loadError && (
        <p role="alert" className="mt-4 rounded-xl border border-primary/40 bg-[#111114] p-4 text-sm text-primary">
          {loadError}
        </p>
      )}

      {lines && (
        <div className="mt-4 rounded-xl border border-white/15 bg-[#0b0b0d] p-3">
          {truncated && (
            <p className="mb-2 text-[10px] text-white/40">
              Large log — showing the most recent part of the file.
            </p>
          )}
          {lines.length === 0 ? (
            <p className="p-2 text-sm text-white/50">No lines match.</p>
          ) : (
            <div className="max-h-[60vh] overflow-y-auto">
              {lines.map((line, index) => (
                <p key={index} className={`whitespace-pre-wrap break-all font-mono text-[11px] leading-relaxed ${lineTone(line)}`}>
                  {line}
                </p>
              ))}
              <div ref={bottomRef} />
            </div>
          )}
        </div>
      )}

      {!lines && !loadError && <p className="mt-6 text-sm text-white/50">Loading log…</p>}
    </section>
  )
}
