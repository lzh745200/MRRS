/**
 * mapMarkers.ts 测试：标记去重叠（蜘蛛化）
 */
import { describe, it, expect } from 'vitest'
import {
  spreadOverlappingMarkers,
  metersBetween,
  DEFAULT_OVERLAP_METERS,
  type SpreadableMarker,
} from '@/utils/mapMarkers'

const base: SpreadableMarker = { id: 1, name: '新龙村', lng: 107.4033, lat: 26.0674 }

describe('metersBetween', () => {
  it('同一点距离为 0', () => {
    expect(metersBetween(base, { ...base })).toBe(0)
  })

  it('纬度 0.001° 约 110m', () => {
    const d = metersBetween(base, { lng: base.lng, lat: base.lat + 0.001 })
    expect(d).toBeGreaterThan(100)
    expect(d).toBeLessThan(120)
  })
})

describe('spreadOverlappingMarkers', () => {
  it('空数组与单标记原样返回且不修改入参', () => {
    expect(spreadOverlappingMarkers([])).toEqual([])
    const input = [base]
    const one = spreadOverlappingMarkers(input)
    expect(one).toEqual([base])
    expect(input).toEqual([base])
  })

  it('不重叠的标记坐标不变', () => {
    const far: SpreadableMarker = { id: 2, name: '朵罗村', lng: 107.5, lat: 26.2 }
    const out = spreadOverlappingMarkers([base, far])
    expect(out[0]).toEqual(base)
    expect(out[1]).toEqual(far)
  })

  it('完全重合的两个标记被展开且都落在阈值半径内', () => {
    const same: SpreadableMarker = { id: 2, name: '朵罗村', lng: base.lng, lat: base.lat }
    const out = spreadOverlappingMarkers([base, same])
    expect(metersBetween(out[0], out[1])).toBeGreaterThan(1)
    for (const m of out) {
      expect(metersBetween(m, base)).toBeLessThanOrEqual(DEFAULT_OVERLAP_METERS + 1)
    }
    // 原对象不被修改
    expect(base.lng).toBe(107.4033)
  })

  it('输出顺序与入参一致，且保留 id/name', () => {
    const same: SpreadableMarker = { id: 2, name: '朵罗村', lng: base.lng, lat: base.lat }
    const out = spreadOverlappingMarkers([base, same])
    expect(out.map((m) => m.id)).toEqual([1, 2])
    expect(out.map((m) => m.name)).toEqual(['新龙村', '朵罗村'])
  })

  it('结果确定：同样输入两次结果一致', () => {
    const markers: SpreadableMarker[] = [
      { id: 3, name: '丙村', lng: 107.4, lat: 26.07 },
      { id: 1, name: '甲村', lng: 107.4, lat: 26.07 },
      { id: 2, name: '乙村', lng: 107.4, lat: 26.07 },
    ]
    const a = spreadOverlappingMarkers(markers)
    const b = spreadOverlappingMarkers(markers)
    expect(a).toEqual(b)
  })

  it('无 id/名称时按原始顺序稳定排序', () => {
    const markers: SpreadableMarker[] = [
      { lng: 107.4, lat: 26.07 },
      { lng: 107.4, lat: 26.07 },
    ]
    const a = spreadOverlappingMarkers(markers)
    const b = spreadOverlappingMarkers(markers)
    expect(a).toEqual(b)
    // 两个重合标记被展开到不同位置（两点距离 > 1m）
    expect(metersBetween(a[0], a[1])).toBeGreaterThan(1)
  })

  it('超过一圈（>8 个重合标记）时进入第二圈', () => {
    const markers: SpreadableMarker[] = Array.from({ length: 10 }, (_, i) => ({
      id: i + 1,
      name: `村${i + 1}`,
      lng: 107.4,
      lat: 26.07,
    }))
    const out = spreadOverlappingMarkers(markers)
    const distances = out.map((m) => metersBetween(m, { lng: 107.4, lat: 26.07 }))
    expect(Math.max(...distances)).toBeGreaterThan(DEFAULT_OVERLAP_METERS)
    expect(Math.max(...distances)).toBeLessThanOrEqual(DEFAULT_OVERLAP_METERS * 2 + 1)
    // 10 个点两两不重合
    for (let i = 0; i < out.length; i += 1) {
      for (let j = i + 1; j < out.length; j += 1) {
        expect(metersBetween(out[i], out[j])).toBeGreaterThan(1)
      }
    }
  })

  it('自定义阈值生效', () => {
    const near: SpreadableMarker = { id: 2, name: '近村', lng: base.lng + 0.0002, lat: base.lat }
    const strict = spreadOverlappingMarkers([base, near], 5)
    expect(strict[0]).toEqual(base)
    expect(strict[1]).toEqual(near)
    const loose = spreadOverlappingMarkers([base, near], 100)
    expect(loose[0]).not.toEqual(base)
  })
})
