import { describe, it, expect, vi, beforeEach } from 'vitest'

const { mockGet, mockPost, mockDel } = vi.hoisted(() => ({
  mockGet: vi.fn(),
  mockPost: vi.fn(),
  mockDel: vi.fn(),
}))

vi.mock('@/api/request', () => ({
  get: mockGet,
  post: mockPost,
  del: mockDel,
}))

import {
  getSpaces,
  enterSpace,
  getRestoreJobs,
  getRestoreAuthorizations,
  createRestoreAuthorization,
  revokeRestoreAuthorization,
  getSpaceReviews,
  reviewRestoredSpaceUser,
  restoreAsNewSpace,
} from '@/api/spaces'

describe('api/spaces', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  describe('getSpaces', () => {
    it('response 为数组时直接返回', async () => {
      const spaces = [{ id: 's1', display_name: '空间一', is_default: true }]
      mockGet.mockResolvedValue(spaces)
      await expect(getSpaces()).resolves.toEqual(spaces)
      expect(mockGet).toHaveBeenCalledWith('/system/spaces')
    })

    it('response.data 为数组（自动解包信封）时返回', async () => {
      const spaces = [{ id: 's2', display_name: '空间二', is_default: false }]
      mockGet.mockResolvedValue({ data: spaces })
      await expect(getSpaces()).resolves.toEqual(spaces)
    })

    it('response.data.items 为数组时取 items', async () => {
      const spaces = [{ id: 's3', display_name: '空间三', is_default: false }]
      mockGet.mockResolvedValue({ data: { items: spaces } })
      await expect(getSpaces()).resolves.toEqual(spaces)
    })

    it('response.data.spaces 为数组时取 spaces', async () => {
      const spaces = [{ id: 's4', display_name: '空间四', is_default: false }]
      mockGet.mockResolvedValue({ data: { spaces } })
      await expect(getSpaces()).resolves.toEqual(spaces)
    })

    it('三种结构都不匹配时返回空数组', async () => {
      mockGet.mockResolvedValue({ data: { items: 'nope', spaces: null } })
      await expect(getSpaces()).resolves.toEqual([])
    })

    it('response 为 null 时不抛错并返回空数组（可选链兜底）', async () => {
      mockGet.mockResolvedValue(null)
      await expect(getSpaces()).resolves.toEqual([])
    })

    it('response.data 为 null 时回退到 response 本体', async () => {
      mockGet.mockResolvedValue({ data: null })
      await expect(getSpaces()).resolves.toEqual([])
    })
  })

  it('enterSpace 对 spaceId 做 URI 编码并解包返回体', async () => {
    const payload = { access_token: 't', user: { id: 1 } }
    mockPost.mockResolvedValue({ data: payload })
    await expect(enterSpace('a/b c')).resolves.toEqual(payload)
    expect(mockPost).toHaveBeenCalledWith('/system/spaces/a%2Fb%20c/enter')
  })

  it('getRestoreJobs 对数组响应计算 total', async () => {
    const jobs = [
      { id: 'j1', status: 'done' },
      { id: 'j2', status: 'failed' },
    ]
    mockGet.mockResolvedValue({ data: jobs })
    await expect(getRestoreJobs()).resolves.toEqual({ items: jobs, total: 2 })
    expect(mockGet).toHaveBeenCalledWith('/system/spaces/restore-jobs')
  })

  it('getRestoreJobs 对分页对象使用其 total', async () => {
    const jobs = [{ id: 'j1', status: 'done' }]
    mockGet.mockResolvedValue({ data: { items: jobs, total: 12 } })
    await expect(getRestoreJobs()).resolves.toEqual({ items: jobs, total: 12 })
  })

  it('getRestoreJobs 的 total 缺失时回退到 items 长度', async () => {
    const jobs = [{ id: 'j1', status: 'done' }]
    mockGet.mockResolvedValue({ data: { items: jobs } })
    await expect(getRestoreJobs()).resolves.toEqual({ items: jobs, total: 1 })
  })

  it('getRestoreJobs items 非数组时返回空列表', async () => {
    mockGet.mockResolvedValue({ data: { items: 'bad', total: 0 } })
    await expect(getRestoreJobs()).resolves.toEqual({ items: [], total: 0 })
  })

  it('getRestoreJobs 响应为 null 时返回空列表', async () => {
    mockGet.mockResolvedValue(null)
    await expect(getRestoreJobs()).resolves.toEqual({ items: [], total: 0 })
  })

  it('getRestoreAuthorizations 解包并返回列表', async () => {
    const items = [{ id: 1, grantee_user_id: 2, grantee_username: 'u', expires_at: '2027-01-01' }]
    mockGet.mockResolvedValue({ data: { items, total: 1 } })
    await expect(getRestoreAuthorizations()).resolves.toEqual({ items, total: 1 })
    expect(mockGet).toHaveBeenCalledWith('/system/spaces/restore-authorizations')
  })

  it('createRestoreAuthorization 透传 payload 并解包返回', async () => {
    const created = { id: 3, grantee_username: 'u', expires_at: '2027-01-01' }
    mockPost.mockResolvedValue({ data: created })
    const payload = { grantee_username: 'u', expires_at: '2027-01-01', note: '一次' }
    await expect(createRestoreAuthorization(payload)).resolves.toEqual(created)
    expect(mockPost).toHaveBeenCalledWith('/system/spaces/restore-authorizations', payload)
  })

  it('revokeRestoreAuthorization 支持数字/字符串 id 并做 URI 编码', async () => {
    mockDel.mockResolvedValue(undefined)
    await revokeRestoreAuthorization(7)
    expect(mockDel).toHaveBeenLastCalledWith('/system/spaces/restore-authorizations/7')
    await revokeRestoreAuthorization('a/b')
    expect(mockDel).toHaveBeenLastCalledWith('/system/spaces/restore-authorizations/a%2Fb')
  })

  it('getSpaceReviews 对 spaceId 编码并解包列表', async () => {
    const items = [{ user_id: 1, username: 'u', status: 'pending' }]
    mockGet.mockResolvedValue({ data: { items, total: 1 } })
    await expect(getSpaceReviews('a b')).resolves.toEqual({ items, total: 1 })
    expect(mockGet).toHaveBeenCalledWith('/system/spaces/a%20b/reviews')
  })

  it('reviewRestoredSpaceUser 带 note 时写入请求体', async () => {
    mockPost.mockResolvedValue({ data: { ok: true } })
    await expect(reviewRestoredSpaceUser('s1', 'u/1', 'approve', '同意')).resolves.toEqual({
      ok: true,
    })
    expect(mockPost).toHaveBeenCalledWith('/system/spaces/s1/reviews/u%2F1', {
      decision: 'approve',
      note: '同意',
    })
  })

  it('reviewRestoredSpaceUser 不带 note 时请求体不包含 note', async () => {
    mockPost.mockResolvedValue({ data: { ok: true } })
    await reviewRestoredSpaceUser('s1', 5, 'deactivate')
    expect(mockPost).toHaveBeenCalledWith('/system/spaces/s1/reviews/5', { decision: 'deactivate' })
  })

  describe('restoreAsNewSpace', () => {
    it('上传备份文件：组装 multipart 与确认密码请求头', async () => {
      mockPost.mockResolvedValue({
        data: { job_id: 'j1', target_space_id: 's2', status: 'queued' },
      })
      const file = new File(['zip'], 'backup.zip', { type: 'application/zip' })
      const result = await restoreAsNewSpace({
        display_name: '恢复空间',
        backup_file: file,
        grant_id: 'g1',
        password: 'pass',
        note: '备注',
        confirmPassword: 'confirm-pass',
      })

      expect(result).toEqual({ job_id: 'j1', target_space_id: 's2', status: 'queued' })
      expect(mockPost).toHaveBeenCalledTimes(1)
      const [url, body, options] = mockPost.mock.calls[0]
      expect(url).toBe('/system/spaces/restore/upload')
      expect(options).toEqual({ headers: { 'X-Confirm-Password': 'confirm-pass' } })
      expect(body).toBeInstanceOf(FormData)
      expect((body as FormData).get('backup_file')).toBe(file)
      expect((body as FormData).get('display_name')).toBe('恢复空间')
      expect((body as FormData).get('grant_id')).toBe('g1')
      expect((body as FormData).get('password')).toBe('pass')
      expect((body as FormData).get('note')).toBe('备注')
    })

    it('上传备份文件：grant_id 为数字时转为字符串；缺省 password/note 不写入', async () => {
      mockPost.mockResolvedValue({ job_id: 'j2' })
      const file = new File(['zip'], 'b.zip')
      await restoreAsNewSpace({ display_name: '空间', backup_file: file, grant_id: 42 })
      const [url, body, options] = mockPost.mock.calls[0]
      expect(url).toBe('/system/spaces/restore/upload')
      expect((body as FormData).get('grant_id')).toBe('42')
      expect((body as FormData).has('password')).toBe(false)
      expect((body as FormData).has('note')).toBe(false)
      expect(options).toEqual({ headers: {} })
    })

    it.each([
      ['undefined', undefined],
      ['null', null],
      ['空串', ''],
    ])('上传备份文件：grant_id 为 %s 时不写入', async (_label, grantId) => {
      mockPost.mockResolvedValue({ job_id: 'j3' })
      const file = new File(['zip'], 'b.zip')
      await restoreAsNewSpace({
        display_name: '空间',
        backup_file: file,
        grant_id: grantId as any,
      })
      expect((mockPost.mock.calls[0][1] as FormData).has('grant_id')).toBe(false)
    })

    it('服务器已有备份：JSON 提交并按需带确认密码头', async () => {
      mockPost.mockResolvedValue({
        data: { job_id: 'j4', target_space_id: 's9', status: 'queued', display_name: '新空间' },
      })
      const result = await restoreAsNewSpace({
        display_name: '新空间',
        backup_filename: 'bk.zip',
        password: 'p',
        note: 'n',
        confirmPassword: 'confirm-pass',
        grant_id: 'g2',
      })
      expect(result.job_id).toBe('j4')
      expect(mockPost).toHaveBeenCalledWith(
        '/system/spaces/restore',
        {
          display_name: '新空间',
          backup_filename: 'bk.zip',
          grant_id: 'g2',
          note: 'n',
          password: 'p',
        },
        { headers: { 'X-Confirm-Password': 'confirm-pass' } }
      )
    })

    it('服务器已有备份：无密码/确认密码/可选字段时使用最简请求体', async () => {
      mockPost.mockResolvedValue({ job_id: 'j5' })
      await restoreAsNewSpace({ display_name: '新空间', backup_filename: 'bk.zip' })
      expect(mockPost).toHaveBeenCalledWith(
        '/system/spaces/restore',
        { display_name: '新空间', backup_filename: 'bk.zip', password: undefined },
        { headers: {} }
      )
    })
  })
})
