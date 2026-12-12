<template>
  <div ref="chartRef" class="offline-map-container" :style="{ width: width, height: height }" />
</template>

<script setup lang="ts">
/**
 * 离线地图组件 — 贵州省行政区划矢量地图
 *
 * 使用 ECharts 渲染真实地理边界的贵州省地图。
 * - 88 个县市区：虚线边框
 * - 9 个地州市：按 prefecture 分组着色
 * - 支持标记点（村庄、学校等）、路线连线、出发点标注
 */
import { ref, onMounted, onUnmounted, watch, nextTick } from 'vue'
import { spreadOverlappingMarkers } from '@/utils/mapMarkers'
import { logger } from '@/utils/logger'
import { chartColor, chartColorPrimary } from '@/utils/chartColors'
import echarts from '@/utils/echarts'

interface Marker {
  lng: number
  lat: number
  name: string
  type: string
  value?: number
}

interface RegionData {
  name: string
  value: number
}

interface RouteLine {
  coords: [number, number][]
  label: string
}

/** 本组件只用到的 GeoJSON 字段（不引入 echarts 内部类型，避免深度依赖） */
interface GeoFeature {
  properties?: { name?: string; prefecture?: string; [key: string]: unknown }
}
interface GeoJson {
  type?: string
  features?: GeoFeature[]
}
/** registerMap 期望的 GeoJSON 载荷类型（从 echarts 类型反推，不写死内部路径） */
type RegisterMapPayload = Parameters<typeof echarts.registerMap>[1]

const props = withDefaults(
  defineProps<{
    width?: string
    height?: string
    markers?: Marker[]
    regionData?: RegionData[]
    routeLines?: RouteLine[]
    originMarker?: { lng: number; lat: number } | null
    viewLevel?: string
    geoJsonData?: object
    /** 定位到指定坐标（搜索结果点击后由父组件传入；只生效一次，之后仍保留用户平移/缩放） */
    focusCoord?: { lng: number; lat: number; zoom?: number } | null
  }>(),
  {
    width: '100%',
    height: '500px',
    markers: () => [],
    regionData: () => [],
    routeLines: () => [],
    originMarker: null,
    viewLevel: 'province',
    geoJsonData: undefined,
    focusCoord: null,
  }
)

const emit = defineEmits<{
  (
    e: 'region-click',
    region: { name: string; lng?: number | null; lat?: number | null; code?: string }
  ): void
  (e: 'marker-click', marker: Marker): void
}>()

const chartRef = ref<HTMLDivElement>()
let chart: echarts.ECharts | null = null
let geoJson: GeoJson | null = null
/** 待生效的一次性定位（消费后清空，避免后续数据更新把视图拉回去） */
let pendingFocus: { lng: number; lat: number; zoom?: number } | null = null

onMounted(async () => {
  if (props.geoJsonData) {
    geoJson = props.geoJsonData as GeoJson
  } else {
    try {
      const module = await import('@/assets/geo/guizhou.json')
      geoJson = module.default || module
    } catch {
      logger.warn('[OfflineMap] 贵州 GeoJSON 加载失败，使用空地图')
      geoJson = { type: 'FeatureCollection', features: [] }
    }
  }

  await nextTick()
  initChart()
})

function initChart() {
  if (!chartRef.value || !geoJson) return

  chart = echarts.init(chartRef.value)
  echarts.registerMap('guizhou', geoJson as RegisterMapPayload)

  renderMap()

  // Click on map regions (counties) — emit with lng/lat
  chart.on('click', 'series', (params: any) => {
    if (params.seriesType === 'scatter' || params.seriesType === 'effectScatter') {
      const marker = props.markers.find((m) => m.name === params.name)
      if (marker) emit('marker-click', marker)
    } else if (params.seriesType === 'map') {
      // 优先从 GeoJSON cp 获取中心点；若无则从点击像素转换
      const cp = params.data?.cp || null
      if (cp && cp[0] != null && cp[1] != null) {
        emit('region-click', { name: params.name, lng: cp[0], lat: cp[1] })
      } else if (chart && params.event) {
        const px = [params.event.offsetX, params.event.offsetY]
        const point = chart.convertFromPixel({ geoIndex: 0 }, px)
        if (point && !isNaN(point[0]) && !isNaN(point[1])) {
          emit('region-click', { name: params.name, lng: point[0], lat: point[1] })
        }
      }
    }
  })
  // Click on map background (not on markers/regions) — emit coordinates
  chart.getZr().on('click', (params: any) => {
    if (params.target) return // skip clicks on series elements (handled above)
    if (!chart) return
    const point = chart.convertFromPixel({ geoIndex: 0 }, [params.offsetX, params.offsetY])
    if (point && !isNaN(point[0]) && !isNaN(point[1])) {
      emit('region-click', { name: '', lng: point[0], lat: point[1] })
    }
  })

  // 缩放/平移结束后按新的缩放级别重绘（防抖，避免拖动过程中反复重建配置）
  chart.on('georoam', handleRoam)

  window.addEventListener('resize', handleResize)
}

