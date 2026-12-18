import type { Spec } from "@json-render/core"
import { z } from "zod"

const key = z
  .string()
  .regex(/^[A-Za-z][A-Za-z0-9_-]{0,39}$/)
  .refine((k) => !(k in Object.prototype))
const dataSchema = z.strictObject({
  columns: z
    .array(z.strictObject({ key, label: z.string().min(1).max(80), unit: z.string().max(24).nullish() }))
    .min(1)
    .max(16),
  rows: z
    .array(
      z.strictObject({
        values: z.record(key, z.union([z.string().max(1000), z.number(), z.null()])),
        citations: z.record(key, z.string().regex(/^cit_[0-9a-f]{12}$/)).optional(),
      }),
    )
    .min(1)
    .max(100),
})
const table = z.strictObject({
  type: z.literal("ComparisonTable"),
  props: z.strictObject({ columns: z.array(key).min(1).max(16) }),
})
const timeline = z.strictObject({
  type: z.literal("Timeline"),
  props: z.strictObject({ x: key, y: key }),
})
const aspectRatio = z.enum(["1/1", "4/3", "16/9"]).nullish()
const plot = z.discriminatedUnion("type", [
  z.strictObject({
    type: z.enum(["BarChart", "LineChart"]),
    props: z.strictObject({ aspectRatio, x: key, y: z.union([key, z.array(key).min(1).max(5)]) }),
  }),
  z.strictObject({
    type: z.literal("ScatterChart"),
    props: z.strictObject({ aspectRatio, x: key, y: key, label: key.nullish() }),
  }),
  z.strictObject({
    type: z.literal("Heatmap"),
    props: z.strictObject({ aspectRatio, x: key, y: key, value: key }),
  }),
])
const group = z.strictObject({
  type: z.enum(["Stack", "Grid"]),
  props: z.strictObject({}),
  children: z.array(key).min(1).max(12),
})
const layout = z.strictObject({
  root: key,
  elements: z.record(key, z.union([table, timeline, plot, group])),
})

export type Data = z.infer<typeof dataSchema>
export type Timeline = z.infer<typeof timeline>
export type Plot = z.infer<typeof plot>
export type Table = z.infer<typeof table>

// Parse before handing anything to json-render, including historical messages.
// No actions, visibility, state bindings, expressions or model-provided styles.
export function parseView(input: unknown, spec: unknown) {
  const data = dataSchema.safeParse(input).data
  const view = layout.safeParse(spec).data
  if (!data || !view || Object.keys(view.elements).length > 12) return
  const keys = new Set(data.columns.map((c) => c.key))
  if (
    keys.size !== data.columns.length ||
    data.rows.some(
      (r) => Object.keys(r.values).length !== keys.size || !Object.keys(r.values).every((k) => keys.has(k)),
    )
  )
    return

  const seen = new Set<string>()
  function valid(id: string, depth: number): boolean {
    const node = view!.elements[id]
    if (!node || seen.has(id) || depth > 4) return false
    seen.add(id)
    if ("children" in node) return node.children.every((child) => valid(child, depth + 1))
    if (node.type === "ComparisonTable") {
      const { columns } = node.props
      return columns.every((k) => keys.has(k)) && new Set(columns).size === columns.length
    }
    const { x, y } = node.props
    const series = Array.isArray(y) ? y : [y]
    const fields = [x, ...series]
    if (node.type === "ScatterChart" && node.props.label != null) fields.push(node.props.label)
    if (node.type === "Heatmap") fields.push(node.props.value)
    if (new Set(fields).size !== fields.length || fields.some((k) => !keys.has(k))) return false
    const { rows, columns } = data!
    if (rows.some((r) => r.values[x] == null)) return false
    if (node.type === "Timeline") return rows.some((r) => r.values[node.props.y] != null)
    if (node.type === "ScatterChart" && rows.some((r) => typeof r.values[x] !== "number")) return false
    if (node.type === "Heatmap") {
      const vertical = node.props.y
      for (const axis of [x, vertical]) {
        if (rows.some((r) => r.values[axis] == null || typeof r.values[axis] !== typeof rows[0].values[axis]))
          return false
      }
      const cells = rows.map((r) => JSON.stringify([r.values[x], r.values[vertical]]))
      if (new Set(cells).size !== rows.length) return false
    }
    const metrics = node.type === "Heatmap" ? [node.props.value] : series
    const units = columns.filter((c) => metrics.includes(c.key)).map((c) => c.unit?.trim() ?? "")
    return (
      new Set(units).size === 1 &&
      metrics.every(
        (k) =>
          rows.some((r) => r.values[k] != null) &&
          rows.every((r) => r.values[k] == null || typeof r.values[k] === "number"),
      )
    )
  }
  if (valid(view.root, 1) && seen.size === Object.keys(view.elements).length) {
    return { data, view: view satisfies Spec }
  }
}
