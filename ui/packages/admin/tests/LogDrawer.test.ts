import { afterEach, describe, expect, it, vi } from 'vitest'
import type { App } from 'vue'
import LogDrawer from '../src/views/logs/components/LogDrawer.vue'
import { createNode, nodeText, renderer, type RenderNode } from './inMemoryVueRenderer'

vi.mock('@aihelms/shared', () => ({
  toast: { error: vi.fn() },
}))

describe('LogDrawer content visibility', () => {
  let app: App | undefined

  afterEach(() => app?.unmount())

  function render(contentHidden: boolean): RenderNode {
    const root = createNode('root')
    app = renderer.createApp(LogDrawer, {
      open: true,
      title: '模型调用',
      info: [{ label: '工作区', value: '测试空间' }],
      contentHidden,
      jsonBlocks: [
        { label: '请求', value: { message: 'secret request' } },
        { label: '返回', value: { message: 'secret response' } },
        { label: 'Metadata', value: { token: 'secret metadata' } },
      ],
    })
    app.mount(root)
    return root
  }

  it('should hide all content blocks without content permission', () => {
    const text = nodeText(render(true))

    expect(text).toContain('测试空间')
    expect(text).not.toContain('请求')
    expect(text).not.toContain('返回')
    expect(text).not.toContain('Metadata')
    expect(text).not.toContain('***')
  })

  it('should show all content blocks with content permission', () => {
    const text = nodeText(render(false))

    expect(text).toContain('请求')
    expect(text).toContain('返回')
    expect(text).toContain('Metadata')
  })
})
