/**
 * 备份 / 恢复冒烟（W13-T52 第 5 条关键路径；v1.19.12 改为「恢复为新数据空间」语义）
 *
 * 目标：证明「系统备份管理」页面真实可用；页面不提供旧「覆盖式恢复」入口
 * （后端旧接口保留作为旧版备份包兼容入口），恢复改为在数据空间控制面
 * 「恢复为新数据空间」中发起（不覆盖当前空间）。
 * 安全边界：**绝不真正执行恢复**（会创建新空间并写入数据），
 * 只创建一次备份 → 打开恢复表单 → 不做文件选择直接提交，验证前端校验拦截。
 */
import { test, expect } from '@playwright/test'

test.describe('备份 / 恢复冒烟', () => {
  test('创建备份 → 列表出现记录 → 页面无旧覆盖恢复入口，恢复为新空间表单可见且空提交被拦截', async ({
    page,
  }) => {
    await page.goto('/system/backup')
    // 诊断上下文：首个用例会触发 Vite 冷编译，放宽等待；失败信息里带 URL 与可见文本
    await page.waitForLoadState('domcontentloaded')
    await page.waitForTimeout(1500)
    const diag = `URL=${page.url()} BODY=${(await page.locator('body').innerText()).slice(0, 500)}`
    await expect(page.getByText('系统备份管理'), diag).toBeVisible({ timeout: 45_000 })

    // 1) 打开「创建备份」对话框（表单字段存在）
    await page.getByRole('button', { name: '创建备份' }).click()
    await expect(page.getByText('备份描述')).toBeVisible({ timeout: 10_000 })
    await page.getByPlaceholder('请输入备份描述').fill('E2E 冒烟备份')

    // 2) 确认创建 → 成功提示（后端真实建包）
    await page.getByRole('button', { name: '确定' }).last().click()
    await expect(page.getByText('已创建', { exact: false })).toBeVisible({ timeout: 60_000 })

    // 3) 备份列表出现记录；旧的行内「恢复」入口已下线，只剩下载/删除
    await expect(page.getByText('E2E 冒烟备份').first()).toBeVisible({ timeout: 20_000 })
    await expect(page.getByRole('button', { name: '恢复', exact: true })).toHaveCount(0)
    await expect(page.getByRole('button', { name: '下载' }).first()).toBeVisible({
      timeout: 20_000,
    })

    // 4) 新的恢复入口：策略提示 + 「数据空间 / 恢复为新空间」按钮
    await expect(page.getByText(/恢复备份已改为/)).toBeVisible()
    await expect(page.getByText(/不会覆盖当前空间/)).toBeVisible()
    await page.getByRole('button', { name: /数据空间 \/ 恢复为新空间/ }).click()

    // 5) 数据空间控制面：恢复表单可见（选择备份包 / 新空间名称 / 管理员登录密码）
    await expect(page.getByRole('heading', { name: '数据空间', exact: true })).toBeVisible({
      timeout: 10_000,
    })
    await expect(page.getByText('恢复为新数据空间').first()).toBeVisible()
    await expect(page.getByText(/恢复会创建一个全新的独立空间，原空间保持不变/)).toBeVisible()
    // 表单标签限定在恢复表单内（「新空间名称」同时是作业表列头，避免严格模式冲突）
    const restoreForm = page.locator('.restore-form')
    await expect(restoreForm.getByText('新空间名称', { exact: true })).toBeVisible()
    await expect(restoreForm.getByText('当前管理员登录密码', { exact: true })).toBeVisible()
    await expect(restoreForm.getByText('备份密码', { exact: true })).toBeVisible()

    // 6) 安全边界：不选备份包直接提交 → 前端校验拦截，不会真正发起恢复
    await restoreForm.getByRole('button', { name: '提交恢复为新空间' }).click()
    await expect(page.getByText('请先选择备份包')).toBeVisible({ timeout: 10_000 })
    await expect(page.getByText('恢复任务已受理')).toHaveCount(0)
  })
})
