import { createContext, useContext, useState } from "react"
import { Button } from "@/components/ui/Button"
import { Checkbox } from "@/components/ui/Checkbox"
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/Dialog"
import { getResultText, parseInput } from "@/components/chat/toolRenderers/shared"
import type { ExternalPaperCandidate } from "@/types/business"
import type { ToolCallWithResult, ToolRenderer } from "./types"

type Candidate = ExternalPaperCandidate & { candidate_token?: string; group?: string; reason?: string }
type Discovery = {
  papers: Candidate[]
  failedSources: string[]
  searchedSources: string[]
  total?: number
  summary?: string
  sourceErrors?: Record<string, string>
}
const sourceNames: Record<string, string> = { openalex: "OpenAlex", semantic_scholar: "Semantic Scholar", crossref: "Crossref" }
export type ImportSelection = (tokens: string[]) => Promise<void>
export const DiscoveryImportContext = createContext<ImportSelection | null>(null)
export const RegisterImportContext = createContext<((session: string, handler: ImportSelection) => () => void) | null>(null)

function sourceLabels(value: unknown, errors?: Record<string, string>): string[] {
  if (!Array.isArray(value)) return []
  return value.filter((source) => typeof source === "string" && Object.hasOwn(sourceNames, source)).map((source) => {
    const name = sourceNames[source]
    if (!errors) return name
    if (errors[source] === "timeout") return `${name} 响应超时`
    if (errors[source] === "rate_limited") return `${name} 请求过于频繁`
    return `${name} 暂不可用`
  })
}

export function candidatesOf(pair: ToolCallWithResult): Discovery | null {
  try {
    // Earlier sessions stored the complete list in the text output.
    const data = pair.result?.metadata?.discovery ?? JSON.parse(getResultText(pair.result))
    if (!data || !Array.isArray(data.papers)) return null
    const papers = data.papers.filter((item: Candidate) =>
      item && typeof item.source_id === "string" && typeof item.title === "string")
    if (data.papers.length && !papers.length) return null
    return {
      papers,
      total: typeof data.total === "number" ? data.total : undefined,
      summary: typeof data.summary === "string" ? data.summary : undefined,
      failedSources: sourceLabels(data.failed_sources, data.source_errors ?? {}),
      searchedSources: sourceLabels(data.searched_sources),
      sourceErrors: data.source_errors,
    }
  } catch {
    return null
  }
}

function BookDetails({ item }: { item: Candidate }) {
  const citationSource = item.citation_source && sourceNames[item.citation_source]
  const info = [
    item.year, item.venue,
    item.cited_by_count != null && `被引 ${item.cited_by_count} 次${citationSource ? `（${citationSource}）` : ""}`,
    item.sources?.map((name) => sourceNames[name] ?? name).join("、"),
  ].filter(Boolean)
  return <div className="min-w-0 flex-1 space-y-1 break-words">
    <div className="font-medium">{item.title}</div>
    {!!item.authors?.length && <p className="truncate">{item.authors.join("、")}</p>}
    <p className="text-muted-foreground">{info.join(" · ")}</p>
    {item.reason && <p>{item.reason}</p>}
    {item.abstract && <details>
      <summary className="w-fit cursor-pointer text-muted-foreground">摘要</summary>
      <p className="pt-2">{item.abstract}</p>
    </details>}
    <div className="flex flex-wrap gap-x-3">
      {item.doi ? <a className="underline" href={`https://doi.org/${item.doi}`} target="_blank" rel="noopener noreferrer">DOI {item.doi}</a> : <span>暂无可导入标识符</span>}
      {item.pdf_url?.startsWith("https://") && <a className="underline" href={item.pdf_url} target="_blank" rel="noopener noreferrer">PDF</a>}
      {item.url?.startsWith("https://") && <a className="underline" href={item.url} target="_blank" rel="noopener noreferrer">来源</a>}
    </div>
  </div>
}

