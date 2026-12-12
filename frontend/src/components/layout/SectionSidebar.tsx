import { PanelLeftClose, PanelLeftOpen } from "lucide-react"
import type { ReactNode } from "react"

import { Button } from "@/components/ui/Button"
import { SidebarHeader } from "@/components/ui/Sidebar"

type SidebarAction = { name: string; onToggle: () => void }

export function SectionSidebar({ open, children, width = "w-(--sidebar-width)" }: {
  open: boolean
  children: ReactNode
  width?: "w-(--sidebar-width)" | "w-(--chat-sidebar-width)"
}) {
  // 保留分组和滚动位置，收起时阻止键盘焦点进入隐藏区域。
  return <div
    aria-hidden={!open}
    inert={!open}
    className={`h-full shrink-0 overflow-hidden transition-[width,opacity] duration-(--motion-duration-normal) ease-(--motion-ease-standard) motion-reduce:transition-none ${open ? width : "w-0 opacity-0"}`}
  >
    {children}
  </div>
}

export function SectionSidebarHeader({ name, onToggle, title = name }: SidebarAction & { title?: string }) {
  return <SidebarHeader className="h-(--app-toolbar-height) flex-row items-center justify-between pl-4 pr-2 font-semibold tracking-tight">
    {title}
    <Button variant="ghost" size="icon-sm" aria-label={`收起${name}侧栏`} aria-expanded onClick={onToggle}><PanelLeftClose /></Button>
  </SidebarHeader>
}

export function ExpandSidebar({ name, onToggle }: SidebarAction) {
  return <div className="absolute left-2 top-0 z-10 flex h-(--app-toolbar-height) items-center">
    <Button variant="ghost" size="icon-sm" aria-label={`展开${name}侧栏`} aria-expanded={false} onClick={onToggle}><PanelLeftOpen /></Button>
  </div>
}
