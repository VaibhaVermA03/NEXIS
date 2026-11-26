import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'

/**
 * Renders model output (Markdown + GitHub tables/task lists) with the app's design tokens, so it follows light/dark.
 * Safe by design: raw HTML in the text is NOT interpreted (no rehype-raw) and unsafe link protocols are dropped by
 * react-markdown's default URL transform. Links open in a new tab without referrer.
 */
const components = {
  h1: (p) => <h1 className="mb-2 mt-5 text-lg font-semibold tracking-tight" {...strip(p)} />,
  h2: (p) => <h2 className="mb-2 mt-5 text-base font-semibold tracking-tight" {...strip(p)} />,
  h3: (p) => <h3 className="mb-1.5 mt-4 text-sm font-semibold" {...strip(p)} />,
  h4: (p) => <h4 className="mb-1.5 mt-3 text-sm font-semibold text-muted" {...strip(p)} />,
  p: (p) => <p className="my-2.5 leading-relaxed" {...strip(p)} />,
  strong: (p) => <strong className="font-semibold text-text" {...strip(p)} />,
  em: (p) => <em className="italic" {...strip(p)} />,
  ul: (p) => <ul className="my-2.5 list-disc space-y-1.5 pl-5 marker:text-faint" {...strip(p)} />,
  ol: (p) => <ol className="my-2.5 list-decimal space-y-1.5 pl-5 marker:text-muted" {...strip(p)} />,
  li: (p) => <li className="pl-0.5 leading-relaxed [&>ol]:mt-1.5 [&>p]:my-1 [&>ul]:mt-1.5" {...strip(p)} />,
  a: ({ node: _n, ...p }) => <a className="link break-words" target="_blank" rel="noopener noreferrer nofollow" {...p} />,
  hr: () => <hr className="my-4 border-border" />,
  blockquote: (p) => <blockquote className="my-3 border-l-2 border-border pl-3 text-muted" {...strip(p)} />,
  pre: (p) => <pre className="my-3 overflow-x-auto rounded-lg border border-border bg-surface-2 p-3 font-mono text-xs leading-relaxed" {...strip(p)} />,
  code: ({ node: _n, className, children, ...p }) => (
    className?.startsWith('language-') || String(children).includes('\n')
      ? <code className={`font-mono ${className || ''}`} {...p}>{children}</code>
      : <code className="rounded bg-surface-2 px-1 py-0.5 font-mono text-[0.85em]" {...p}>{children}</code>
  ),
  table: (p) => <div className="my-3 overflow-x-auto rounded-lg border border-border"><table className="w-full border-collapse text-left text-sm" {...strip(p)} /></div>,
  thead: (p) => <thead className="bg-surface-2" {...strip(p)} />,
  tr: (p) => <tr className="border-b border-border last:border-0" {...strip(p)} />,
  th: (p) => <th className="px-3 py-2 align-top font-semibold" {...strip(p)} />,
  td: (p) => <td className="px-3 py-2 align-top text-muted [&_strong]:text-text" {...strip(p)} />,
  input: ({ node: _n, ...p }) => <input {...p} disabled className="mr-1.5 accent-[rgb(var(--accent))]" />,
}

function strip({ node: _node, ...rest }) { return rest }

export function Markdown({ children, className = '' }) {
  return (
    <div className={`break-words [&>*:first-child]:mt-0 [&>*:last-child]:mb-0 ${className}`}>
      <ReactMarkdown remarkPlugins={[remarkGfm]} components={components}>{String(children ?? '')}</ReactMarkdown>
    </div>
  )
}