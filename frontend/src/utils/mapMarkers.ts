/**
 * 地图标记去重叠（蜘蛛化）工具。
 *
 * 背景：多个帮扶村可能落在同一坐标（例如批量导入时都填了乡镇/县中心），
 * 标记会完全重叠，视觉上像"少了一个村"，也点不到被压住的那个。
 * 这里把间距小于阈值的标记沿同心圆环展开，保证**每个标记都可见、可点、可识别**。
 *
 * 约束：
 * - 只改渲染用坐标，不改业务数据；偏移量 ≤ 阈值量级（默认 45m/环）；
 * - 确定性：同样输入永远同样输出（按 id → 名称 → 原始顺序稳定排序）；
 * - 不重叠的标记原样返回。
 */

export interface SpreadableMarker {
  lng: number
  lat: number
  id?: number | string
  name?: string
}

/** 判定"重叠"的距离阈值（米） */
export const DEFAULT_OVERLAP_METERS = 45
/** 每圈最多放几个标记 */
const PER_RING = 8

const EARTH_LAT_M = 110540
const EARTH_LON_M = 111320

/** 两点间近似平面距离（米） */
export function metersBetween(
  a: { lng: number; lat: number },
  b: { lng: number; lat: number }
): number {
  const midLat = ((a.lat + b.lat) / 2) * (Math.PI / 180)
  const dx = (a.lng - b.lng) * EARTH_LON_M * Math.cos(midLat)
  const dy = (a.lat - b.lat) * EARTH_LAT_M
  return Math.hypot(dx, dy)
}

/**
 * 把互相重叠的标记沿圆环展开。
 *
 * @param markers 原始标记（不会被修改）
 * @param thresholdMeters 判定重叠的距离阈值
 * @returns 与入参等长、顺序一致的新数组；重叠簇内的标记坐标已偏移
 */
export function spreadOverlappingMarkers<T extends SpreadableMarker>(
  markers: T[],
  thresholdMeters: number = DEFAULT_OVERLAP_METERS
): T[] {
  if (markers.length < 2) return markers.slice()

  // 稳定排序：id → 名称 → 原始下标，保证多次渲染结果一致
  const ordered = markers
    .map((marker, index) => ({ marker, index }))
    .sort((a, b) => {
      const ka = String(a.marker.id ?? a.marker.name ?? '')
      const kb = String(b.marker.id ?? b.marker.name ?? '')
      if (ka < kb) return -1
      if (ka > kb) return 1
      return a.index - b.index
    })

  // 以"首个成员坐标"为簇中心（不随成员增加漂移，避免判定抖动）
  const clusters: Array<{
    center: { lng: number; lat: number }
    items: Array<{ marker: T; index: number }>
  }> = []
  for (const entry of ordered) {
    const hit = clusters.find(
      (cluster) => metersBetween(cluster.center, entry.marker) <= thresholdMeters
    )
    if (hit) {
      hit.items.push(entry)
    } else {
      clusters.push({
        center: { lng: entry.marker.lng, lat: entry.marker.lat },
        items: [entry],
      })
    }
  }

  const result = markers.slice()
  for (const cluster of clusters) {
    if (cluster.items.length < 2) continue
    const { center, items } = cluster
    const latDegPerMeter = 1 / EARTH_LAT_M
    const lonDegPerMeter = 1 / (EARTH_LON_M * Math.cos((center.lat * Math.PI) / 180))
    items.forEach((entry, idx) => {
      const ring = Math.floor(idx / PER_RING)
      const ringStart = ring * PER_RING
      const countInRing = Math.min(PER_RING, items.length - ringStart)
      const posInRing = idx - ringStart
      const radiusMeters = thresholdMeters * (ring + 1)
      const angle = -Math.PI / 2 + (2 * Math.PI * posInRing) / countInRing
      result[entry.index] = {
        ...entry.marker,
        lng: center.lng + Math.cos(angle) * radiusMeters * lonDegPerMeter,
        lat: center.lat + Math.sin(angle) * radiusMeters * latDegPerMeter,
      }
    })
  }
  return result
}
