export const rightPanel = {
  toolbar: "flex h-(--app-toolbar-height) shrink-0 items-center gap-1 overflow-x-auto border-b px-2",
  list: "p-2",
  taskDetail: "min-w-0 break-words text-sm [--text-sm:var(--text-ui)]",
  item: "flex w-full items-start gap-2 rounded-lg px-2 py-2 text-left text-sm hover:bg-muted",
  icon: "mt-0.5 size-4 shrink-0",
  content: "flex min-w-0 flex-1 flex-col gap-1",
  metadata: "text-xs text-muted-foreground",
  tab: (active: boolean) => ({ size: "sm", variant: active ? "secondary" : "ghost" } as const),
}