function DiscoveryResults({ pair }: { pair: ToolCallWithResult }) {
  const data = candidatesOf(pair)
  const onImport = useContext(DiscoveryImportContext)
  const [selected, setSelected] = useState<string[]>([])
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState("")
  if (pair.result?.state === "running") return <p role="status">正在检索文献…</p>
  if (pair.result?.state === "interrupted") return <p>已停止检索</p>
  if (pair.result?.state === "error") return <p role="alert" className="text-destructive">检索未完成，请重新检索</p>
  if (!data) return <p role="alert" className="text-destructive">未收到文献列表，请重新检索</p>
  const { papers: candidates, failedSources } = data
  const groups = new Map<string, Candidate[]>()
  for (const paper of candidates) {
    const group = paper.group ?? ""
    groups.set(group, [...(groups.get(group) ?? []), paper])
  }
  const tokens = candidates.flatMap(item => item.candidate_token && selected.includes(item.source_id) ? [item.candidate_token] : [])
  return <div className="space-y-3 py-2">
    {data.total != null && <p>找到 {data.total} 篇文献 · 推荐 {candidates.length} 篇</p>}
    {data.summary && <p>{data.summary}</p>}
    {data.searchedSources.length > 0 && <p className="text-muted-foreground">已检索 {data.searchedSources.join("、")}</p>}
    {failedSources.length > 0 && <p className="text-muted-foreground">{failedSources.join("，")}。可稍后重试。</p>}
    {!candidates.length && <p>没有找到符合条件的文献</p>}
    <div className="max-h-[55vh] space-y-4 overflow-y-auto">
    {Array.from(groups, ([group, items]) => <section key={group}>
      {group && <h4 className="font-medium">{group}</h4>}
      <div className="divide-y border-y">{items.map(item => {
        const checked = selected.includes(item.source_id)
        return <div key={item.source_id} className="flex gap-3 py-3">
          <Checkbox
            aria-label={item.title}
            className="mt-1"
            disabled={!item.candidate_token || !onImport || (!checked && selected.length >= 10)}
            checked={checked}
            onCheckedChange={(next) => setSelected(before => next === true
              ? [...before, item.source_id] : before.filter(id => id !== item.source_id))}
          />
          <BookDetails item={item} />
        </div>
      })}</div>
    </section>)}
    </div>
    {selected.length === 10 && <p>每次最多选择 10 篇文献</p>}
    {onImport && candidates.length > 0 && <Button size="sm" disabled={!tokens.length} onClick={() => setConfirm(true)}>选择入库（{tokens.length}）</Button>}
    <Dialog open={confirm} onOpenChange={setConfirm}><DialogContent className="sm:max-w-md">
      <DialogHeader><DialogTitle>导入所选文献</DialogTitle><DialogDescription>Agent 将按已选标识符批量入库，结果显示在入库队列。</DialogDescription></DialogHeader>
      <p>已选 {tokens.length} 篇文献</p>
      {error && <p role="alert" className="text-destructive">{error}</p>}
      <DialogFooter><Button variant="outline" onClick={() => setConfirm(false)}>取消</Button><Button disabled={busy || !onImport} onClick={async () => { if (!onImport) return; setBusy(true); setError(""); try { await onImport(tokens); setConfirm(false) } catch (cause) { setError(cause instanceof Error ? cause.message : "授权失败") } finally { setBusy(false) } }}>确认导入</Button></DialogFooter>
    </DialogContent></Dialog>
  </div>
}

function SourceDetails({ pair }: { pair: ToolCallWithResult }) {
  const { query } = parseInput(pair.call.input)
  const data = candidatesOf(pair)
  const error = data?.sourceErrors?.[pair.call.name.slice(7)]
  return <div className="space-y-2 py-2">
    {typeof query === "string" && <p className="font-medium">{query}</p>}
    {pair.result?.state === "error" && <p>{error === "rate_limited" ? "请求受限" : error === "timeout" ? "响应超时" : "检索失败"}</p>}
    {data?.papers.map(paper => <div className="py-1" key={paper.source_id}><BookDetails item={paper} /></div>)}
  </div>
}

export const SourceRenderer: ToolRenderer = {
  renderHeader: pair => <span>{sourceNames[pair.call.name.slice(7)]}</span>,
  renderBody: pair => <SourceDetails pair={pair} />,
}

export const PaperDiscoveryRenderer: ToolRenderer = {
  renderHeader: (pair) => {
    const name = pair.call.name === "create_reading_list" ? "生成推荐文献列表"
      : pair.call.name === "discover_papers" ? "在线检索文献" : "深度文献检索"
    const data = pair.result?.state === "success" && candidatesOf(pair)
    return <span>{name}{data ? ` · ${data.papers.length} 篇` : ""}</span>
  },
  renderBody: pair => pair.result ? <DiscoveryResults pair={pair} /> : null,
}
