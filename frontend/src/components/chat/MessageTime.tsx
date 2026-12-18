import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/Tooltip"

const messageDateTime = new Intl.DateTimeFormat("zh-CN", {
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hourCycle: "h23",
})

export function MessageTime({ timestamp, label }: {
  timestamp?: string | null
  label: "发送于" | "完成于" | "调用于"
}) {
  if (!timestamp) return null
  const date = new Date(timestamp)
  if (Number.isNaN(date.getTime())) return null
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <time className="whitespace-nowrap tabular-nums text-muted-foreground" dateTime={date.toISOString()}>
          {messageDateTime.format(date)}
        </time>
      </TooltipTrigger>
      <TooltipContent>{label} {date.toLocaleString("zh-CN")}</TooltipContent>
    </Tooltip>
  )
}
