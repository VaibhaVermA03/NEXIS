import { describe, expect, it } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { Markdown } from '../components/ui/Markdown'

const AGENT = `**AI Agent – Simple Explanation**

An **AI agent** is a program that can **perceive**.

| Component | What It Means |
|-----------|----------------|
| **Perception** | The agent gathers information. |
| **Action** | It carries out a task. |

**Key points**

- **Autonomous:** It can operate alone.
- **Interactive:** It talks to users.
`

describe('Markdown (model output)', () => {
  it('renders bold, tables and lists instead of showing raw markdown symbols', () => {
    const { container } = render(<Markdown>{AGENT}</Markdown>)
    const table = screen.getByRole('table')
    expect(within(table).getAllByRole('columnheader').map((h) => h.textContent)).toEqual(['Component', 'What It Means'])
    expect(within(table).getAllByRole('row')).toHaveLength(3)
    expect(within(table).getByText('Perception').tagName).toBe('STRONG')
    expect(screen.getAllByRole('listitem')).toHaveLength(2)
    expect(container.textContent).not.toContain('**')
    expect(container.textContent).not.toContain('|---')
  })

  it('renders nested numbered steps and inline code', () => {
    render(<Markdown>{'1. **Query** – user asks\n2. **Retriever** – uses `vector db`\n\n```py\nprint(1)\n```'}</Markdown>)
    expect(screen.getAllByRole('listitem')).toHaveLength(2)
    expect(screen.getByText('vector db').tagName).toBe('CODE')
    expect(screen.getByText('print(1)')).toBeInTheDocument()
  })

  it('never interprets HTML or unsafe links from the model', () => {
    const { container } = render(<Markdown>{'<script>window.__x=1</script><img src=x onerror="window.__x=2">\n\n[click](javascript:alert(1)) and [ok](https://example.com)'}</Markdown>)
    expect(container.querySelector('script')).toBeNull()
    expect(container.querySelector('img')).toBeNull()
    expect(window.__x).toBeUndefined()
    const bad = screen.getByText('click')
    expect(bad.getAttribute('href') || '').not.toMatch(/^javascript:/i)
    const ok = screen.getByRole('link', { name: 'ok' })
    expect(ok).toHaveAttribute('target', '_blank')
    expect(ok.getAttribute('rel')).toContain('noopener')
  })
})