function renderMap() {
  if (!chart) return

  const features = geoJson?.features ?? []

  // Build county → prefecture mapping
  const prefList: string[] = []
  const prefSet = new Set<string>()
  const countyPrefMap: Record<string, string> = {}
  features.forEach((f) => {
    const pref = f.properties?.prefecture || ''
    const name = f.properties?.name || ''
    if (pref && !prefSet.has(pref)) {
      prefSet.add(pref)
      prefList.push(pref)
    }
    if (name && pref) countyPrefMap[name] = pref
  })

  // 按 prefecture index 给每个县赋值（用于 series data）
  const mapData = features.map((f) => {
    const pref = f.properties?.prefecture || ''
    const idx = prefList.indexOf(pref)
    return { name: f.properties?.name || '', value: idx >= 0 ? idx : 0 }
  })

  // Scatter markers（坐标重合的标记沿圆环展开，避免互相压住看起来像"少了一个村"）
  const scatterData = spreadOverlappingMarkers(props.markers).map((m) => ({
    name: m.name,
    value: [m.lng, m.lat, m.value || 1],
    itemStyle: { color: getMarkerColor(m.type) },
  }))

  // 地州市配色数组（按 prefList 顺序）
  const prefColors = prefList.map((_, i) => {
    const hues = [120, 45, 210, 350, 280, 190, 50, 260, 30]
    return `hsla(${hues[i] || i * 40}, 35%, 85%, 0.7)`
  })

  // 保留用户当前的平移/缩放：setOption(notMerge=true) 会整体替换配置，
  // 若每次都写死 center/zoom，标记或区域数据一更新（搜索、筛选、路线计算）
  // 视图就会跳回默认位置，看起来像"标记消失了"。
  let viewCenter: [number, number] = [106.71, 26.65]
  let viewZoom = 1.15
  if (pendingFocus) {
    // 一次性定位（搜索结果点击）：消费后清空，后续更新仍保留用户自己的平移/缩放
    viewCenter = [pendingFocus.lng, pendingFocus.lat]
    if (typeof pendingFocus.zoom === 'number' && Number.isFinite(pendingFocus.zoom)) {
      viewZoom = pendingFocus.zoom
    }
    pendingFocus = null
  } else {
    try {
      const current = chart.getOption() as unknown as {
        geo?: Array<{ center?: unknown; zoom?: unknown }>
      }
      const geo = current?.geo?.[0]
      const center = geo?.center
      if (Array.isArray(center) && center.length >= 2) {
        viewCenter = [Number(center[0]), Number(center[1])]
      }
      const zoom = geo?.zoom
      if (typeof zoom === 'number' && Number.isFinite(zoom)) {
        viewZoom = zoom
      }
    } catch {
      // 首次渲染没有既有 option，用默认值
    }
  }

  const style = styleForZoom(viewZoom)

  const option: echarts.EChartsCoreOption = {
    tooltip: {
      trigger: 'item',
      formatter: (params: any) => {
        if (params.seriesType === 'scatter' || params.seriesType === 'effectScatter') {
          const pref = countyPrefMap[params.name] || ''
          const prefLabel = pref ? ` (${pref})` : ''
          return `${params.name}${prefLabel}<br/>类型: 标记点`
        }
        const pref = countyPrefMap[params.name] || ''
        const prefLabel = pref ? `【${pref}】` : ''
        return `${prefLabel}${params.name}`
      },
    },
    visualMap: {
      min: 0,
      max: prefList.length - 1,
      show: false,
      inRange: { color: prefColors },
    },
    geo: {
      map: 'guizhou',
      roam: true,
      zoom: viewZoom,
      center: viewCenter,
      aspectScale: 0.85,
      label: {
        show: true,
        fontSize: style.labelFontSize,
        color: '#555',
      },
      emphasis: {
        focus: 'self',
        label: { show: true, fontSize: style.emphasisLabelSize, fontWeight: 'bold', color: '#222' },
        itemStyle: {
          areaColor: '#ffe082',
          borderColor: '#e65100',
          borderWidth: style.emphasisBorderWidth,
        },
      },
      itemStyle: {
        borderColor: '#999',
        borderWidth: style.borderWidth,
        borderType: style.borderType,
        areaColor: '#f8f8f8',
      },
    },
    series: [
      // 县市区层
      {
        name: '帮扶统计',
        type: 'map',
        geoIndex: 0,
        data: props.regionData.length > 0 ? props.regionData : mapData,
        label: { show: false },
      },
      // 标记点
      {
        name: '标记点',
        type: 'scatter',
        coordinateSystem: 'geo',
        data: scatterData,
        symbolSize: (val: any) => Math.min(Math.max((val[2] || 1) * 8, 6), 20) * style.symbolScale,
        label: {
          show: true,
          position: 'right',
          fontSize: style.markerLabelSize,
          color: '#333',
          formatter: (p: any) => p.name,
        },
      },
      // 路线线段
      ...(props.routeLines || []).map((line, i) => ({
        name: `路线-${i}`,
        type: 'lines',
        coordinateSystem: 'geo',
        polyline: false,
        data: [{ coords: line.coords }],
        lineStyle: {
          color: chartColor('warning'),
          width: style.lineWidth,
          type: 'dashed' as const,
          opacity: 0.7,
        },
        effect: {
          show: true,
          period: 6,
          trailLength: 0.3,
          symbol: 'arrow',
          symbolSize: 6,
        },
        label: {
          show: true,
          position: 'middle' as const,
          fontSize: style.routeLabelSize,
          color: chartColor('warning'),
          formatter: (_p: any) => line.label,
        },
      })),
      // 出发点标记
      ...(props.originMarker
        ? [
            {
              name: '出发点',
              type: 'effectScatter',
              coordinateSystem: 'geo',
              data: [
                {
                  name: '出发点',
                  value: [props.originMarker.lng, props.originMarker.lat, 1],
                },
              ],
              symbolSize: 16,
              symbol: 'pin',
              itemStyle: { color: chartColor('danger') },
              label: {
                show: true,
                position: 'top' as const,
                fontSize: 12,
                fontWeight: 'bold' as const,
                color: chartColor('danger'),
                formatter: '出发点',
              },
            },
          ]
        : []),
    ],
  }

  chart.setOption(option, true)
}

