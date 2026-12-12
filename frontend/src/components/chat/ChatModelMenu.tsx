import { ChevronDown } from "lucide-react"

import { Button } from "@/components/ui/Button"
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuLabel, DropdownMenuRadioGroup,
  DropdownMenuRadioItem, DropdownMenuSeparator, DropdownMenuTrigger,
} from "@/components/ui/DropdownMenu"
import type { ChatModelConfig } from "@/types/agent"

function effortLabel(value: string) {
  return value === "default" ? "默认思考" : value
}

function modelKey(model: ChatModelConfig) {
  return `${model.credential_id}:${model.model}`
}

export function ChatModelMenu({
  models = [], current, efforts, effort, disabled, onModelChange, onEffortChange,
}: {
  models?: ChatModelConfig[]
  current?: ChatModelConfig | null
  efforts: string[]
  effort: string
  disabled?: boolean
  onModelChange: (key: string) => void
  onEffortChange: (value: string) => void
}) {
  const selected = current ? modelKey(current) : ""
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="ghost" size="sm" type="button" disabled={disabled || !models.length}
          className="min-w-0 max-w-full shrink">
          <span className="max-w-56 truncate">{current?.model || "选择模型"}</span>
          {efforts.length > 0 && <span className="ml-1 shrink-0 border-l pl-2 text-muted-foreground">{effortLabel(effort)}</span>}
          <ChevronDown />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent side="top" align="start" className="w-72 max-w-[calc(100vw-2rem)]">
        <DropdownMenuLabel>模型</DropdownMenuLabel>
        <DropdownMenuRadioGroup value={selected} aria-label="模型"
          onValueChange={(key) => { if (key !== selected) onModelChange(key) }}
          className="max-h-[35vh] overflow-y-auto">
          {models.map((model) => (
            <DropdownMenuRadioItem key={modelKey(model)} value={modelKey(model)} textValue={model.model}>
              <span className="min-w-0 break-all">{model.model}</span>
              <span className="ml-auto shrink-0 text-muted-foreground">{model.type.replace(/_credential$/, "")}</span>
            </DropdownMenuRadioItem>
          ))}
        </DropdownMenuRadioGroup>
        {efforts.length > 0 && <>
          <DropdownMenuSeparator />
          <DropdownMenuLabel>思考强度</DropdownMenuLabel>
          <DropdownMenuRadioGroup value={effort} aria-label="思考强度"
            onValueChange={(value) => { if (value !== effort) onEffortChange(value) }}>
            {["default", ...efforts].map((value) => (
              <DropdownMenuRadioItem key={value} value={value}>
                {effortLabel(value)}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </>}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