/**
 * 缩放自适应样式：线宽 / 边界 / 注记随当前缩放级别变化。
 *
 * ECharts 的 geo 边框与注记字号单位是屏幕像素，**不会**随地图缩放自动放大，
 * 于是放大到县/乡镇级时 0.5px 虚线与 8px 县名会显得又细又小。
 * 这里按 sqrt(zoom) 亚线性放大（避免高倍时过粗过大），并夹在合理区间内。
 */
function styleForZoom(zoom: number) {
  const k = Math.min(Math.max(zoom, 0.6), 8)
  const root = Math.sqrt(k)
  return {
    borderWidth: Number(Math.min(Math.max(0.5 * root, 0.5), 1.8).toFixed(2)),
    // 放大到一定程度后虚线在屏幕上会碎成点，改实线更清晰
    borderType: (k >= 2.5 ? 'solid' : 'dashed') as 'solid' | 'dashed',
    labelFontSize: Math.round(Math.min(Math.max(8 * root, 8), 15)),
    emphasisBorderWidth: Number(Math.min(Math.max(2 * root, 2), 3.5).toFixed(2)),
    emphasisLabelSize: Math.round(Math.min(Math.max(13 * root, 13), 18)),
    markerLabelSize: Math.round(Math.min(Math.max(10 * root, 9), 14)),
    symbolScale: Number(Math.min(Math.max(root, 0.9), 1.6).toFixed(2)),
    lineWidth: Number(Math.min(Math.max(2 * root, 1.5), 4).toFixed(2)),
    routeLabelSize: Math.round(Math.min(Math.max(11 * root, 10), 15)),
  }
}

function getMarkerColor(type: string): string {
  // canvas 无法解析 var()，运行时取 tokens.scss 语义色计算值
  const colorMap: Record<string, string> = {
    village: chartColorPrimary(),
    school: chartColor('success'),
    project: chartColor('warning'),
    hospital: chartColor('danger'),
    default: chartColor('info'),
  }
  return colorMap[type] || colorMap.default
}

function handleResize() {
  chart?.resize()
}

let roamTimer: ReturnType<typeof setTimeout> | null = null
function handleRoam() {
  if (roamTimer) clearTimeout(roamTimer)
  roamTimer = setTimeout(() => {
    roamTimer = null
    renderMap()
  }, 180)
}

watch(
  () => props.focusCoord,
  (coord) => {
    if (!coord) return
    // 先记下定位，图表尚未初始化时由首次 renderMap 生效（避免"点搜索没反应"）
    pendingFocus = { lng: coord.lng, lat: coord.lat, zoom: coord.zoom }
    if (chart) renderMap()
  },
  { deep: true }
)

watch(
  () => [props.markers, props.regionData, props.routeLines, props.originMarker, props.geoJsonData],
  async () => {
    if (props.geoJsonData && props.geoJsonData !== geoJson) {
      geoJson = props.geoJsonData as GeoJson
      echarts.registerMap('guizhou', geoJson as RegisterMapPayload)
    }
    await nextTick()
    renderMap()
  },
  { deep: true }
)

onUnmounted(() => {
  window.removeEventListener('resize', handleResize)
  if (roamTimer) {
    clearTimeout(roamTimer)
    roamTimer = null
  }
  chart?.dispose()
  chart = null
})
</script>

<style scoped>
.offline-map-container {
  min-height: 400px;
  border: 1px solid var(--color-border-light);
  border-radius: 4px;
  background: #fafafa;
}
</style>
